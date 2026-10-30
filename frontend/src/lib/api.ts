import { resourceFetch } from "./resource-request";
/**
 * 后端 API 封装（FastAPI）。
 * 仅文本分析 + 进度订阅；识图与真实结果页暂不接入。
 */

import type { EvaluationResult, HistoryItem } from "../app/types";
import { ApiRequestError, requestJson, type RequestOptions } from "./request";
import { parseEvaluationResult } from "./evaluation-result";
import { parseHistoryPage, validHistoryItem } from "./history-data";

export const API_BASE =
  process.env.NEXT_PUBLIC_API_BASE || "http://localhost:8000/api/v1";

/** 后端站点根地址（去掉 /api/v1），用于拼接 /static 静态资源。 */
const SITE_BASE = API_BASE.replace(/\/api\/v1\/?$/, "");

/**
 * 把后端返回的相对资源路径（如 /static/uploads/x.jpg）拼成完整可访问地址。
 * 传入空值时回退到本地占位图。
 */
export function assetUrl(path?: string | null): string {
  if (!path) return "/images/no_photo.jpeg";
  if (/^https?:\/\//.test(path)) return path; // 已是绝对地址
  return `${SITE_BASE}${path}`;
}

/** POST /analyze/text 的受理响应 */
export interface AnalyzeAccepted {
  task_id: number;
  status: string;
}

/** 任务进度（SSE / 轮询同构） */
/** 评分阶段的一个已完成维度。 */
export interface ScoredDimension {
  /** 真实一级维度名，如「商业业态」 */
  name: string;
  /** false = 该维度评分失败、已兜底补中位分（后端 failed_dims） */
  ok: boolean;
}

/**
 * 评分阶段的结构化明细（后端 stage_detail）。
 *
 * done 的顺序是**真实完成顺序**，并发下与 all 的顺序无关 —— all 按 dim_sort 排，
 * 而 5 个维度由 ThreadPoolExecutor 全并发、as_completed 谁先回谁先进 done。
 * 所以 done[i] 的含义是「第 i+1 个完成的维度」，不是「第 i+1 个维度」。
 */
export interface ScoringDetail {
  /** 全部一级维度名，按 dim_sort 固定顺序 */
  all: string[];
  /** 已完成的维度，按完成先后累加 */
  done: ScoredDimension[];
  /** 维度总数（当前 seed 为 5，但不要写死） */
  total: number;
}

export interface TaskProgress {
  task_id: number;
  /**
   * awaiting_confirm = 照片点评识别出地点后暂停，等用户确认/改地点/换图。
   * awaiting_type = 地点已定、AI 已给出类型匹配度，等用户选定街区类型。
   * 二者都**不是终态**（操作后继续评分），但 SSE 会在此断开，前端需在操作成功后重连。
   */
  status:
    | "pending"
    | "analyzing"
    | "awaiting_confirm"
    | "awaiting_type"
    | "completed"
    | "failed"
    | "cancelled";
  progress: number;
  current_stage: string | null;
  stage_message: string | null;
  /**
   * 阶段结构化明细。评分阶段为 ScoringDetail；其余阶段、老任务、
   * 以及尚未执行 stage_detail 列迁移的库均为 null，前端必须按 null 降级。
   */
  stage_detail: ScoringDetail | null;
  evaluation_id: number | null;
  error_message: string | null;
  /** 用户提交的原始街道名，供进度页标题展示（刷新/守卫重定向后据此恢复） */
  text_input: string | null;
}

/** 提交文本分析，立即拿到 task_id。 */
export async function submitTextAnalysis(
  content: string,
  city?: string,
  options?: RequestOptions,
): Promise<AnalyzeAccepted> {
  const accepted = await requestJson<AnalyzeAccepted>(
    `${API_BASE}/analyze/text`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content, city: city ?? null }),
    },
    options,
  );
  return validateAccepted(accepted);
}

function validateAccepted(accepted: AnalyzeAccepted): AnalyzeAccepted {
  if (
    !accepted ||
    !Number.isSafeInteger(accepted.task_id) ||
    accepted.task_id <= 0
  ) {
    throw new ApiRequestError(
      "未能确认评价任务，请先核对历史记录，避免重复提交。",
      {
        outcomeUnknown: true,
      },
    );
  }
  return accepted;
}

