"""评价流程编排。

串联整条链（当前为「全 LLM 评分」阶段，RAG / POI 之后接入）：

  文本输入
    → ① 街巷识别（LLM）           落 ai_analysis_task / ai_analysis_result
    → ①.3 街区类型匹配（开关）      LLM 给 7 种类型打匹配度，停在 awaiting_type
                                  等用户选定，评分按该类型的一级权重聚合
    → ①.5 图片属性匹配（仅照片）   照片与人工标注库比向量，Top-1 的图片属性
                                  落 evaluation_image_match / _attribute
    → ② 取画像事实               按识别名称检索 Chroma 画像
    → ③ 分 5 批指标评分（LLM）     每批一个一级维度，产出 75 个整数 1~5
    → ④ 入库 + 逐层聚合           street_metric_score → street_dimension_score
    → ⑤ 生成报告（LLM）           回写 street_evaluation.total_score / ai_summary
  全程 Prompt 落 ai_prompt_log。

事务策略：LLM 调用耗时，不长开事务。识别+建任务一个事务；最终入库一个事务。
Prompt 日志各自独立短事务写入，保证即便后续失败也留痕。
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from pathlib import Path

from app.core.config import get_settings
from app.core.logging import get_logger, task_logging
from app.db import repository as repo
from app.db.session import connection_scope
from app.services import amap_service
from app.services import benchmark_service
from app.services import display_config_service
from app.services import progress_service as progress
from app.services import prompt_builder as pb
from app.services import scoring_service
from app.services import similar_street_service
from app.services import retriever
from app.services.annotation import matcher
from app.services.llm_client import chat, chat_vision

logger = get_logger(__name__)

# 任务提交线程池：接收 POST 后立即返回，分析在后台跑。
# max_workers=5 表示最多 5 个分析任务并行（文档建议值）。
_task_executor = ThreadPoolExecutor(max_workers=5, thread_name_prefix="analysis")

# ──────────────── 取消（协作式） ────────────────
# LLM 调用本身无法被强制打断，取消采用协作式：cancel 接口置内存标志并立即返回，
# pipeline 在每两个 LLM 调用之间检查 check_cancel()——识别后、五维度评分前、
# 总结前、保存前——命中即抛 _TaskCancelled 提前收尾，DB 状态置 cancelled。
_cancel_flags: set[int] = set()
_cancel_lock = threading.Lock()


class _TaskCancelled(Exception):
    """任务被用户取消的内部信号。"""


class StreetTypeNotFound(Exception):
    """确认类型时传入的 street_type_id 不存在（API 转 400）。"""


class TaskStateConflict(ValueError):
    """任务已不处于预期的等待态：已被另一次请求推进，或已取消/结束（API 转 409）。

    与其他 ValueError（如地点缺失，属输入问题）分开，前端据此判断「已有人处理过，
    切回时间线即可」还是「需要提示用户改输入」。
    """


def _raise_transition_lost(conn: Any, task_id: int, waiting_label: str) -> None:
    """条件 UPDATE 未命中时，区分任务不存在与状态不符并抛出。"""
    task = repo.get_ai_task(conn, task_id)
    if task is None:
        raise ValueError("任务不存在")
    raise TaskStateConflict(
        f"任务当前状态为 {task['status']}，不处于{waiting_label}状态"
    )


class StreetNotRecognized(Exception):
    """识别置信度过低：模型正常作答「认不出」，不是系统故障。

    仍然终止本次点评（任务置 failed、前端提示换图），但它属于**预期结果**而非
    错误，故 _run_pipeline 对其单独处理：记 WARNING 且不打堆栈。用 ERROR +
    traceback 表达一个正常的业务判定会掩盖真正的故障。
    """


@task_logging
def request_cancel(task_id: int) -> dict[str, Any]:
    """请求取消任务，立即返回不等待后台线程真正停下。

    返回 {"task_id", "status", "cancelled": bool}。
    - 任务不存在 → ValueError（API 转 404）
    - 已终态（completed/failed/cancelled）→ cancelled=False，原状态返回
    - pending/analyzing/awaiting_confirm → 置内存标志 + 立即把 DB 改 cancelled，
      cancelled=True。awaiting_confirm 不在终态集合内，故等待确认期间同样可取消
      （此时没有后台线程在跑，置标志只是为防确认请求与取消并发时继续评分）。
    """
    with connection_scope() as conn:
        row = repo.get_task_progress(conn, task_id)
        if row is None:
            raise ValueError("任务不存在")
        if row["status"] in {"completed", "failed", "cancelled"}:
            return {"task_id": task_id, "status": row["status"], "cancelled": False}
        with _cancel_lock:
            _cancel_flags.add(task_id)
        repo.update_ai_task(
            conn, task_id, status="cancelled",
            current_stage="cancelled", stage_message="分析已取消",
        )
    logger.info('已收到取消请求')
    return {"task_id": task_id, "status": "cancelled", "cancelled": True}


def check_cancel(task_id: int) -> None:
    """LLM 调用之间的取消检查点：已取消则抛 _TaskCancelled 中断 pipeline。"""
    with _cancel_lock:
        hit = task_id in _cancel_flags
    if hit:
        raise _TaskCancelled


def _clear_cancel_flag(task_id: int) -> None:
    with _cancel_lock:
        _cancel_flags.discard(task_id)


@task_logging
def _log_prompt(
    task_id: int | None,
    stage: str,
    prompt_text: str,
    response_text: str,
    model: str,
    token_usage: int | None,
) -> None:
    """独立短事务写一条 Prompt 日志，失败不影响主流程。"""
    try:
        with connection_scope() as conn:
            repo.create_prompt_log(
                conn, task_id, stage, prompt_text, response_text, model, token_usage
            )
    except Exception:  # noqa: BLE001 - 日志失败不应中断评价
        logger.warning('Prompt 日志写入失败')
        logger.debug(
            "Prompt 日志详情 stage=%s task=%s", stage, task_id, exc_info=True,
        )


# ──────────────── ① 街巷识别 ────────────────

# 识图 prompt 暂硬编码（与文字识别同形输出）；如需可配再补 ai_prompt_template 种子。
_RECOGNIZE_IMAGE_SYSTEM = (
    "你是一名中国城市地点识别专家。根据用户提供的街景照片，判断其所在的评价对象。"
    "评价对象可以是街巷/街区，也可以是具体的商场、购物中心、商业综合体、地标建筑或景区："
    "照片中能认出具体场所（如商场招牌、地标建筑）时，保留该场所的规范名称，"
    "不要替换成它所在的街道或道路；只能认出街道时返回街道名。"
    "只返回 JSON，不要多余文字。"
)
_RECOGNIZE_IMAGE_USER = (
    "请识别这张街景照片所在的评价对象，返回 JSON："
    '{{"streetName": "评价对象的规范名称：街道填街道名，具体场所填场所名", '
    '"city": "城市", "district": "区", "confidence": 0~1 置信度}}。'
    "{city_hint}"
)


# 置信度低于此值视为「认不出」。照片确认流程开启时不再据此终止任务，
# 而是带着这个判定进入确认卡，提示用户直接输入地点或换图。
LOW_CONFIDENCE_THRESHOLD = 0.5


def _is_low_confidence(value: Any) -> bool:
    """置信度是否低于阈值。

    None（模型未返回）与非数值一律视为「不低」—— 无法判定时不误杀。
    """
    if value is None:
        return False
    try:
        return float(value) < LOW_CONFIDENCE_THRESHOLD
    except (TypeError, ValueError):
        return False


def _assert_recognized(recog: dict[str, Any]) -> dict[str, Any]:
    """识别结果置信度兜底（文字 / 图片两条路径统一）。

    置信度低于阈值视为识别失败，抛 StreetNotRecognized 终止本次点评；
    None / 非数值放行（无法判定，不误杀）。

    抛专属异常而非 ValueError，是为了让 _run_pipeline 能把「模型认不出」与真正的
    故障区分开 —— 前者是预期结果，日志记 WARNING 不打堆栈。

    照片确认流程开启时**不走这个断言**（调用方传 assert_confidence=False）：
    认不出恰恰是最该问用户的情形，交由确认卡提示输入地点或换图。
    """
    if _is_low_confidence(recog.get("confidence")):
        raise StreetNotRecognized(
            "无法识别街道，请换一张更清晰、含街道标识的照片或改用文字输入"
        )
    return recog


@task_logging
def recognize_street(content: str, city_hint: str | None, task_id: int) -> dict[str, Any]:
    hint = f"\n用户提供的城市线索：{city_hint}" if city_hint else ""
    with connection_scope() as conn:
        rp = pb.render_template(
            conn, "recognize",
            variables={"content": content, "city_hint": hint},
        )
    # 识别街名对时效/地名准确度敏感，全局联网开启时对该阶段强制联网
    resp = chat(
        rp.system, rp.user, model=rp.model,
        temperature=rp.temperature if rp.temperature is not None else 0.3,
        forced_search=True,
    )
    _log_prompt(task_id, "recognize", resp.prompt_text, resp.text, resp.model, resp.token_usage)
    data = resp.parse_json()
    return _assert_recognized({
        "street_name": (data.get("streetName") or content).strip(),
        "city": data.get("city"),
        "district": data.get("district"),
        "confidence": data.get("confidence"),
        "raw": resp.text,
    })


@task_logging
def recognize_street_from_image(
    image_path: str,
    city_hint: str | None,
    task_id: int,
    *,
    assert_confidence: bool = True,
) -> dict[str, Any]:
    """从街景照片识别街道，返回结构与 recognize_street 完全一致。

    :param assert_confidence: True（默认，保持原行为）时低置信度抛
        StreetNotRecognized；确认流程开启时传 False —— 认不出要交给用户处理，
        不是终止任务。
    """
    hint = f"\n用户提供的城市线索：{city_hint}" if city_hint else ""
    resp = chat_vision(
        _RECOGNIZE_IMAGE_SYSTEM,
        _RECOGNIZE_IMAGE_USER.format(city_hint=hint),
        image_path,
        temperature=0.3,
    )
    _log_prompt(task_id, "recognize", resp.prompt_text, resp.text, resp.model, resp.token_usage)
    data = resp.parse_json()
    recog = {
        "street_name": (data.get("streetName") or "").strip(),
        "city": data.get("city"),
        "district": data.get("district"),
        "confidence": data.get("confidence"),
        "raw": resp.text,
    }
    return _assert_recognized(recog) if assert_confidence else recog


# ──────────────── ①.3 街区类型匹配 ────────────────

def _clamp_unit(value: Any) -> float:
    """匹配度收敛到 0~1，非数值视为 0。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if v != v:  # NaN
        return 0.0
    return round(max(0.0, min(1.0, v)), 4)


