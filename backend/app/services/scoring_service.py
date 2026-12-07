"""评分聚合逻辑（纯函数，不依赖数据库 / LLM，便于单测）。

分制：三级指标为整数 1~5；二级 / 一级 / 综合分由下层按权重加权平均得出，
值域 1.0~5.0，四舍五入到一位小数。权重在同级兄弟内归一化（和不为 1 时按实际和归一）。
"""

from __future__ import annotations

import math
from typing import Any


def _weighted_average(items: list[tuple[float, float]]) -> float:
    """对 [(value, weight), ...] 做加权平均；权重和为 0 时退化为等权平均。

    返回未四舍五入的原始值，留给上层决定精度。
    """
    if not items:
        return 0.0
    total_w = sum(w for _, w in items)
    if total_w <= 0:
        return sum(v for v, _ in items) / len(items)
    return sum(v * w for v, w in items) / total_w


def _round1(value: float) -> float:
    """四舍五入到一位小数。"""
    return round(value + 1e-9, 1)


# ──────────────── 标杆锚点数值校准 ────────────────

def normalize_score(score: int, k: float) -> int:
    """标杆满分归一化：1→1 不动，其余按 k 线性拉伸，截断在 1~5。

    k 由校准期算得（k = 4/(S_b-1)，S_b 为标杆原始分的加权综合分），
    使标杆水平映射到满分；与标杆类似的弱项不再被原始低分过度惩罚。
    """
    return max(1, min(5, round(1 + (score - 1) * k)))


def calibrate_score(score: int, anchor: float) -> int:
    """单项数值校准：不高于标杆锚点分的不动；超出部分压缩 75%。

    压缩后四舍五入回整数，且不超过 ceil(anchor)（标杆是专家满分参照，
    普通街巷不应轻易超过标杆），截断在 1~5。
    """
    if score <= anchor:
        return score
    v = round(anchor + (score - anchor) * 0.25)
    return max(1, min(v, math.ceil(anchor), 5))


def calibrate_scores(
    scored: dict[int, dict[str, Any]],
    metric_tree: list[dict[str, Any]],
    anchors: dict[str, float],
) -> int:
    """按 metric_code 对评分结果逐项校准（原地修改），返回被改分的项数。

    scored: {metric_id: {"score", "reason"}}；无锚点的指标不动。
    被校准项在 reason 末尾追加说明，兜底补 3 分的缺失项同样参与。
    """
    changed = 0
    for row in metric_tree:
        anchor = anchors.get(row["metric_code"])
        item = scored.get(row["metric_id"])
        if anchor is None or item is None:
            continue
        new = calibrate_score(item["score"], float(anchor))
        if new != item["score"]:
            item["score"] = new
            item["reason"] = (item.get("reason", "") + "（已按标杆锚点校准）")[:500]
            changed += 1
    return changed


def aggregate(
    metric_tree: list[dict[str, Any]],
    metric_scores: dict[int, int],
) -> dict[str, Any]:
    """把 75 个三级整数分逐层聚合。

    :param metric_tree: repository.fetch_metric_tree 的返回（含各级 id/name/weight）
    :param metric_scores: {metric_id: score(1~5)}
    :return: {
        "total_score": float,
        "dimension_scores": [{dim_id, dim_name, score, weight}],          # 一级，雷达图轴
        "sub_dimension_scores": [{sub_id, sub_name, dim_id, score, weight}],
    }
    """
    # 1) 按二级分组收集三级 (score, weight)
    sub_groups: dict[int, dict[str, Any]] = {}
    for row in metric_tree:
        mid = row["metric_id"]
        if mid not in metric_scores:
            continue
        sub_id = row["sub_id"]
        grp = sub_groups.setdefault(
            sub_id,
            {
                "sub_id": sub_id,
                "sub_name": row["sub_name"],
                "sub_weight": float(row["sub_weight"]),
                "dim_id": row["dim_id"],
                "dim_name": row["dim_name"],
                "dim_weight": float(row["dim_weight"]),
                "dim_sort": row["dim_sort"],
                "sub_sort": row["sub_sort"],
                "metrics": [],
            },
        )
        grp["metrics"].append(
            (float(metric_scores[mid]), float(row["metric_weight"]))
        )

    # 2) 二级分 = 其下三级的加权平均
    sub_scores: list[dict[str, Any]] = []
    for grp in sub_groups.values():
        raw = _weighted_average(grp["metrics"])
        sub_scores.append(
            {
                "sub_id": grp["sub_id"],
                "sub_name": grp["sub_name"],
                "sub_weight": grp["sub_weight"],
                "dim_id": grp["dim_id"],
                "dim_name": grp["dim_name"],
                "dim_weight": grp["dim_weight"],
                "dim_sort": grp["dim_sort"],
                "sub_sort": grp["sub_sort"],
                "raw_score": raw,
                "score": _round1(raw),
            }
        )

    # 3) 一级分 = 其下二级的加权平均（用二级原始值，避免二次舍入误差累积）
    dim_groups: dict[int, dict[str, Any]] = {}
    for s in sub_scores:
        d = dim_groups.setdefault(
            s["dim_id"],
            {
                "dim_id": s["dim_id"],
                "dim_name": s["dim_name"],
                "dim_weight": s["dim_weight"],
                "dim_sort": s["dim_sort"],
                "subs": [],
            },
        )
        d["subs"].append((s["raw_score"], s["sub_weight"]))

    dim_scores: list[dict[str, Any]] = []
    for d in dim_groups.values():
        raw = _weighted_average(d["subs"])
        dim_scores.append(
            {
                "dim_id": d["dim_id"],
                "dim_name": d["dim_name"],
                "dim_weight": d["dim_weight"],
                "dim_sort": d["dim_sort"],
                "raw_score": raw,
                "score": _round1(raw),
            }
        )

    # 4) 综合分 = 一级的加权平均
    total_raw = _weighted_average(
        [(d["raw_score"], d["dim_weight"]) for d in dim_scores]
    )
    total_score = _round1(total_raw)

    # 按维度 / 二级排序输出
    dim_scores.sort(key=lambda x: x["dim_sort"])
    sub_scores.sort(key=lambda x: (x["dim_sort"], x["sub_sort"]))

    return {
        "total_score": total_score,
        "dimension_scores": [
            {
                "dim_id": d["dim_id"],
                "dim_name": d["dim_name"],
                "score": d["score"],
                "weight": d["dim_weight"],
            }
            for d in dim_scores
        ],
        "sub_dimension_scores": [
            {
                "sub_id": s["sub_id"],
                "sub_name": s["sub_name"],
                "dim_id": s["dim_id"],
                "score": s["score"],
                "weight": s["sub_weight"],
            }
            for s in sub_scores
        ],
    }


def build_dimension_rows(aggregated: dict[str, Any]) -> list[dict[str, Any]]:
    """把聚合结果转成 street_dimension_score 入库行（dim_level 1=一级 2=二级）。

    weight 记下本次实际生效的权重，之后改类型权重不影响历史结果展示。
    """
    rows: list[dict[str, Any]] = []
    for d in aggregated["dimension_scores"]:
        rows.append({
            "dim_level": 1, "ref_id": d["dim_id"],
            "score": d["score"], "weight": d.get("weight"),
        })
    for s in aggregated["sub_dimension_scores"]:
        rows.append({
            "dim_level": 2, "ref_id": s["sub_id"],
            "score": s["score"], "weight": s.get("weight"),
        })
    return rows