/** 提交图片分析（multipart 上传），立即拿到 task_id。 */
export async function submitImageAnalysis(
  file: File,
  city?: string,
  options?: RequestOptions,
): Promise<AnalyzeAccepted> {
  const fd = new FormData();
  fd.append("file", file);
  if (city) fd.append("city", city);
  // 不手动设 Content-Type，浏览器会自动带上 multipart boundary
  const accepted = await requestJson<AnalyzeAccepted>(
    `${API_BASE}/analyze/image`,
    {
      method: "POST",
      body: fd,
    },
    options,
  );
  return validateAccepted(accepted);
}

/** SSE 进度流地址。 */
export function progressStreamUrl(taskId: number): string {
  return `${API_BASE}/task/${taskId}/progress`;
}

/** 轮询查询一次进度（SSE 不可用时降级使用）。 */
export async function fetchTaskProgress(
  taskId: number,
  options?: RequestOptions,
): Promise<TaskProgress> {
  const snapshot = await requestJson<TaskProgress>(
    `${API_BASE}/task/${taskId}`,
    {},
    options,
  );
  if (
    !snapshot ||
    snapshot.task_id !== taskId ||
    ![
      "pending",
      "analyzing",
      "awaiting_confirm",
      "awaiting_type",
      "completed",
      "failed",
      "cancelled",
    ].includes(snapshot.status)
  ) {
    throw new ApiRequestError("暂时无法确认任务状态，请重试查询。");
  }
  return snapshot;
}

/* ──────────────── 照片地点确认 ──────────────── */

/** 待确认的识别地点详情（确认卡预填用）。 */
export interface ConfirmInfo {
  task_id: number;
  /** 上传原图相对路径，用 assetUrl() 拼完整地址 */
  image_url: string | null;
  street: string | null;
  city: string | null;
  district: string | null;
  confidence: number | null;
  /** true = 置信度低于阈值，前端应改成「未能确定地点，请直接输入」的文案 */
  low_confidence: boolean;
  /**
   * 上一次改写地点归一化失败的原因；首次进入为 null。
   * 归一化在后台跑，失败时任务退回待确认态 —— 靠这个字段告诉用户为什么又回来了。
   */
  confirm_error: string | null;
}

/**
 * 确认后的受理响应：任务已回 analyzing，后续在后台继续。
 *
 * 采用 AI 识别结果时地点已规范化，三个字段直接带回；用户改写地点时归一化在后台
 * 进行（要调一次 LLM，不让前端等），此刻尚不知结果，故均为 null。
 * 两种情况前端都一样处理：切回时间线从第一阶段看进度。
 */
export interface ConfirmLocationResult {
  task_id: number;
  status: string;
  street: string | null;
  city: string | null;
  district: string | null;
}

/**
 * 待确认时换一张照片，在**同一个 taskId 上**重新识别。
 *
 * 不走「取消旧任务 + 新建」：换图是这次点评的一次重试，复用同一条任务记录可以
 * 让历史里只留一条终态，不堆积 cancelled 的半截任务，URL 的 taskId 也不变。
 */
export async function replaceConfirmImage(
  taskId: number,
  file: File,
  city?: string,
): Promise<AnalyzeAccepted> {
  const fd = new FormData();
  fd.append("file", file);
  if (city) fd.append("city", city);
  const res = await fetch(`${API_BASE}/analyze/confirm/${taskId}/image`, {
    method: "POST",
    body: fd,
  });
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new Error(body?.detail || `更换照片失败 (${res.status})`);
  }
  return res.json();
}

/** 取待确认详情。任务状态不符时后端返回 409。 */
export async function fetchConfirmInfo(taskId: number): Promise<ConfirmInfo> {
  const res = await fetch(`${API_BASE}/analyze/confirm/${taskId}`);
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new Error(body?.detail || `查询待确认地点失败 (${res.status})`);
  }
  return res.json();
}

/**
 * 确认地点 / 确认类型失败的错误，带 HTTP 状态码。
 *
 * 409 表示任务已被另一次请求推进（或已结束）—— 不是用户输入有误，调用方应
 * 直接切回时间线，以后端状态为准。
 */
export class TaskActionError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

/**
 * 确认地点并继续点评。
 *
 * 后端用条件 UPDATE 做原子状态转移：重复提交只有一次生效，其余返回 409。
 *
 * @param street 省略/空 = 采用 AI 识别结果；非空 = 用户改写的地点，
 *   后端会调文字识别把它规范化（与文字点评同一条归一化路径）。
 */