def normalize_type_candidates(
    data: Any, street_types: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """把模型返回整理成与 street_types 同序的 [{code, match_score, reason}]。

    未知 code 丢弃、重复 code 取第一条、缺失的类型补 0；一条有效结果都没有时
    返回空列表，前端据此提示「AI 未能给出判断」。
    """
    items = data.get("types") if isinstance(data, dict) else None
    known = {t["code"] for t in street_types}
    by_code: dict[str, dict[str, Any]] = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        code = item.get("code")
        if code not in known or code in by_code:
            continue
        by_code[code] = {
            "code": code,
            "match_score": _clamp_unit(item.get("match_score")),
            "reason": str(item.get("reason") or "").strip(),
        }
    if not by_code:
        return []
    return [
        by_code.get(t["code"], {"code": t["code"], "match_score": 0.0, "reason": ""})
        for t in street_types
    ]


@task_logging
def classify_street_type(
    street_name: str,
    city: str | None,
    district: str | None,
    street_types: list[dict[str, Any]],
    task_id: int,
) -> list[dict[str, Any]]:
    location = " · ".join(p for p in (city, district) if p)
    variables = {
        "street_name": street_name,
        "location": f"（{location}）" if location else "",
        "type_block": pb.build_type_block(street_types),
    }
    with connection_scope() as conn:
        rp = pb.render_template(conn, "classify", variables=variables)
    # 判断类型要知道街区的业态与历史，联网开启时对该阶段强制联网
    resp = chat(
        rp.system, rp.user, model=rp.model,
        temperature=rp.temperature if rp.temperature is not None else 0.3,
        forced_search=True,
    )
    _log_prompt(task_id, "classify", resp.prompt_text, resp.text, resp.model, resp.token_usage)
    return normalize_type_candidates(resp.parse_json(), street_types)


# ──────────────── ①.5 图片属性匹配（仅照片点评） ────────────────

@task_logging
def match_image_attributes(
    task_id: int,
    evaluation_id: int,
    image_path: str,
    metric_tree: list[dict[str, Any]],
) -> None:
    """把上传照片与人工标注库比对，取 Top-1 的图片属性赋给本次点评。

    全程 try/except 只记 warning：**匹配失败绝不能让整次点评失败**。属性是增量
    信息，拿不到就退化成接入本功能之前的行为（与 _log_prompt / update_progress
    失败静默的取舍一致）。

    本版不设阈值，无条件取 Top-1；相似度与 Top-N 候选都落库并打进日志 —— UI 上
    不展示相似度，日志与 evaluation_image_match 表是判断匹配质量的主要抓手。
    """
    try:
        # 属性指标名全部属于 SPACE（空间美学）维度，限定后再建映射，
        # 避免与其他维度的同名指标误撞
        name_to_metric_id = {
            row["metric_name"]: row["metric_id"]
            for row in metric_tree
            if row.get("dim_code") == "SPACE"
        }

        with connection_scope() as conn:
            match = matcher.match_image(conn, image_path)
            if match is None:
                logger.info('未命中图片，跳过图片属性匹配')
                return

            attrs = repo.get_annotation_attributes(conn, match.annotation_id)
            rows: list[dict[str, Any]] = []
            unmatched_names: list[str] = []
            for a in attrs:
                metric_name = a.get("metric_name")
                metric_id = name_to_metric_id.get(metric_name) if metric_name else None
                if metric_name and metric_id is None:
                    unmatched_names.append(metric_name)
                rows.append(
                    {
                        "metric_id": metric_id,
                        "metric_name": metric_name,
                        "grade_word": a.get("grade_word"),
                        "raw_text": a["raw_text"],
                    }
                )

            repo.create_evaluation_image_match(
                conn,
                evaluation_id,
                annotation_id=match.annotation_id,
                similarity=match.similarity,
                candidates=match.candidates,
                embedding_model=match.model,
                attr_count=len(rows),
            )
            repo.bulk_insert_evaluation_image_attributes(conn, evaluation_id, rows)

        top5 = "、".join(
            f"{c['file_name']}({c['similarity']})" for c in match.candidates
        )
        logger.info('命中图片：%s', match.file_name)
        logger.debug(
            "图片匹配详情 similarity=%.5f 属性=%d Top-%d=[%s]",
            match.similarity, len(rows), len(match.candidates), top5,
        )
        if unmatched_names:
            logger.warning(
                '有 %d 个图片属性未关联指标，前端不会渲染',
                len(unmatched_names),
            )
            logger.debug(
                '未关联图片属性明细：%s',
                "、".join(sorted(set(unmatched_names))),
            )
    except Exception as exc:  # noqa: BLE001 - 匹配失败不拖垮整条点评
        logger.warning('图片属性匹配失败，本次点评不带图片属性')
        logger.debug(
            '图片属性匹配异常：%s: %s',
            type(exc).__name__, exc,
            exc_info=True,
        )


# ──────────────── ③ 分批评分（并发） ────────────────

@task_logging
def _score_one_dimension(
    street_name: str,
    batch: dict[str, Any],
    facts: str,
    task_id: int,
    benchmark_block: str = "",
) -> list[dict[str, Any]]:
    """对单个一级维度的指标评分。线程内独立开连接取模板、写日志。

    benchmark_block 为标杆参照段（无锚点/通用路径恒为 ""，prompt 与原先一致）。
    返回 [{"code", "score", "reason"}]。
    """
    variables = {
        "street_name": street_name,
        "dim_name": batch["dim_name"],
        "facts": facts,
        "metric_count": len(batch["metrics"]),
        "metrics_block": pb.build_metrics_block(batch["metrics"]),
        "benchmark_block": benchmark_block,
    }
    with connection_scope() as conn:
        rp = pb.render_template(
            conn, "score", dim_code=batch.get("dim_code"), variables=variables
        )
    expected = len(batch["metrics"])
    logger.info("维度「%s」开始评分", batch["dim_name"])
    logger.debug(
        "维度「%s」评分 prompt：\n[SYSTEM]\n%s\n[USER]\n%s",
        batch["dim_name"], rp.system, rp.user,
    )
    t0 = time.monotonic()
    resp = chat(
        rp.system, rp.user, model=rp.model,
        temperature=rp.temperature if rp.temperature is not None else 0.3,
    )
    elapsed = time.monotonic() - t0
    _log_prompt(
        task_id, f"score:{batch['dim_name']}", resp.prompt_text,
        resp.text, resp.model, resp.token_usage,
    )
    data = resp.parse_json()
    scores = data.get("scores", [])
    logger.info("维度「%s」评分完成", batch["dim_name"])
    logger.debug(
        "维度「%s」评分详情：耗时 %.1fs，返回 %d/%d 项，tokens=%s",
        batch["dim_name"], elapsed, len(scores), expected, resp.token_usage,
    )
    if len(scores) < expected:
        logger.warning(
            "维度「%s」指标不完整，缺失项将使用兜底分",
            batch["dim_name"],
        )
        logger.debug(
            "维度「%s」返回指标数：期望 %d，实际 %d",
            batch["dim_name"], expected, len(scores),
        )
    return scores


@task_logging
def score_all_metrics(
    street_name: str,
    metric_tree: list[dict[str, Any]],
    facts: "retriever.StreetFacts",
    task_id: int,
    *,
    type_code: str | None = None,
) -> dict[int, dict[str, Any]]:
    """5 个一级维度并发评分，返回 {metric_id: {"score", "reason"}}。

    type_code 非空且该类型有标杆锚点时，逐维度注入标杆参照段（软参照）；
    通用路径（None）prompt 与原先完全一致。

    每个维度只拿与其相关的裁剪 facts（tag 驱动），节省 token；
    每完成一个维度即更新进度（计数式：20 + N*13），文案「已完成 N/5 维度评分」。

    同时下发 stage_detail 结构化名单：done 数组按真实完成顺序累加（并发下不等于
    batches 的 dim_sort 顺序），失败的维度记 ok=False。前端据此显示「第 N 个完成的
    是谁」并把兜底维度与真正成功的区分开 —— 单靠 stage_message 那句文案只带得出
    最新一个，且 SSE 每秒才推一帧、同秒内完成的两个维度会丢掉中间帧。
    """
    code_to_id = {m["metric_code"]: m["metric_id"] for m in metric_tree}
    batches = pb.group_metrics_by_dimension(metric_tree)
    fallback = "（暂无结构化事实数据，请基于该街区的公开常识进行合理评估。）"
    total = len(batches)
    result: dict[int, dict[str, Any]] = {}
    done = 0
    failed_dims: list[str] = []
    # 按完成顺序累加的名单，随每帧进度下发给前端
    done_list: list[dict[str, Any]] = []
    all_names = [b["dim_name"] for b in batches]

    def _facts_for(batch: dict[str, Any]) -> str:
        """按维度裁剪 facts；空则给兜底文案。"""
        return facts.to_prompt_facts_for(batch.get("dim_code")).strip() or fallback

    logger.info('开始维度评分')
    logger.debug(
        '开始并发评分：%d 个一级维度 → %s',
        total, "、".join(all_names),
    )

    # 评分起始帧：让前端在第一个维度回来之前就能显示全部维度名并进入 scoring 阶段
    # （否则从画像 20 到首个维度完成之间没有任何 scoring 信号）
    progress.update_progress(
        task_id, progress.SCORE_BASE, "scoring",
        f"正在并发评分 {total} 个维度",
        stage_detail={"all": all_names, "done": [], "total": total},
    )

    with ThreadPoolExecutor(max_workers=total, thread_name_prefix="score") as pool:
        future_to_dim = {}
        for b in batches:
            # 通用路径（无锚点）不传 benchmark_block，调用签名与原先完全一致
            block = benchmark_service.build_benchmark_block(type_code, b["metrics"])
            extra = {"benchmark_block": block} if block else {}
            future_to_dim[
                pool.submit(
                    _score_one_dimension, street_name, b, _facts_for(b), task_id, **extra
                )
            ] = b["dim_name"]
        for future in as_completed(future_to_dim):
            dim_name = future_to_dim[future]
            ok = True
            try:
                scores = future.result()
            except Exception as exc:  # noqa: BLE001 - 单维度失败不拖垮整体，缺失项后面兜底补 3
                # 错误保留简明影响，DEBUG 记录堆栈。
                ok = False
                failed_dims.append(dim_name)
                logger.error(
                    "维度「%s」评分失败，使用兜底分",
                    dim_name,
                )
                logger.debug(
                    "维度「%s」评分异常：%s: %s",
                    dim_name, type(exc).__name__, exc,
                    exc_info=True,
                )
                _log_prompt(
                    task_id, f"score-error:{dim_name}", "(见 error_message)",
                    f"{type(exc).__name__}: {exc}", "-", None,
                )
                scores = []
            for item in scores:
                mid = code_to_id.get(item.get("code"))
                if mid is None:
                    logger.warning("维度「%s」返回未知指标，已忽略", dim_name)
                    logger.debug(
                        "维度「%s」未知指标 code=%r",
                        dim_name, item.get("code"),
                    )
                    continue
                s = _clamp_score(item.get("score"))
                result[mid] = {"score": s, "reason": (item.get("reason") or "")[:500]}
            done += 1
            done_list.append({"name": dim_name, "ok": ok})
            progress.update_progress(
                task_id, progress.score_progress(done, total),
                "scoring", f"已完成 {done}/{total} 维度评分（最新：{dim_name}）",
                stage_detail={
                    "all": all_names,
                    "done": list(done_list),
                    "total": total,
                },
            )

    if failed_dims:
        logger.error(
            '评分阶段有 %d/%d 个维度失败：%s',
            len(failed_dims), total, "、".join(failed_dims),
        )
    else:
        logger.info('维度评分完成')

    # 兜底：模型漏掉/失败的指标给中位分 3，保证 75 项齐全可聚合
    scored_before = len(result)
    for m in metric_tree:
        result.setdefault(m["metric_id"], {"score": 3, "reason": "(模型未返回，默认中位分)"})
    filled = len(result) - scored_before
    if filled:
        logger.warning(
            '共 %d/%d 个指标缺失，已兜底补中位分 3',
            filled, len(metric_tree),
        )

    return result


def _clamp_score(value: Any) -> int:
    try:
        s = int(round(float(value)))
    except (TypeError, ValueError):
        return 3
    return max(1, min(5, s))


def _benchmark_normalized_scores(
    street_name: str,
    metric_tree: list[dict[str, Any]],
    facts: "retriever.StreetFacts",
    task_id: int,
    k: float,
) -> dict[int, dict[str, Any]]:
    """专家标杆街巷：真实 LLM 评分保留依据，再逐项满分归一化。

    标杆自身也有弱项，但专家结论仍为满分：按校准期算得的 k 线性拉伸
    （1→1 不动，标杆水平→5），reason 保留 LLM 依据并注明原始分。
    不注入自身锚点参照（避免循环参照），进度契约由 score_all_metrics 维持。
    """
    scored = score_all_metrics(street_name, metric_tree, facts, task_id)
    for item in scored.values():
        raw = item["score"]
        item["score"] = scoring_service.normalize_score(raw, k)
        item["reason"] = (item.get("reason", "") + f"（标杆满分归一化：原始{raw}分）")[:500]
    return scored


# ──────────────── ⑤ 报告 ────────────────

@task_logging
def generate_report(
    street_name: str,
    total_score: float,
    dimension_scores: list[dict[str, Any]],
    task_id: int,
) -> str:
    variables = {
        "street_name": street_name,
        "total_score": total_score,
        "dim_block": pb.build_dim_block(dimension_scores),
    }
    with connection_scope() as conn:
        rp = pb.render_template(conn, "report", variables=variables)
    resp = chat(
        rp.system, rp.user, model=rp.model,
        temperature=rp.temperature if rp.temperature is not None else 0.3,
    )
    _log_prompt(task_id, "report", resp.prompt_text, resp.text, resp.model, resp.token_usage)
    try:
        return pb.render_report_summary(resp.parse_json())
    except Exception:  # noqa: BLE001
        return resp.text.strip()


# ──────────────── 编排入口（异步） ────────────────

def submit_text_analysis(content: str, city_hint: str | None = None) -> dict[str, Any]:
    """提交文本分析：建任务 → 丢到后台线程池 → 立即返回 {task_id, status}。"""
    with connection_scope() as conn:
        task_id = repo.create_ai_task(
            conn, task_no=None, input_type="text", text_input=content, status="pending"
        )
    _task_executor.submit(_run_pipeline, task_id, content, city_hint)
    return {"task_id": task_id, "status": "pending"}


def submit_image_analysis(
    rel_url: str, abs_path: str, city_hint: str | None = None
) -> dict[str, Any]:
    """提交图片分析：建任务（存相对 url）→ 后台线程池（识别用磁盘绝对路径）→ 立即返回。

    **在入口按开关分叉**，而不是在链路内部分支：
    - 开关开启 → _run_recognize_phase，识别完停在 awaiting_confirm 等用户确认
    - 开关关闭 → _run_pipeline，即改动前的原函数（与文字点评同一个）

    这样「关掉开关」等于回到改动前的代码路径，是真正的回退开关；若改成「照片永远
    走双段、只是不暂停」，双段拆分自身的 bug 就无法靠关开关规避。

    :param rel_url: 对外相对路径 /static/uploads/<uuid>.ext，入库供前端展示。
    :param abs_path: 本地磁盘绝对路径，仅用于识别时 base64 读图，不入库。
    """
    with connection_scope() as conn:
        task_id = repo.create_ai_task(
            conn, task_no=None, input_type="image",
            text_input=None, image_url=rel_url, status="pending",
        )
    if display_config_service.is_enabled(CONFIRM_LOCATION_BLOCK):
        logger.debug(
            "走照片地点确认流程（_run_recognize_phase）",
            extra={"task_id": task_id},
        )
        _task_executor.submit(_run_recognize_phase, task_id, abs_path, city_hint)
    else:
        logger.debug(
            "照片地点确认已关闭，走原链路（_run_pipeline）",
            extra={"task_id": task_id},
        )
        _task_executor.submit(_run_pipeline, task_id, None, city_hint, abs_path)
    return {"task_id": task_id, "status": "pending"}


# ──────────────── 照片地点确认（两段式） ────────────────

# 功能开关的 block_key（复用 analytics_display_config 的 flow 分组）
CONFIRM_LOCATION_BLOCK = "image_confirm_location"
# 文字点评自动封面开关（同属 flow 分组）
TEXT_COVER_BLOCK = "text_auto_cover"
# 评分是否参考街巷画像（POI 聚合事实）开关（同属 flow 分组）
SCORE_FACTS_BLOCK = "score_use_facts"


@task_logging
def _run_recognize_phase(
    task_id: int, image_path: str, city_hint: str | None = None
) -> None:
    """第一段：只做识别，然后置 awaiting_confirm 收尾，等用户确认。

    刻意**不建 street / street_evaluation** —— 用户可能否掉这个地点，先建会在
    street 表留下垃圾行。识别结果暂存 ai_analysis_result（matched_street_id 留空，
    确认后回填），确认接口据它预填。

    低置信度不抛 StreetNotRecognized：认不出恰恰最该问用户，交由确认卡提示输入。
    """
    t_start = time.monotonic()
    logger.info('开始图片点评')
    logger.debug(
        '开始（照片确认流程）：city_hint=%s', city_hint or "-",
    )
    try:
        with connection_scope() as conn:
            repo.update_ai_task(conn, task_id, status="analyzing")

        check_cancel(task_id)
        progress.set_stage(task_id, progress.STAGE_RECOGNIZE)
        recog = recognize_street_from_image(
            image_path, city_hint, task_id, assert_confidence=False
        )
        low_confidence = _is_low_confidence(recog.get("confidence"))
        street_name = recog["street_name"]
        logger.info('识别地点：%s', street_name or "未识别")
        logger.debug(
            '识别完成：街区=%s，城市=%s，置信度=%s%s',
            street_name or "(未识别)", recog.get("city"),
            recog.get("confidence"), "（低置信度）" if low_confidence else "",
        )

        check_cancel(task_id)
        with connection_scope() as conn:
            repo.create_ai_result(
                conn, task_id,
                recognized_street=street_name or None,
                recognized_city=recog.get("city"),
                confidence=recog.get("confidence"),
                matched_street_id=None,  # 确认后建 street 时回填
                raw_response=json.dumps(
                    {k: recog.get(k) for k in
                     ("street_name", "city", "district", "confidence")},
                    ensure_ascii=False,
                ),
            )
        # 置等待确认态。stage_detail 带 low_confidence 供前端换文案
        progress.update_progress(
            task_id,
            progress.STAGE_AWAIT_CONFIRM[1],
            progress.STAGE_AWAIT_CONFIRM[0],
            progress.STAGE_AWAIT_CONFIRM[2],
            stage_detail={"low_confidence": low_confidence},
        )
        # 条件更新（仅当仍为 analyzing）：取消请求可能恰好落在最后一次
        # check_cancel 之后，无条件写会把 cancelled 复活成待确认态，
        # 用户就会看到一个已取消任务的确认卡。
        with connection_scope() as conn:
            moved = repo.set_task_awaiting(conn, task_id, "awaiting_confirm")
        if not moved:
            logger.debug('在置待确认前已终止，不再进入确认态')
            return
        logger.info('等待确认地点')
        logger.debug(
            '等待用户确认地点（识别耗时 %.1fs）',
            time.monotonic() - t_start,
        )
    except _TaskCancelled:
        logger.info('已取消，识别阶段提前结束')
        with connection_scope() as conn:
            repo.update_ai_task(
                conn, task_id, status="cancelled",
                current_stage="cancelled", stage_message="分析已取消",
            )
    except Exception as exc:  # noqa: BLE001 - 后台任务统一兜底
        logger.error('识别阶段失败，任务已终止')
        logger.debug(
            '识别阶段异常：%s: %s', type(exc).__name__, exc,
            exc_info=True,
        )
        with connection_scope() as conn:
            repo.update_ai_task(
                conn, task_id, status="failed",
                stage_message="识别失败", error_message=str(exc)[:500],
            )
    finally:
        # 本段到此结束（无论成功进入待确认、还是取消/失败），取消标志都要清掉：
        # 它是「本次后台执行」的协作信号，留着会让用户确认后的评分阶段一启动
        # 就被旧标志判为已取消。确认后若要再取消，会重新置标志。
        _clear_cancel_flag(task_id)


@task_logging
def replace_image_and_recognize(
    task_id: int, rel_url: str, abs_path: str, city_hint: str | None = None
) -> dict[str, Any]:
    """换一张照片，在**同一个 task 上**重新识别。立即返回，识别在后台跑。

    保留同一个 taskId（而非取消旧任务 + 新建）：换图是「这次点评的一次重试」，
    不是另一次点评。复用同一条任务记录可以让历史里只留一条终态，不会堆积
    cancelled 的半截任务，前端 URL 的 taskId 也不必跟着变。

    旧图片文件与旧识别结果行一并清掉 —— 它们都是针对旧照片的，留着会让确认接口
    预填出上一张图的地点，也会让 _run_scoring_phase 误判「已有识别结果」。

    :raises ValueError: 任务不存在 / 不处于 awaiting_confirm / 不是图片任务
    """
    with connection_scope() as conn:
        task = repo.get_ai_task(conn, task_id)
        if task is None:
            raise ValueError("任务不存在")
        if task["status"] != "awaiting_confirm":
            raise ValueError(f"任务当前状态为 {task['status']}，不处于待确认状态")
        if task.get("input_type") != "image":
            raise ValueError("只有照片点评任务可以更换图片")
        old_image_url = task.get("image_url")
        # 换图即重置：清掉旧识别结果，置回 analyzing 并写入新图地址
        repo.delete_ai_results_by_task(conn, task_id)
        repo.update_ai_task(conn, task_id, status="analyzing", image_url=rel_url)

    # 删旧图（失败不影响主流程，仅留痕）
    if old_image_url and old_image_url != rel_url:
        try:
            Path(get_settings().upload_dir, Path(old_image_url).name).unlink(
                missing_ok=True
            )
        except OSError:
            logger.warning('删除旧图失败，已继续识别')
            logger.debug('删除旧图异常：%s', old_image_url, exc_info=True)

    # 换图后重新进入识别阶段。取消标志由上一段的 finally 清过，这里是干净的。
    _task_executor.submit(_run_recognize_phase, task_id, abs_path, city_hint)
    logger.info('已更换照片，重新识别')
    return {"task_id": task_id, "status": "analyzing"}


def get_confirm_info(task_id: int) -> dict[str, Any] | None:
    """取待确认详情（供确认页预填）。

    :return: 待确认结构；任务不存在返回 None
    :raises ValueError: 任务不处于 awaiting_confirm（状态机不可乱入）
    """
    with connection_scope() as conn:
        task = repo.get_ai_task(conn, task_id)
        if task is None:
            return None
        if task["status"] != "awaiting_confirm":
            raise ValueError(f"任务当前状态为 {task['status']}，不处于待确认状态")
        result = repo.get_ai_result_by_task(conn, task_id)

    recog = _parse_raw_response((result or {}).get("raw_response"))
    confidence = (result or {}).get("confidence")
    # 上一次改写归一化失败的提示（_back_to_awaiting_confirm 写入），
    # 让用户知道为什么又回到了这张卡上
    stage_detail = task.get("stage_detail")
    if isinstance(stage_detail, (str, bytes)):
        stage_detail = _parse_raw_response(stage_detail)
    confirm_error = (
        stage_detail.get("confirm_error") if isinstance(stage_detail, dict) else None
    )
    return {
        "task_id": task_id,
        "image_url": task.get("image_url"),
        "street": (result or {}).get("recognized_street") or recog.get("street_name"),
        "city": (result or {}).get("recognized_city") or recog.get("city"),
        "district": recog.get("district"),
        "confidence": float(confidence) if confidence is not None else None,
        "low_confidence": _is_low_confidence(confidence),
        "confirm_error": confirm_error,
    }


def _parse_raw_response(raw: Any) -> dict[str, Any]:
    """ai_analysis_result.raw_response 可能是 dict（驱动已解码）或 str，统一成 dict。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (str, bytes)):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        if isinstance(data, dict):
            return data
    return {}


@task_logging
def confirm_location(task_id: int, street: str | None = None) -> dict[str, Any]:
    """用户确认地点，继续点评。立即返回，评分在后台跑。

    原子状态转移：awaiting_confirm → analyzing 用一条条件 UPDATE 完成，只有拿到
    affected=1 的那一次请求才提交后台任务。重复点击、多标签页同时提交、与取消并发时
    都不会跑两遍，也不会把 cancelled 改回 analyzing。

    :param street: None/空 = 采用 AI 识别结果（已规范化，直接进评分）；
        非空 = 用户改写的地点，归一化放到后台（见 _run_confirm_override_phase），
        走的仍是 recognize_street() 这条与文字点评一致的归一化路径。
    :raises TaskStateConflict: 任务不处于 awaiting_confirm
    :raises ValueError: 任务不存在 / 采用识别结果但未识别出地点
    """
    override = (street or "").strip()
    street_name = ""
    city: str | None = None
    district: str | None = None
    with connection_scope() as conn:
        if not repo.transition_task_status(conn, task_id, "awaiting_confirm", "analyzing"):
            _raise_transition_lost(conn, task_id, "待确认")
        task = repo.get_ai_task(conn, task_id) or {}
        result = repo.get_ai_result_by_task(conn, task_id) or {}
        image_url = task.get("image_url")
        if not override:
            recog_raw = _parse_raw_response(result.get("raw_response"))
            street_name = (
                result.get("recognized_street") or recog_raw.get("street_name") or ""
            ).strip()
            city = result.get("recognized_city") or recog_raw.get("city")
            district = recog_raw.get("district")
            if not street_name:
                # 抛出即回滚上面的状态转移，任务仍停在待确认
                raise ValueError("未能识别出地点，请直接输入地点名称或重新上传照片")

    # 由 rel_url 还原磁盘路径供图片属性匹配使用（abs_path 不入库，
    # 与 annotation_import_service._run_embedding_job 的还原方式一致）
    image_path: str | None = None
    if image_url:
        image_path = str(Path(get_settings().upload_dir) / Path(image_url).name)

    if override:
        # 归一化要调 LLM，放后台跑，避免确认卡冻住等待
        progress.update_progress(
            task_id,
            progress.STAGE_RECOGNIZE[1],
            progress.STAGE_RECOGNIZE[0],
            f"正在核对地点「{override}」",
        )
        _task_executor.submit(
            _run_confirm_override_phase, task_id, override, image_path
        )
        logger.info('用户改写地点为「%s」，后台归一化中', override)
        return {"task_id": task_id, "status": "analyzing"}

    # 采用 AI 识别结果：已规范化过，直接进后续阶段
    _task_executor.submit(
        _after_location, task_id, street_name, city, district, image_path
    )
    logger.info('已确认地点：%s', street_name)
    logger.debug(
        '已确认 AI 识别的地点：街区=%s，城市=%s，继续评分',
        street_name, city,
    )
    return {
        "task_id": task_id,
        "status": "analyzing",
        "street": street_name,
        "city": city,
        "district": district,
    }


@task_logging
def _run_confirm_override_phase(
    task_id: int, override: str, image_path: str | None
) -> None:
    """后台：把用户输入的地点归一化，然后续跑评分。

    归一化失败不判 failed，而是退回待确认态带上提示 —— 照片还在，让用户重输或换图。
    """
    t_start = time.monotonic()
    try:
        check_cancel(task_id)
        recog = recognize_street(override, None, task_id)
    except _TaskCancelled:
        logger.info('已取消，地点核对提前结束')
        with connection_scope() as conn:
            repo.update_ai_task(
                conn, task_id, status="cancelled",
                current_stage="cancelled", stage_message="分析已取消",
            )
        _clear_cancel_flag(task_id)
        return
    except StreetNotRecognized as exc:
        logger.warning('地点「%s」无法识别，等待重新确认', override)
        logger.debug('地点核对未识别：%s', exc)
        _back_to_awaiting_confirm(
            task_id, f"无法识别「{override}」，请换一个更具体的地点名称，或重新上传照片"
        )
        return
    except Exception as exc:  # noqa: BLE001 - 归一化失败退回确认，不毁掉整次点评
        logger.error('地点核对失败，等待重新确认')
        logger.debug(
            '地点核对异常 override=%s：%s: %s',
            override, type(exc).__name__, exc,
            exc_info=True,
        )
        _back_to_awaiting_confirm(task_id, f"核对地点失败：{exc}")
        return

    logger.info('已核对地点：%s', recog["street_name"])
    logger.debug(
        '地点归一化完成：「%s」→ %s / %s',
        override, recog["street_name"], recog.get("city"),
    )
    _after_location(
        task_id,
        recog["street_name"],
        recog.get("city"),
        recog.get("district"),
        image_path,
        confidence=recog.get("confidence"),
        t_start=t_start,
    )


@task_logging
def _back_to_awaiting_confirm(task_id: int, message: str) -> None:
    """退回待确认态，失败原因写 stage_detail.confirm_error 带给确认卡。

    不占用 error_message —— 那是「任务失败原因」，此刻任务并未失败。
    """
    detail: dict[str, Any] = {}
    try:
        with connection_scope() as conn:
            row = repo.get_task_progress(conn, task_id)
        if row and isinstance(row.get("stage_detail"), dict):
            detail = dict(row["stage_detail"])  # 保留 low_confidence
    except Exception as exc:  # noqa: BLE001
        logger.warning('读取 stage_detail 失败，仅写入本次提示')
        logger.debug('读取 stage_detail 异常：%s', exc, exc_info=True)
    detail["confirm_error"] = message

    progress.update_progress(
        task_id,
        progress.STAGE_AWAIT_CONFIRM[1],
        progress.STAGE_AWAIT_CONFIRM[0],
        progress.STAGE_AWAIT_CONFIRM[2],
        stage_detail=detail,
    )
    with connection_scope() as conn:
        # 条件更新：期间若被取消，不把 cancelled 复活
        moved = repo.set_task_awaiting(conn, task_id, "awaiting_confirm")
    if not moved:
        logger.debug('已终止，不再退回待确认态')
    _clear_cancel_flag(task_id)


@task_logging
def _run_pipeline(
    task_id: int, content: str | None, city_hint: str | None, image_path: str | None = None
) -> None:
    """后台执行整条评价链（识别 → 评分 → 报告），逐阶段更新进度。

    输入来源二选一：image_path 非空走识图分支，否则走文字分支；识别后阶段一致。

    这是**文字点评**的链路，也是照片地点确认开关关闭时照片点评走的链路 ——
    保持与接入确认流程之前完全一致的行为。识别之后的部分委托给
    _run_scoring_phase（两条路径共用），本函数只负责识别与异常兜底。
    """
    t_start = time.monotonic()
    logger.info('开始%s点评', "图片" if image_path else "文字")
    logger.debug(
        '开始：input_type=%s, city_hint=%s',
        "image" if image_path else "text", city_hint or "-",
    )
    try:
        with connection_scope() as conn:
            repo.update_ai_task(conn, task_id, status="analyzing")

        # ① 识别（文字 / 图片分支，返回结构一致）
        check_cancel(task_id)
        progress.set_stage(task_id, progress.STAGE_RECOGNIZE)
        if image_path:
            recog = recognize_street_from_image(image_path, city_hint, task_id)
        else:
            recog = recognize_street(content or "", city_hint, task_id)
        street_name = recog["street_name"]
        logger.info('识别地点：%s', street_name)
        logger.debug(
            '识别完成：街区=%s，城市=%s，置信度=%s',
            street_name, recog.get("city"), recog.get("confidence"),
        )
    except _TaskCancelled:
        logger.info('已取消，识别阶段提前结束')
        with connection_scope() as conn:
            repo.update_ai_task(
                conn, task_id, status="cancelled",
                current_stage="cancelled", stage_message="分析已取消",
            )
        _clear_cancel_flag(task_id)
        return
    except StreetNotRecognized as exc:
        # 模型正常作答「认不出」，属预期结果而非故障：记 WARNING 且不打堆栈。
        logger.warning('未能识别街道，点评已终止')
        logger.debug(
            '街道识别未通过：%s（耗时 %.1fs）',
            exc, time.monotonic() - t_start,
        )
        with connection_scope() as conn:
            repo.update_ai_task(
                conn, task_id, status="failed",
                stage_message="未能识别街道", error_message=str(exc)[:500],
            )
        _clear_cancel_flag(task_id)
        return
    except Exception as exc:  # noqa: BLE001 - 后台任务统一兜底，写明失败原因
        logger.error('点评识别失败，任务已终止')
        logger.debug(
            '点评识别异常：%s: %s（耗时 %.1fs）',
            type(exc).__name__, exc, time.monotonic() - t_start,
            exc_info=True,
        )
        with connection_scope() as conn:
            repo.update_ai_task(
                conn, task_id, status="failed",
                stage_message="分析失败", error_message=str(exc)[:500],
            )
        _clear_cancel_flag(task_id)
        return
    # 注意：识别成功的分支不在此清取消标志 —— 紧接着要调 _run_scoring_phase，
    # 它的 finally 会清。这里提前清会让「识别期间点的取消」对评分阶段失效。

    # ② 之后的全部阶段（类型选择 → 建街巷 → 评分 → 报告），与确认流程共用
    _after_location(
        task_id,
        street_name,
        recog.get("city"),
        recog.get("district"),
        image_path,
        confidence=recog.get("confidence"),
        t_start=t_start,
    )


def _upsert_recognized_location(
    conn: Any,
    task_id: int,
    street_name: str,
    city: str | None,
    district: str | None,
    confidence: float | None,
    street_id: int | None,
) -> None:
    """把最终采用的地点写进 ai_analysis_result：无行则插入，有行则覆盖。

    有行的情形：照片确认流程第一段已写过 AI 的识别结果，或类型选择前已先落了
    地点。覆盖地点名与 raw_response 是必要的 —— 用户改写了地点时，留着 AI 的
    原始猜测会与实际评分的街区不一致，追溯时误导；确认类型也靠这里读回地点。
    """
    existing = repo.get_ai_result_by_task(conn, task_id)
    if confidence is None and existing is not None:
        confidence = existing.get("confidence")
        confidence = float(confidence) if confidence is not None else None
    raw = json.dumps(
        {
            "street_name": street_name,
            "city": city,
            "district": district,
            "confidence": confidence,
        },
        ensure_ascii=False,
    )
    if existing is None:
        repo.create_ai_result(
            conn, task_id,
            recognized_street=street_name,
            recognized_city=city,
            confidence=confidence,
            matched_street_id=street_id,
            raw_response=raw,
        )
    else:
        repo.update_ai_result_street(
            conn, task_id,
            street_id=street_id,
            recognized_street=street_name,
            recognized_city=city,
            raw_response=raw,
        )


# 街区类型选择开关（同属 flow 分组）
STREET_TYPE_BLOCK = "street_type_select"


@task_logging
def _after_location(
    task_id: int,
    street_name: str,
    city: str | None,
    district: str | None,
    image_path: str | None = None,
    *,
    confidence: float | None = None,
    t_start: float | None = None,
) -> None:
    """地点既定后的分发：类型选择开启则先匹配类型并暂停，否则直接评分。

    关闭开关等于回到接入类型选择之前的代码路径（与照片确认开关同一取舍）。
    """
    if display_config_service.is_enabled(STREET_TYPE_BLOCK):
        _run_classify_phase(task_id, street_name, city, district, image_path, confidence=confidence)
    else:
        _run_scoring_phase(
            task_id, street_name, city, district, image_path,
            confidence=confidence, t_start=t_start,
        )


@task_logging
def _run_classify_phase(
    task_id: int,
    street_name: str,
    city: str | None,
    district: str | None,
    image_path: str | None = None,
    *,
    confidence: float | None = None,
) -> None:
    """类型匹配：落地点 → LLM 给 7 种类型打匹配度 → 置 awaiting_type 等用户选。

    与识别阶段一样**不建 street / street_evaluation**，评分阶段再建。
    匹配失败不判 failed：候选写空照样进入选择卡，由用户手动选。
    """
    try:
        check_cancel(task_id)
        with connection_scope() as conn:
            _upsert_recognized_location(
                conn, task_id, street_name, city, district, confidence, street_id=None
            )
            street_types = repo.list_street_types(conn)
        if not street_types:
            # 没配置任何类型时卡片无从选择，直接按模板权重评分
            logger.warning('未配置街区类型，跳过类型选择')
            _run_scoring_phase(task_id, street_name, city, district, image_path)
            return

        progress.set_stage(task_id, progress.STAGE_CLASSIFY)
        candidates: list[dict[str, Any]] = []
        try:
            candidates = classify_street_type(
                street_name, city, district, street_types, task_id
            )
        except Exception as exc:  # noqa: BLE001 - 匹配失败交给用户手动选
            logger.warning('街区类型匹配失败，由用户手动选择')
            logger.debug(
                '街区类型匹配异常：%s: %s',
                type(exc).__name__, exc,
                exc_info=True,
            )
        top = max(candidates, key=lambda c: c["match_score"], default=None)
        logger.debug(
            '类型匹配完成：最高=%s(%s)',
            top and top["code"], top and top["match_score"],
        )

        check_cancel(task_id)
        with connection_scope() as conn:
            repo.update_ai_result_type_candidates(conn, task_id, candidates)
        progress.update_progress(
            task_id,
            progress.STAGE_AWAIT_TYPE[1],
            progress.STAGE_AWAIT_TYPE[0],
            progress.STAGE_AWAIT_TYPE[2],
        )
        # 条件更新：取消可能落在最后一次 check_cancel 之后，不把 cancelled 复活
        with connection_scope() as conn:
            moved = repo.set_task_awaiting(conn, task_id, "awaiting_type")
        if not moved:
            logger.debug('在置待选类型前已终止，不再进入选择态')
            return
        logger.info('等待用户选择街区类型')
    except _TaskCancelled:
        logger.info('已取消，类型匹配阶段提前结束')
        with connection_scope() as conn:
            repo.update_ai_task(
                conn, task_id, status="cancelled",
                current_stage="cancelled", stage_message="分析已取消",
            )
    except Exception as exc:  # noqa: BLE001 - 后台任务统一兜底
        logger.error('类型匹配阶段失败，任务已终止')
        logger.debug(
            '类型匹配阶段异常：%s: %s', type(exc).__name__, exc,
            exc_info=True,
        )
        with connection_scope() as conn:
            repo.update_ai_task(
                conn, task_id, status="failed",
                stage_message="类型匹配失败", error_message=str(exc)[:500],
            )
    finally:
        # 本段是一次独立的后台执行，结束即清；确认类型后若要再取消会重新置标志
        _clear_cancel_flag(task_id)


def _parse_type_candidates(raw: Any) -> list[dict[str, Any]]:
    """type_candidates 可能是 list（驱动已解码）或 str，统一成 list。"""
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    return [c for c in raw if isinstance(c, dict)] if isinstance(raw, list) else []


def get_type_info(task_id: int) -> dict[str, Any] | None:
    """取待选类型详情：地点 + 全部类型（按匹配度降序，附权重）+ 推荐项。

    :return: 任务不存在返回 None
    :raises ValueError: 任务不处于 awaiting_type
    """
    with connection_scope() as conn:
        task = repo.get_ai_task(conn, task_id)
        if task is None:
            return None
        if task["status"] != "awaiting_type":
            raise ValueError(f"任务当前状态为 {task['status']}，不处于待选类型状态")
        result = repo.get_ai_result_by_task(conn, task_id) or {}
        street_types = repo.list_street_types(conn)
        dimensions = repo.list_active_dimensions(conn)
        # 各类型启用模板的一级权重，选择卡上展示「选这个类型会怎么算分」
        group_weights = repo.fetch_active_dimension_weights(conn)

    recog = _parse_raw_response(result.get("raw_response"))
    by_code = {
        c.get("code"): c for c in _parse_type_candidates(result.get("type_candidates"))
    }
    has_candidates = bool(by_code)
    types = []
    for t in street_types:
        c = by_code.get(t["code"])
        types.append({
            "id": t["id"],
            "code": t["code"],
            "name": t["name"],
            "description": t.get("description"),
            "weights": group_weights.get(t["id"], {}),
            "match_score": float(c["match_score"]) if c else None,
            "reason": (c.get("reason") or None) if c else None,
        })
    # 稳定排序：匹配度相同（或都没有）时保持 sort_no 顺序
    types.sort(key=lambda x: -(x["match_score"] or 0.0))
    recommended = types[0]["id"] if has_candidates and types else None
    return {
        "task_id": task_id,
        "image_url": task.get("image_url"),
        "street": result.get("recognized_street") or recog.get("street_name"),
        "city": result.get("recognized_city") or recog.get("city"),
        "district": recog.get("district"),
        "has_candidates": has_candidates,
        "recommended_type_id": recommended,
        "dimensions": [{"code": d["code"], "name": d["name"]} for d in dimensions],
        "types": types,
    }


@task_logging
def confirm_type(task_id: int, street_type_id: int) -> dict[str, Any]:
    """用户选定街区类型，继续评分。立即返回，评分在后台跑。

    原子状态转移：awaiting_type → analyzing 用一条条件 UPDATE 完成，只有拿到
    affected=1 的那一次请求才提交评分。重复点击、多标签页同时提交、与取消并发时
    都不会评两次，也不会把 cancelled 改回 analyzing。

    :raises StreetTypeNotFound: street_type_id 不存在（不碰任务状态）
    :raises TaskStateConflict: 任务不处于 awaiting_type
    :raises ValueError: 任务不存在 / 缺少地点
    """
    with connection_scope() as conn:
        street_type = repo.get_street_type(conn, street_type_id)
        if street_type is None:
            raise StreetTypeNotFound("街区类型不存在")
        if not repo.transition_task_status(conn, task_id, "awaiting_type", "analyzing"):
            _raise_transition_lost(conn, task_id, "待选类型")
        result = repo.get_ai_result_by_task(conn, task_id) or {}
        recog = _parse_raw_response(result.get("raw_response"))
        street_name = (
            result.get("recognized_street") or recog.get("street_name") or ""
        ).strip()
        if not street_name:
            # 抛出即回滚上面的状态转移，任务仍停在待选类型
            raise ValueError("未找到待评分的地点，请重新发起点评")
        city = result.get("recognized_city") or recog.get("city")
        district = recog.get("district")
        task = repo.get_ai_task(conn, task_id) or {}
        image_url = task.get("image_url")

    image_path: str | None = None
    if image_url:
        image_path = str(Path(get_settings().upload_dir) / Path(image_url).name)

    progress.update_progress(
        task_id,
        progress.STAGE_AWAIT_TYPE[1],
        progress.STAGE_CLASSIFY[0],
        f"已选定「{street_type['name']}」，继续评分",
    )
    _task_executor.submit(
        _run_scoring_phase, task_id, street_name, city, district, image_path,
        street_type_id=street_type_id,
    )
    logger.info('已选定街区类型：%s', street_type["name"])
    logger.debug(
        '街区类型代码=%s，继续评分', street_type["code"],
    )
    return {
        "task_id": task_id,
        "status": "analyzing",
        "street_type_id": street_type_id,
    }


@task_logging
def _run_scoring_phase(
    task_id: int,
    street_name: str,
    city: str | None,
    district: str | None,
    image_path: str | None = None,
    *,
    confidence: float | None = None,
    t_start: float | None = None,
    street_type_id: int | None = None,
) -> None:
    """地点既定之后的全部阶段：建街巷/评价 → 图片属性 → 画像 → 评分 → 报告。

    三条路径共用：
    - _after_location（类型选择关闭时）识别 / 地点确认后直接调用
    - confirm_type 在用户选定类型后提交为独立后台任务
    - _run_classify_phase 在未配置任何类型时兜底调用

    :param confidence: 识别置信度，仅用于落 ai_analysis_result；该行已存在时
        传 None 表示沿用原值，只回填 matched_street_id。
    :param t_start: 计时起点；确认流程中第二段独立计时。
    :param street_type_id: 用户选定的街区类型，用该类型分组下启用的指标模板评分；
        None 时用通用分组的启用模板。
    """
    evaluation_id: int | None = None
    if t_start is None:
        t_start = time.monotonic()
    try:
        # 建街巷 + 评价表头 + 识别结果（短事务）
        check_cancel(task_id)
        with connection_scope() as conn:
            street_id = repo.get_or_create_street(conn, street_name, city, district)
            # 专家标杆街巷：强制归入其所属类型，后续评分直接采用满分参照
            bm = benchmark_service.match_benchmark(street_name, city, district)
            street_types = repo.list_street_types(conn)
            if bm:
                bm_type = next(
                    (t for t in street_types if t["code"] == bm["type_code"]), None
                )
                if bm_type:
                    street_type_id = bm_type["id"]
            type_code = next(
                (t["code"] for t in street_types if t["id"] == street_type_id), None
            )
            evaluation_id = repo.create_evaluation(
                conn, street_id, task_no=None, source="ai", status="analyzing",
                street_type_id=street_type_id,
            )
            repo.update_ai_task(conn, task_id, evaluation_id=evaluation_id)
            _upsert_recognized_location(
                conn, task_id, street_name, city, district, confidence, street_id
            )
            # 开关关闭时给空事实包：评分各维度走「暂无结构化事实」兜底，只凭公开常识
            use_facts = display_config_service.is_enabled(SCORE_FACTS_BLOCK)
            template_id = repo.get_active_template_id(conn, street_type_id)
            metric_tree = repo.fetch_metric_tree(conn, template_id)
            has_cover = bool(repo.get_street_cover_url(conn, street_id))
        anchors = benchmark_service.load_anchors(type_code)
        if use_facts:
            logger.debug('开始检索画像：%s', street_name)
            logger.debug('画像检索 street_id=%s', street_id)
            profile_facts = retriever.get_retriever().retrieve(
                street_name, city, district,
            )
        else:
            profile_facts = retriever.StreetFacts()
            logger.debug('RAG 跳过：画像开关关闭')
        logger.debug(
            '使用指标模板 %s 评分（街区类型=%s）',
            template_id, street_type_id or "通用",
        )

        # 文字点评没有上传图：用高德 POI 照片作街道封面（事务外请求，失败不影响评分）
        if (
            not image_path and not has_cover
            and display_config_service.is_enabled(TEXT_COVER_BLOCK)
        ):
            cover_url = amap_service.fetch_place_photo(street_name, city)
            if cover_url:
                with connection_scope() as conn:
                    repo.set_street_cover_url(conn, street_id, cover_url)
                logger.info('已获取街道封面：%s', street_name)

        # ①.5 图片属性匹配（仅照片点评；文字点评整段跳过）
        if image_path:
            check_cancel(task_id)
            progress.set_stage(task_id, progress.STAGE_MATCH_IMAGE)
            match_image_attributes(task_id, evaluation_id, image_path, metric_tree)

        # ② 画像事实（名称召回后按原维度裁剪）
        progress.set_stage(task_id, progress.STAGE_PROFILE)
        if profile_facts.has_data:
            prof = profile_facts.profile or {}
            logger.debug(
                '使用画像 POI=%s', prof.get("poi_count"),
            )
            logger.debug(
                '画像来源 street_id=%s', prof.get("street_id"),
            )
        elif not use_facts:
            logger.info('画像参考已关闭，继续点评')
        else:
            logger.info('未命中画像，继续点评')

        # ③ 并发评分（内部逐维度按 dim_code 裁剪 facts + 更新进度）
        # 标杆街巷：实评保留依据 + 满分归一化；同类型普通街巷：锚点软参照 + 数值校准
        check_cancel(task_id)
        if bm:
            k = benchmark_service.load_scale(type_code) or 1.0
            logger.info('命中专家标杆：%s', bm["name"])
            logger.debug(
                '任务 %s 标杆「%s%s」（%s）实评后满分归一化 k=%.2f',
                task_id, bm["city"], bm["name"], bm["type_code"], k,
            )
            scored = _benchmark_normalized_scores(
                street_name, metric_tree, profile_facts, task_id, k
            )
        else:
            scored = score_all_metrics(
                street_name, metric_tree, profile_facts, task_id, type_code=type_code
            )
            if anchors:
                changed = scoring_service.calibrate_scores(scored, metric_tree, anchors)
                if changed:
                    logger.info('标杆锚点校准：%d 项', changed)
                    logger.debug('任务 %s 超锚点分被压缩 %d 项', task_id, changed)
        metric_scores = {mid: v["score"] for mid, v in scored.items()}

        # ④ 聚合（标杆综合分强制满分：专家结论，维度分仍为归一化后的真实聚合）
        aggregated = scoring_service.aggregate(metric_tree, metric_scores)
        if bm:
            aggregated["total_score"] = 5.0

        # ⑤ 报告
        check_cancel(task_id)
        progress.set_stage(task_id, progress.STAGE_REPORT)
        logger.info('开始生成报告')
        summary = generate_report(
            street_name, aggregated["total_score"], aggregated["dimension_scores"], task_id
        )

        # 入库（一个事务：明细 + 维度聚合 + 回写表头）
        check_cancel(task_id)
        with connection_scope() as conn:
            repo.bulk_insert_metric_scores(
                conn,
                evaluation_id,
                [
                    {
                        "metric_id": mid,
                        "score": v["score"],
                        "score_reason": v["reason"],
                        "source_type": "EXPERT" if bm else "LLM",
                    }
                    for mid, v in scored.items()
                ],
            )
            repo.bulk_insert_dimension_scores(
                conn, evaluation_id, scoring_service.build_dimension_rows(aggregated)
            )
            repo.finalize_evaluation(
                conn, evaluation_id, aggregated["total_score"], summary, status="completed"
            )
            repo.update_ai_task(
                conn, task_id, status="completed",
                progress=100, current_stage="done", stage_message="分析完成",
            )
        logger.info(
            '点评完成：%s，综合分 %s',
            street_name, aggregated["total_score"],
        )
        logger.debug(
            '完成详情：总耗时 %.1fs',
            time.monotonic() - t_start,
        )
    except _TaskCancelled:
        # 协作式取消：DB 状态已由 request_cancel 置为 cancelled，这里只收尾。
        logger.info('已取消点评')
        logger.debug(
            '已取消，提前结束（总耗时 %.1fs）',
            time.monotonic() - t_start,
        )
        with connection_scope() as conn:
            if evaluation_id is not None:
                repo.mark_evaluation_failed(conn, evaluation_id)
            # 兜底确保终态（request_cancel 已写过，这里幂等覆盖文案）
            repo.update_ai_task(
                conn, task_id, status="cancelled",
                current_stage="cancelled", stage_message="分析已取消",
            )
    except Exception as exc:  # noqa: BLE001 - 后台任务统一兜底，写明失败原因
        # 此处不再捕 StreetNotRecognized：识别发生在本函数之前（_run_pipeline 或
        # _run_recognize_phase），进到这里时地点已经定了，该异常不可能出现。
        logger.error('点评失败，任务已终止')
        logger.debug(
            '点评异常：%s: %s（耗时 %.1fs）',
            type(exc).__name__, exc, time.monotonic() - t_start,
            exc_info=True,
        )
        with connection_scope() as conn:
            if evaluation_id is not None:
                repo.mark_evaluation_failed(conn, evaluation_id)
            repo.update_ai_task(
                conn, task_id, status="failed",
                stage_message="分析失败", error_message=str(exc)[:500],
            )
    finally:
        _clear_cancel_flag(task_id)


def list_history(limit: int = 50) -> list[dict[str, Any]]:
    """历史记录列表：返回已完成评价的概要，按时间倒序。

    summary 截断为短摘要供卡片展示；完整内容在结果页按 eid 查询。
    """
    with connection_scope() as conn:
        with_cover = TEXT_COVER_BLOCK in display_config_service.enabled_blocks(conn)
        rows = repo.list_evaluations(
            conn, limit=limit, status="completed", with_cover=with_cover
        )

    return _history_items(rows)


def page_history(**options: Any) -> dict[str, Any]:
    """保留旧列表接口供首页使用；历史页使用完整范围的分页查询。"""
    with connection_scope() as conn:
        with_cover = TEXT_COVER_BLOCK in display_config_service.enabled_blocks(conn)
        page = repo.page_evaluations(conn, with_cover=with_cover, **options)
    return {**page, "items": _history_items(page["items"])}


def _history_items(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for r in rows:
        summary = r.get("ai_summary") or ""
        short = summary.strip().replace("\n", " ")
        if len(short) > 120:
            short = short[:120].rstrip() + "…"
        created = r.get("create_time")
        items.append(
            {
                "evaluation_id": r["evaluation_id"],
                "street": r.get("street_name") or "",
                "city": r.get("city"),
                "district": r.get("district"),
                "total_score": (
                    float(r["total_score"]) if r.get("total_score") is not None else None
                ),
                "status": r.get("status") or "completed",
                "summary": short or None,
                "image_url": r.get("image_url"),
                "input_type": r.get("input_type"),
                "created_at": created.isoformat() if created is not None else None,
            }
        )
    return items


def delete_evaluation(evaluation_id: int) -> bool:
    """物理删除一条评价及其全部关联数据。返回是否删除成功(False=不存在)。"""
    with connection_scope() as conn:
        affected = repo.delete_evaluation(conn, evaluation_id)
    return affected > 0


def delete_evaluations(evaluation_ids: list[int]) -> int:
    """批量物理删除评价，返回成功删除的条数（同一事务）。"""
    ids = [int(i) for i in evaluation_ids]
    if not ids:
        return 0
    with connection_scope() as conn:
        return repo.delete_evaluations(conn, ids)


def _stored_weight(row: dict[str, Any], fallback: dict[int, Any]) -> float | None:
    """维度分行记下的实际权重优先；历史数据（NULL）回退模板当前权重。"""
    if row.get("weight") is not None:
        return float(row["weight"])
    return fallback.get(row["ref_id"])


def get_result(evaluation_id: int) -> dict[str, Any] | None:
    """查询评价结果，组装为响应字典。

    按「展示与流程配置」显示配置（analytics_display_config）做服务端过滤：
    关闭的区块对应字段直接清空/不下发，并在 enabled_blocks 里告知前端哪些区块可渲染。
    维度聚合分（dimension_scores / sub_dimension_scores）是明细分组的结构依赖，
    只要相关区块任一开启就保留；纯展示性区块（雷达图/拆解）由前端按 enabled_blocks 决定渲染。
    image_attributes（图片属性标签）挂在三级指标行上，故额外依赖 metric_score 区块。
    """
    with connection_scope() as conn:
        evaluation = repo.get_evaluation(conn, evaluation_id)
        if not evaluation:
            return None
        # 取 street 名
        with conn.cursor() as cur:
            cur.execute(
                "SELECT street_name FROM street WHERE id = %s",
                (evaluation["street_id"],),
            )
            row = cur.fetchone()
            street_name = row[0] if row else ""

        dim_rows = repo.fetch_dimension_scores(conn, evaluation_id, dim_level=1)
        sub_rows = repo.fetch_dimension_scores(conn, evaluation_id, dim_level=2)
        metric_rows = repo.fetch_metric_scores(conn, evaluation_id)
        blocks = display_config_service.enabled_blocks(conn)
        with_cover = TEXT_COVER_BLOCK in blocks
        image_url = repo.get_task_image_url(conn, evaluation_id) or (
            repo.get_street_cover_url(conn, evaluation["street_id"])
            if with_cover else None
        )
        image_attr_rows = repo.fetch_evaluation_image_attributes(conn, evaluation_id)
        street_type = repo.get_evaluation_street_type(conn, evaluation_id)
        template = repo.get_evaluation_template(conn, evaluation_id)
        settings = get_settings()
        similar_rows = (
            similar_street_service.find_similar_streets(
                conn,
                evaluation_id,
                top_n=settings.similar_street_top_n,
                min_score=settings.similar_street_min_score,
                with_cover=with_cover,
            )
            if "similar_streets" in blocks
            else []
        )

    # 维度名映射：跨所有模板的全量 id→名称（历史评价按当时模板的维度名还原，
    # 不受当前启用模板影响）
    with connection_scope() as conn:
        name_map = repo.fetch_dimension_name_map(conn)
    dim_name = name_map["dim"]
    sub_name = name_map["sub"]
    sub_dim = name_map["sub_parent"]
    dim_weight = name_map["dim_weight"]
    sub_weight = name_map["sub_weight"]

    # ── 按显示配置过滤字段 ──
    # 一级维度分被雷达图 / 一级拆解 / 二三级明细共同依赖（分组与标签），任一开启即保留
    need_dimensions = bool(
        blocks & {"radar_chart", "dimension_break", "sub_dimension", "metric_score"}
    )
    dimension_scores = (
        [
            {
                "dim_id": r["ref_id"],
                "dim_name": dim_name.get(r["ref_id"], ""),
                "score": float(r["score"]),
                "weight": _stored_weight(r, dim_weight),
            }
            for r in dim_rows
        ]
        if need_dimensions
        else []
    )
    # 二级明细：仅在二级或三级区块开启时下发（三级需二级做分组）
    sub_dimension_scores = (
        [
            {
                "sub_id": r["ref_id"],
                "sub_name": sub_name.get(r["ref_id"], ""),
                "dim_id": sub_dim.get(r["ref_id"], 0),
                "score": float(r["score"]),
                "weight": _stored_weight(r, sub_weight),
            }
            for r in sub_rows
        ]
        if blocks & {"sub_dimension", "metric_score"}
        else []
    )
    # 三级得分：仅在三级区块开启时下发；得分依据 reason 再受 metric_reason 控制
    show_reason = "metric_reason" in blocks
    metric_scores = (
        [
            {
                "metric_id": r["metric_id"],
                "metric_code": r["metric_code"],
                "metric_name": r["metric_name"],
                "sub_id": r["sub_id"],
                "dim_id": r["dim_id"],
                "score": int(r["score"]),
                "reason": (r["score_reason"] if show_reason else None),
                "weight": (
                    float(r["metric_weight"]) if r["metric_weight"] is not None else None
                ),
            }
            for r in metric_rows
        ]
        if "metric_score" in blocks
        else []
    )
    # 图片属性：照片点评才有；依赖三级指标区块（属性标签挂在指标行上，
    # 指标行不渲染时属性无处可挂）
    image_attributes = (
        [
            {
                "metric_id": r["metric_id"],
                "metric_name": r["metric_name"],
                "grade_word": r["grade_word"],
            }
            for r in image_attr_rows
            if r.get("metric_id") is not None and r.get("grade_word")
        ]
        if blocks & {"image_attribute"} and "metric_score" in blocks
        else []
    )

    return {
        "evaluation_id": evaluation_id,
        "street": street_name,
        "status": evaluation["status"],
        "total_score": (
            float(evaluation["total_score"])
            if evaluation["total_score"] is not None and "total_score" in blocks
            else None
        ),
        "summary": (evaluation["ai_summary"] if "ai_summary" in blocks else None),
        "image_url": (image_url if "header_image" in blocks else None),
        "enabled_blocks": sorted(blocks),
        "street_type": (
            {"code": street_type["code"], "name": street_type["name"]}
            if street_type else None
        ),
        # 评测所用模板：分组名（通用 / 类型名）+ 模板名；模板软删除后只标记 deleted
        "template_source": (
            {
                "group": template["group_name"] or "通用",
                "name": template["name"],
                "deleted": bool(template["is_deleted"]),
            }
            if template else None
        ),
        "dimension_scores": dimension_scores,
        "sub_dimension_scores": sub_dimension_scores,
        "metric_scores": metric_scores,
        "image_attributes": image_attributes,
        "similar_streets": similar_rows,
    }
