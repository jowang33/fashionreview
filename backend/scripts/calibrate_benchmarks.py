"""专家标杆街巷离线校准（维护脚本，可重复执行）。

流程：
1. 从 benchmark_street 表读标杆名单，逐条走现有评分链路（画像 facts + 5 维度并发 LLM 打分），得 75 项整数分；
2. 每类型锚点分 = 两条标杆逐指标均值（一位小数）；
3. benchmark_service.derive_weights 推导三级全部层级权重（强度平方加权）；
4. 满分归一化：k = 4/(S_b-1)，S_b 为原始锚点在新权重下的加权综合分，
   锚点拉伸到「标杆水平=5」参照系（弱项同步上移，避免压分）；
5. 每个类型分组克隆当前启用模板 → 写入推导权重 → 启用（历史评价按 metric_id 隔离不受影响）；
6. 锚点分与校准参数 upsert 写入 benchmark_anchor / benchmark_calibration 两表，
   供运行时软参照、数值校准与标杆实评归一化。

运行：cd backend && python scripts/calibrate_benchmarks.py
依赖 backend/.env 的 LLM 密钥与数据库配置；约 70 次 LLM 调用。
换标杆或调锚点：改 benchmark_street / benchmark_anchor 表后重跑本脚本。
"""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

# 脚本独立运行：把 backend 根目录加入 sys.path（config 的 .env 按 cwd=backend 读取）
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import repository as repo  # noqa: E402
from app.db.session import connection_scope  # noqa: E402
from app.services import benchmark_service as bm  # noqa: E402
from app.services import prompt_builder as pb  # noqa: E402
from app.services import retriever  # noqa: E402
from app.services import scoring_service  # noqa: E402
from app.services.llm_client import chat  # noqa: E402

FALLBACK = "（暂无结构化事实数据，请基于该街区的公开常识进行合理评估。）"


def _clamp(value: Any) -> int:
    try:
        s = int(round(float(value)))
    except (TypeError, ValueError):
        return 3
    return max(1, min(5, s))


def score_benchmark(
    name: str, city: str | None, district: str | None,
    metric_tree: list[dict[str, Any]],
) -> dict[str, int]:
    """对单条标杆按通用模板逐指标打分，返回 {metric_code: 1~5}（缺失补 3）。"""
    facts = retriever.get_retriever().retrieve(name, city, district)
    batches = pb.group_metrics_by_dimension(metric_tree)

    def _one_dim(batch: dict[str, Any]) -> list[dict[str, Any]]:
        variables = {
            "street_name": name,
            "dim_name": batch["dim_name"],
            "facts": facts.to_prompt_facts_for(batch.get("dim_code")).strip() or FALLBACK,
            "metric_count": len(batch["metrics"]),
            "metrics_block": pb.build_metrics_block(batch["metrics"]),
            "benchmark_block": "",
        }
        with connection_scope() as conn:
            rp = pb.render_template(
                conn, "score", dim_code=batch.get("dim_code"), variables=variables
            )
        resp = chat(
            rp.system, rp.user, model=rp.model,
            temperature=rp.temperature if rp.temperature is not None else 0.3,
        )
        return resp.parse_json().get("scores", [])

    scores: dict[str, int] = {}
    with ThreadPoolExecutor(max_workers=len(batches), thread_name_prefix="calib") as pool:
        future_to_dim = {pool.submit(_one_dim, b): b["dim_name"] for b in batches}
        for future in as_completed(future_to_dim):
            dim_name = future_to_dim[future]
            try:
                items = future.result()
            except Exception as exc:  # noqa: BLE001 - 单维度失败兜底补 3，不拖垮校准
                print(f"  [警告] {name} 维度「{dim_name}」打分失败（{exc}），兜底补 3")
                items = []
            for item in items:
                code = item.get("code")
                if code:
                    scores[code] = _clamp(item.get("score"))
    for m in metric_tree:
        scores.setdefault(m["metric_code"], 3)
    return scores