export async function confirmLocation(
  taskId: number,
  street?: string,
): Promise<ConfirmLocationResult> {
  const res = await fetch(`${API_BASE}/analyze/confirm/${taskId}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ street: street?.trim() || null }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new TaskActionError(
      body?.detail || `确认地点失败 (${res.status})`,
      res.status,
    );
  }
  return res.json();
}

/* ──────────────── 街区类型选择 ──────────────── */

/** 当前启用模板的一级维度，类型权重按 code 对应。 */
export interface DimensionLabel {
  code: string;
  name: string;
}

/** 选择卡上的一个街区类型。match_score 为 null 表示 AI 未给出匹配度。 */
export interface StreetTypeOption {
  id: number;
  code: string;
  name: string;
  description: string | null;
  /** {dim_code: 0~1} */
  weights: Record<string, number>;
  /** 匹配度 0~1 */
  match_score: number | null;
  reason: string | null;
}

/** 待选类型详情：types 已按匹配度降序。 */
export interface TypeInfo {
  task_id: number;
  image_url: string | null;
  street: string | null;
  city: string | null;
  district: string | null;
  /** false = AI 未能给出判断，需用户手动选 */
  has_candidates: boolean;
  recommended_type_id: number | null;
  dimensions: DimensionLabel[];
  types: StreetTypeOption[];
}

/** 取待选类型详情。任务状态不符时后端返回 409。 */
export async function fetchTypeInfo(taskId: number): Promise<TypeInfo> {
  const res = await fetch(`${API_BASE}/analyze/type/${taskId}`);
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new Error(body?.detail || `查询街区类型失败 (${res.status})`);
  }
  return res.json();
}

/**
 * 选定街区类型并继续评分。
 *
 * 后端用条件 UPDATE 做原子状态转移：重复提交只有一次生效，其余返回 409。
 */
export async function confirmStreetType(
  taskId: number,
  streetTypeId: number,
): Promise<{ task_id: number; status: string; street_type_id: number }> {
  const res = await fetch(`${API_BASE}/analyze/type/${taskId}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ street_type_id: streetTypeId }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new TaskActionError(
      body?.detail || `确认街区类型失败 (${res.status})`,
      res.status,
    );
  }
  return res.json();
}

/** 取消分析任务结果。 */
export interface CancelTaskResult {
  task_id: number;
  status: string;
  /** true=本次请求成功取消；false=任务已是终态，无需取消 */
  cancelled: boolean;
}

/** 请求取消正在分析的任务，立即返回（协作式取消）。 */
export async function cancelTask(taskId: number): Promise<CancelTaskResult> {
  const res = await fetch(`${API_BASE}/task/${taskId}/cancel`, {
    method: "POST",
  });
  if (!res.ok) {
    if (res.status === 404) throw new Error("任务不存在");
    throw new Error(`取消任务失败 (${res.status})`);
  }
  return res.json();
}

/** 按 evaluation_id 查询评价结果（分制 1.0~5.0）。 */
export async function getEvaluationResult(
  evaluationId: number,
  options?: RequestOptions,
): Promise<EvaluationResult> {
  const data = await requestJson<unknown>(
    `${API_BASE}/analyze/result/${evaluationId}`,
    {},
    options,
  );
  return parseEvaluationResult(data, evaluationId);
}

/** 历史记录列表（已完成评价，按时间倒序）。 */
export async function listHistory(
  limit = 50,
  options?: RequestOptions,
): Promise<HistoryItem[]> {
  const records = await requestJson<HistoryItem[]>(
    `${API_BASE}/analyze/history?limit=${limit}`,
    {},
    options,
  );
  if (!Array.isArray(records) || !records.every(validHistoryItem))
    throw new ApiRequestError("历史记录暂时无法读取，请重试加载。");
  return records;
}

export async function getHistoryPage(
  params: URLSearchParams,
  options?: RequestOptions,
) {
  return parseHistoryPage(
    await requestJson<unknown>(
      `${API_BASE}/analyze/history/page?${params}`,
      {},
      options,
    ),
  );
}

/** 物理删除一条评价记录（含关联明细/维度分/AI任务）。 */
export async function deleteEvaluation(evaluationId: number): Promise<void> {
  const res = await fetch(`${API_BASE}/analyze/result/${evaluationId}`, {
    method: "DELETE",
  });
  if (!res.ok) {
    if (res.status === 404) throw new Error("评价记录不存在");
    throw new Error(`删除失败 (${res.status})`);
  }
}

/** 批量物理删除评价记录，返回成功删除的条数。 */
export async function batchDeleteEvaluations(
  evaluationIds: number[],
): Promise<number> {
  try {
    const data = await requestJson<{ deleted: number }>(
      `${API_BASE}/analyze/results/batch-delete`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ evaluation_ids: evaluationIds }),
      },
    );
    if (
      !data ||
      !Number.isSafeInteger(data.deleted) ||
      data.deleted < 0 ||
      data.deleted > evaluationIds.length
    ) {
      throw new ApiRequestError("删除结果无法确认。", { outcomeUnknown: true });
    }
    return data.deleted;
  } catch (error) {
    if (error instanceof ApiRequestError && error.outcomeUnknown) {
      throw new ApiRequestError(
        "暂时无法确认删除结果，请先重新加载历史记录核对，避免重复删除。",
        { status: error.status, outcomeUnknown: true },
      );
    }
    if (
      error instanceof ApiRequestError &&
      [400, 422].includes(error.status ?? 0)
    ) {
      throw new ApiRequestError(
        "删除请求未能通过校验，请核对所选记录后重试。",
        { status: error.status },
      );
    }
    throw error;
  }
}

/* ──────────────── Prompt 模板管理 ──────────────── */

/** Prompt 模板（当前版本），字段对齐后端 PromptTemplateOut。 */
export interface PromptTemplate {
  id: number;
  /** 阶段：recognize / score / report */
  stage: string;
  /** 评分阶段的一级维度 code；recognize / report 为 null */
  dim_code: string | null;
  name: string;
  system_prompt: string | null;
  user_template: string;
  model: string | null;
  temperature: number | null;
  /** 可用占位符说明，供前端提示 */
  placeholders: string | null;
  version: number;
  remark: string | null;
}

/** Prompt 模板历史版本，字段对齐后端 PromptTemplateHistoryOut。 */
export interface PromptTemplateHistory {
  id: number;
  template_id: number;
  version: number;
  stage: string;
  dim_code: string | null;
  name: string;
  system_prompt: string | null;
  user_template: string;
  model: string | null;
  temperature: number | null;
  change_note: string | null;
}

/** 更新 Prompt 模板的可编辑字段（仅传需要改的字段）。 */
export interface PromptTemplateUpdate {
  name?: string;
  system_prompt?: string | null;
  user_template?: string;
  model?: string | null;
  temperature?: number | null;
  /** 本次变更说明，记入历史（选填） */
  change_note?: string | null;
}

/** Prompt 模板列表。 */
export async function listPrompts(): Promise<PromptTemplate[]> {
  const res = await resourceFetch(`${API_BASE}/prompts`);
  return res.json();
}

/** 单个 Prompt 模板详情。 */
export async function getPrompt(id: number): Promise<PromptTemplate> {
  const res = await resourceFetch(`${API_BASE}/prompts/${id}`);
  return res.json();
}

/** 更新模板（后端自动归档旧版、version+1）。 */
export async function updatePrompt(
  id: number,
  body: PromptTemplateUpdate,
): Promise<PromptTemplate> {
  const res = await resourceFetch(`${API_BASE}/prompts/${id}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return res.json();
}

/** 模板历史版本列表（按 version 倒序）。 */
export async function listPromptHistory(
  id: number,
): Promise<PromptTemplateHistory[]> {
  const res = await resourceFetch(`${API_BASE}/prompts/${id}/history`);
  return res.json();
}

/** 回滚到指定历史版本（作为一次新版本写回）。 */
export async function rollbackPrompt(
  id: number,
  version: number,
): Promise<PromptTemplate> {
  const res = await resourceFetch(
    `${API_BASE}/prompts/${id}/rollback/${version}`,
    {
      method: "POST",
    },
  );
  return res.json();
}

/* ──────────────── 分析中心显示配置 ──────────────── */

/** 分析中心显示区块配置，字段对齐后端 DisplayConfigOut。 */
export interface AnalyticsDisplayConfig {
  id: number;
  /** 区块稳定标识，前端据此条件渲染 */
  block_key: string;
  /** 分组：overview / visual / detail / report */
  block_group: string;
  name: string;
  description: string | null;
  /** 0 隐藏 / 1 展示 */
  enabled: number;
  sort_no: number;
}

/** 全部显示区块配置（按分组与组内排序）。 */
export async function listAnalyticsConfig(): Promise<AnalyticsDisplayConfig[]> {
  const res = await resourceFetch(`${API_BASE}/analytics-config`);
  return res.json();
}

/** 更新某区块的启用状态（0 隐藏 / 1 展示）。 */
export async function updateAnalyticsConfig(
  blockKey: string,
  enabled: number,
): Promise<AnalyticsDisplayConfig> {
  const res = await resourceFetch(`${API_BASE}/analytics-config/${blockKey}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });
  return res.json();
}