def install_calibrated_template(
    type_id: int, type_code: str, derived: list[dict[str, Any]]
) -> int:
    """克隆该类型当前启用模板 → 按 code 写入推导权重 → 启用。返回新模板 id。"""
    by_code = {r["metric_code"]: r for r in derived}
    with connection_scope() as conn:
        src = repo.get_active_template_id(conn, type_id)
        new_no = repo.count_templates_in_group(conn, type_id) + 1
        new_id = repo.create_template(
            conn, f"标杆校准模板{new_no}",
            f"由专家标杆锚点分推导权重（{type_code}）",
            sort_no=new_no, street_type_id=type_id,
        )
        repo.clone_template_tree(conn, src, new_id)
        seen_dim: set[int] = set()
        seen_sub: set[int] = set()
        for r in repo.fetch_metric_tree(conn, new_id):
            d = by_code.get(r["metric_code"])
            if d is None:
                continue  # 类型模板独有的 code 无锚点，保留克隆权重
            if r["dim_id"] not in seen_dim:
                repo.update_dimension(conn, r["dim_id"], new_id, r["dim_name"], d["dim_weight"])
                seen_dim.add(r["dim_id"])
            if r["sub_id"] not in seen_sub:
                repo.update_sub_dimension(conn, r["sub_id"], new_id, r["sub_name"], d["sub_weight"])
                seen_sub.add(r["sub_id"])
            repo.update_metric(
                conn, r["metric_id"], new_id,
                r["metric_name"], r["metric_desc"], d["metric_weight"],
            )
        repo.activate_template(conn, new_id)
    return new_id


def main() -> None:
    with connection_scope() as conn:
        # 通用模板的 code 体系即标准 5/25/75，各类型模板与之对齐
        template_id = repo.get_active_template_id(conn, None)
        metric_tree = repo.fetch_metric_tree(conn, template_id)
        type_ids = {t["code"]: t["id"] for t in repo.list_street_types(conn)}
        benchmarks = repo.list_benchmark_streets(conn)
    codes = [r["metric_code"] for r in metric_tree]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for b in benchmarks:
        grouped.setdefault(b["type_code"], []).append(b)
    if not grouped:
        print("benchmark_street 表无标杆名单，请先灌入种子或手动维护名单")
        return

    for type_code, entries in grouped.items():
        print(f"== {type_code} ==")
        per_benchmark: list[dict[str, int]] = []
        for b in entries:
            print(f"  校准标杆：{b['city']}{b['name']}")
            per_benchmark.append(
                score_benchmark(b["name"], b["city"], b["district"], metric_tree)
            )
        anchors = {
            code: round(sum(s.get(code, 3) for s in per_benchmark) / len(per_benchmark), 1)
            for code in codes
        }

        type_id = type_ids.get(type_code)
        if type_id is None:
            print(f"  [警告] 库中无类型 {type_code}，跳过权重落库")
            continue
        derived = bm.derive_weights(metric_tree, anchors)
        # 满分归一化：S_b 用推导后的新权重算，与运行时聚合口径一致
        raw_total = scoring_service.aggregate(
            derived, {r["metric_id"]: anchors[r["metric_code"]] for r in derived}
        )["total_score"]
        k = bm.normalization_factor(raw_total)
        normalized = bm.normalize_anchors(anchors, k)
        with connection_scope() as conn:
            repo.upsert_benchmark_calibration(conn, type_id, raw_total, round(k, 4))
            repo.upsert_benchmark_anchors(
                conn, type_id,
                [(code, anchors[code], normalized[code]) for code in codes],
            )
        new_id = install_calibrated_template(type_id, type_code, derived)
        dim_w = {r["dim_code"]: r["dim_weight"] for r in derived}
        print(f"  原始综合分 S_b={raw_total}，k={k:.2f}，"
              f"归一化锚点均值 {sum(normalized.values()) / len(normalized):.2f}，"
              f"新模板 #{new_id} 已启用，一级权重 {dim_w}")

    print("锚点分与校准参数已写入 benchmark_anchor / benchmark_calibration")


if __name__ == "__main__":
    main()