/* ──────────────── 街区类型（指标体系页的模板分组） ──────────────── */

/** 街区类型。各类型的维度权重由该类型分组下的指标模板承载。 */
export interface StreetType {
  id: number;
  code: string;
  name: string;
  /** 类型定义，也是 AI 匹配的判断依据 */
  description: string | null;
  sort_no: number;
}

export async function listStreetTypes(): Promise<StreetType[]> {
  const res = await resourceFetch(`${API_BASE}/street-types`);
  return res.json();
}

/** 更新类型名称 / 定义。 */
export async function updateStreetType(
  id: number,
  body: { name: string; description: string | null },
): Promise<StreetType> {
  const res = await resourceFetch(`${API_BASE}/street-types/${id}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return res.json();
}

/* ──────────────── 指标体系模板（版本） ──────────────── */

/** 模板列表项：元信息 + 所属分组 + 各级计数 + 是否被历史评价引用。 */
export interface MetricTemplate {
  id: number;
  name: string;
  description: string | null;
  /** 所属街区类型；null=通用 */
  street_type_id: number | null;
  /** 1=所在分组的启用模板 */
  is_active: number;
  sort_no: number;
  /** 本地时间 ISO 字符串，如 2026-10-01T00:49:08 */
  create_time: string | null;
  dim_count: number;
  sub_count: number;
  metric_count: number;
  /** 1=已被历史评价引用（编辑将强制另存为新模板） */
  in_use: number;
}

/** 模板元信息（详情/更新返回）。 */
export interface MetricTemplateMeta {
  id: number;
  name: string;
  description: string | null;
  street_type_id: number | null;
  is_active: number;
  sort_no: number;
  create_time: string | null;
}

/** 三级指标节点。 */
export interface MetricNode {
  metric_id: number;
  metric_code: string;
  metric_name: string;
  metric_desc: string | null;
  metric_weight: number;
}

/** 二级维度节点（含其下三级）。 */
export interface SubDimensionNode {
  sub_id: number;
  sub_code: string;
  sub_name: string;
  sub_weight: number;
  metrics: MetricNode[];
}

/** 一级维度节点（含其下二级）。 */
export interface DimensionNode {
  dim_id: number;
  dim_code: string;
  dim_name: string;
  dim_weight: number;
  subs: SubDimensionNode[];
}

/** 模板详情：元信息 + 嵌套维度树 + 是否被引用。 */
export interface MetricTemplateTree {
  template: MetricTemplateMeta;
  tree: DimensionNode[];
  in_use: boolean;
}

/** 保存维度树结果：is_new 表示是否另存到了新模板。 */
export interface MetricTemplateSaveResult {
  template: MetricTemplateMeta;
  is_new: boolean;
}

/** 模板列表（带计数与是否被引用）。 */
export async function listMetricTemplates(): Promise<MetricTemplate[]> {
  const res = await resourceFetch(`${API_BASE}/metric-templates`);
  return res.json();
}

/** 模板详情（嵌套维度树）。 */
export async function getMetricTemplateTree(
  id: number,
): Promise<MetricTemplateTree> {
  const res = await resourceFetch(`${API_BASE}/metric-templates/${id}/tree`);
  return res.json();
}

/**
 * 新建模板：传 sourceTemplateId 为克隆（留在源模板分组）；
 * 否则在 streetTypeId 分组（null=通用）新建标准体系、权重平均分配的模板。
 */
export async function createMetricTemplate(opts?: {
  name?: string;
  description?: string;
  streetTypeId?: number | null;
  sourceTemplateId?: number;
}): Promise<MetricTemplateMeta> {
  const res = await resourceFetch(`${API_BASE}/metric-templates`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      name: opts?.name ?? null,
      description: opts?.description ?? null,
      street_type_id: opts?.streetTypeId ?? null,
      source_template_id: opts?.sourceTemplateId ?? null,
    }),
  });
  return res.json();
}

/** 更新模板名称/说明。 */
export async function updateMetricTemplateMeta(
  id: number,
  name: string,
  description: string | null,
): Promise<MetricTemplateMeta> {
  const res = await resourceFetch(`${API_BASE}/metric-templates/${id}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, description }),
  });
  return res.json();
}

/** 保存维度树内容。saveAsNew 或模板已被引用时落到新克隆模板。 */
export async function saveMetricTemplateTree(
  id: number,
  dims: DimensionNode[],
  opts?: { saveAsNew?: boolean; newName?: string },
): Promise<MetricTemplateSaveResult> {
  const res = await resourceFetch(`${API_BASE}/metric-templates/${id}/tree`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      dims,
      save_as_new: opts?.saveAsNew ?? false,
      new_name: opts?.newName ?? null,
    }),
  });
  return res.json();
}

/** 启用模板（影响后续 AI 点评与新评价的维度名）。 */
export async function activateMetricTemplate(
  id: number,
): Promise<MetricTemplateMeta> {
  const res = await resourceFetch(
    `${API_BASE}/metric-templates/${id}/activate`,
    {
      method: "POST",
    },
  );
  return res.json();
}

/** 删除模板（启用中/已被引用会被后端拒绝，错误信息透传）。 */
export async function deleteMetricTemplate(id: number): Promise<void> {
  await resourceFetch(`${API_BASE}/metric-templates/${id}`, {
    method: "DELETE",
  });
}

/* ──────────────── 资源中心：POI / 街巷画像 ──────────────── */

export interface ResourceStreet {
  street_id: number;
  street_name: string;
  city: string | null;
  district: string | null;
  poi_total: number;
  amap_count: number;
  dianping_count: number;
  has_profile: number;
  profile_update_time: string | null;
}

export interface PoiImportResult {
  street: {
    id: number;
    name: string;
    city: string | null;
    district: string | null;
  };
  detected_format: string;
  source: string;
  total_rows: number;
  inserted: number;
  updated: number;
  skipped: number;
  field_coverage: Record<string, number>;
  sample_rows: Record<string, unknown>[];
  warnings: string[];
}

export interface PoiListResult {
  total: number;
  items: Record<string, unknown>[];
}

export interface StreetProfileDetail {
  street: {
    id: number;
    name: string;
    city: string | null;
    district: string | null;
  };
  has_profile: boolean;
  poi_total: number;
  amap_count: number;
  dianping_count: number;
  profile: Record<string, unknown> | null;
  extra_stats: Record<string, unknown>;
  facts_preview: string;
}

export interface ProfileJobStatus {
  job_id: string;
  street_id: number;
  status: "running" | "completed" | "failed";
  error: string | null;
}

export async function listResourceStreets(): Promise<ResourceStreet[]> {
  const res = await resourceFetch(`${API_BASE}/resource/streets`);
  return res.json();
}

export async function importPoiFile(
  file: File,
  street: { street_name: string; city?: string; district?: string },
  clearExisting = false,
): Promise<PoiImportResult> {
  const fd = new FormData();
  fd.append("file", file);
  fd.append("street_name", street.street_name);
  if (street.city) fd.append("city", street.city);
  if (street.district) fd.append("district", street.district);
  fd.append("clear_existing", String(clearExisting));
  const res = await resourceFetch(`${API_BASE}/resource/poi/import`, {
    method: "POST",
    body: fd,
  });
  return res.json();
}

export async function listPoiRows(params: {
  streetId?: number;
  source?: string;
  limit?: number;
  offset?: number;
}): Promise<PoiListResult> {
  const qs = new URLSearchParams();
  if (params.streetId != null) qs.set("street_id", String(params.streetId));
  if (params.source) qs.set("source", params.source);
  qs.set("limit", String(params.limit ?? 50));
  qs.set("offset", String(params.offset ?? 0));
  const res = await resourceFetch(`${API_BASE}/resource/poi?${qs}`);
  return res.json();
}

export async function deletePoiByStreet(
  streetId: number,
  source = "all",
): Promise<{ deleted: number }> {
  const res = await resourceFetch(
    `${API_BASE}/resource/poi/by-street/${streetId}?source=${encodeURIComponent(source)}`,
    { method: "DELETE" },
  );
  return res.json();
}

/** 删除街区画像（聚合层）。POI 明细保留，可随时重新生成。 */
export async function deleteStreetProfile(
  streetId: number,
): Promise<{ deleted: number }> {
  const res = await resourceFetch(
    `${API_BASE}/resource/profiles/${streetId}`,
    { method: "DELETE" },
  );
  return res.json();
}

export async function getStreetProfile(
  streetId: number,
): Promise<StreetProfileDetail> {
  const res = await resourceFetch(`${API_BASE}/resource/profiles/${streetId}`);
  return res.json();
}

export async function startRebuildStreetProfile(
  streetId: number,
): Promise<ProfileJobStatus> {
  const res = await resourceFetch(
    `${API_BASE}/resource/profiles/${streetId}/rebuild`,
    {
      method: "POST",
    },
  );
  return res.json();
}

export async function fetchProfileJob(
  jobId: string,
): Promise<ProfileJobStatus> {
  const res = await resourceFetch(`${API_BASE}/resource/profile-jobs/${jobId}`);
  return res.json();
}

/* ──────────────── 资源中心：人工标注库（图片属性匹配） ──────────────── */

/** 一条标注属性 */
export interface AnnotationAttributeRow {
  annotation_id: number;
  attr_index: number;
  raw_text: string;
  metric_name: string | null;
  grade_word: string | null;
}

/** 一张标注图（含属性与向量状态） */
export interface AnnotationItem {
  id: number;
  file_name: string;
  image_url: string;
  row_no: number | null;
  enabled: number;
  embedding_model: string | null;
  embedding_dim: number | null;
  embedded_time: string | null;
  /** 0/1，后端以 (embedding IS NOT NULL) 下发 */
  has_embedding: number;
  attributes?: AnnotationAttributeRow[];
}

export interface AnnotationListResult {
  total: number;
  items: AnnotationItem[];
  image_count: number;
  attr_count: number;
  embedded_count: number;
}

/**
 * 标注表格导入摘要。
 * unknown_metrics / unknown_grade_words 非空即说明解析或词表有漏，页面需显式告警。
 */
export interface AnnotationImportResult {
  total_rows: number;
  inserted: number;
  updated: number;
  attr_total: number;
  unknown_metrics: string[];
  unknown_grade_words: string[];
  warnings: string[];
}

export interface AnnotationJobStatus {
  job_id: string;
  status: "running" | "completed" | "partial";
  total: number;
  done: number;
  failed: number;
  error: string | null;
}

export async function importAnnotationXlsx(
  file: File,
  clearExisting = false,
): Promise<AnnotationImportResult> {
  const fd = new FormData();
  fd.append("file", file);
  fd.append("clear_existing", String(clearExisting));
  const res = await resourceFetch(`${API_BASE}/resource/annotations/import`, {
    method: "POST",
    body: fd,
  });
  return res.json();
}

export async function listAnnotations(
  params: {
    limit?: number;
    offset?: number;
  } = {},
): Promise<AnnotationListResult> {
  const qs = new URLSearchParams();
  qs.set("limit", String(params.limit ?? 50));
  qs.set("offset", String(params.offset ?? 0));
  const res = await resourceFetch(`${API_BASE}/resource/annotations?${qs}`);
  return res.json();
}

/** 启动向量生成；force=true 全部重算，否则只补算缺失/模型不符的。 */
export async function startAnnotationEmbedding(
  force = false,
): Promise<AnnotationJobStatus> {
  const res = await resourceFetch(
    `${API_BASE}/resource/annotations/embeddings/rebuild?force=${force}`,
    { method: "POST" },
  );
  return res.json();
}

export async function fetchAnnotationJob(
  jobId: string,
): Promise<AnnotationJobStatus> {
  const res = await resourceFetch(
    `${API_BASE}/resource/annotation-jobs/${jobId}`,
  );
  return res.json();
}

export async function clearAnnotations(): Promise<{ deleted: number }> {
  const res = await resourceFetch(`${API_BASE}/resource/annotations`, {
    method: "DELETE",
  });
  return res.json();
}
