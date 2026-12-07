"""专家标杆街巷：匹配、锚点读取与权重推导。

7 种街区类型各配 2 条业内专家测评满分（5 分）的标杆街巷，影响两件事：
1. 各类型三级全部层级权重 —— 离线校准脚本用标杆逐指标得分（锚点分）推导，
   标杆强的指标/维度占比更高（强度平方加权），落回该类型的指标模板；
2. 同类型其他街巷的打分 —— 评分 Prompt 注入标杆锚点（软参照），
   超锚点分再做数值压缩校准（见 scoring_service.calibrate_score）。

标杆名单、锚点分与校准参数全部存库（见 schema_benchmark.sql）：
名单在 benchmark_street，锚点由 scripts/calibrate_benchmarks.py 校准写入
benchmark_anchor / benchmark_calibration，换标杆或调锚点改表后重跑脚本即可。
入库前经满分归一化：标杆自身也有弱项，但专家结论仍为满分，故把原始锚点
按 k = 4/(S_b-1) 线性拉伸（1→1 不动，标杆综合水平 S_b→5），弱项同步上移，
与标杆有类似缺点的同类型街巷不再被原始低锚点压分。
类型无锚点或标杆表未建时一律优雅降级为原有评分逻辑。
"""

from __future__ import annotations

import re
from typing import Any

import pymysql

from app.db import repository as repo
from app.db.session import connection_scope

# 锚点缺失的指标按中性值处理（1~5 的中位）
NEUTRAL_ANCHOR = 3.0


def _norm(text: str | None) -> str:
    """归一化：只留中文/字母/数字（去「·」、空格、标点），用于名称与城市匹配。"""
    return re.sub(r"[\W_]+", "", text or "")


def _city_match(a: str | None, b: str | None) -> bool:
    """城市双向包含匹配（「苏州」⊂「苏州市」视为匹配）；任一方未知视为通过。"""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return True
    return na in nb or nb in na


def match_benchmark(
    street_name: str | None,
    city: str | None = None,
    district: str | None = None,
) -> dict[str, str] | None:
    """待评街巷是否为专家标杆。命中返回 {type_code, name, city}，否则 None。

    名称归一化后双向包含（「上生新所」↔「上生·新所」）；city 已知时须匹配；
    district 双方均已知且不一致时排除（辅助消歧，如张园限定上海静安）。
    """
    n = _norm(street_name)
    if len(n) < 2:
        return None
    try:
        with connection_scope() as conn:
            entries = repo.list_benchmark_streets(conn)
    except pymysql.MySQLError:
        return None
    for bm in entries:
        bn = _norm(bm["name"])
        if len(bn) < 2 or not (bn in n or n in bn):
            continue
        if not _city_match(city, bm["city"]):
            continue
        if bm["district"] and district and not _city_match(district, bm["district"]):
            continue
        return {"type_code": bm["type_code"], "name": bm["name"], "city": bm["city"] or ""}
    return None


def load_anchors(type_code: str | None) -> dict[str, float] | None:
    """某类型的逐指标锚点分 {metric_code: 1.0~5.0}（已满分归一化）；无数据返回 None。"""
    if not type_code:
        return None
    try:
        with connection_scope() as conn:
            rows = repo.fetch_benchmark_anchors(conn, type_code)
    except pymysql.MySQLError:
        return None
    return {r["metric_code"]: float(r["anchor_score"]) for r in rows} or None


def load_scale(type_code: str | None) -> float | None:
    """某类型的满分归一化拉伸系数 k；无数据返回 None（退化为不拉伸）。"""
    if not type_code:
        return None
    try:
        with connection_scope() as conn:
            row = repo.fetch_benchmark_calibration(conn, type_code)
    except pymysql.MySQLError:
        return None
    return float(row["scale_k"]) if row and row["scale_k"] else None


def load_raw_anchors(type_code: str | None) -> dict[str, float]:
    """标杆原始锚点分（归一化前）；无数据返回 {}（不做弱项标注）。"""
    if not type_code:
        return {}
    try:
        with connection_scope() as conn:
            rows = repo.fetch_benchmark_anchors(conn, type_code)
    except pymysql.MySQLError:
        return {}
    return {r["metric_code"]: float(r["raw_score"]) for r in rows}


# ──────────────── 满分归一化（纯函数，供校准脚本与单测） ────────────────

def normalization_factor(raw_total: float) -> float:
    """由标杆原始加权综合分 S_b 算拉伸系数 k = 4/(S_b-1)。

    1→1 不动、S_b→5；S_b 不高于 1 时无拉伸空间，退化为 1。
    """
    return 4.0 / (raw_total - 1.0) if raw_total > 1.0 else 1.0


def normalize_anchors(anchors: dict[str, float], k: float) -> dict[str, float]:
    """逐指标归一化：a' = min(5, 1+(a-1)·k)，保留一位小数。"""
    return {
        code: min(5.0, round(1 + (float(a) - 1) * k, 1))
        for code, a in anchors.items()
    }


def build_benchmark_block(type_code: str | None, metrics: list[dict[str, Any]]) -> str:
    """渲染本维度的标杆参照段（注入评分 Prompt）；无锚点返回 ""（prompt 与原先一致）。

    末尾自带两个换行，空串时占位符处不留痕迹。
    """
    if not type_code:
        return ""
    try:
        with connection_scope() as conn:
            rows = repo.fetch_benchmark_anchors(conn, type_code)
            names = [
                b for b in repo.list_benchmark_streets(conn)
                if b["type_code"] == type_code
            ]
    except pymysql.MySQLError:
        return ""
    anchors = {r["metric_code"]: float(r["anchor_score"]) for r in rows}
    raw = {r["metric_code"]: float(r["raw_score"]) for r in rows}
    if not anchors:
        return ""
    lines = []
    for m in metrics:
        code = m["metric_code"]
        if code not in anchors:
            continue
        line = f"- code={code}｜{m['metric_name']}：标杆锚点分 {anchors[code]:g}"
        r = raw.get(code)
        if r is not None and r <= 2.5:
            line += f"（标杆自身此项较弱，原始评价仅 {r:g} 分，类似情况不应重扣）"
        lines.append(line)
    if not lines:
        return ""
    names_text = "、".join(f"{b['city']}{b['name']}" for b in names)
    return (
        "【标杆参照（专家满分标杆）】\n"
        f"本类型标杆街巷：{names_text}（业内专家测评综合满分 5 分）。\n"
        "注意：标杆自身并非处处完美，部分指标原始评价较弱，但专家综合仍评满分；\n"
        "下列锚点分已归一化到「标杆水平=满分」参照系，包含对弱项的容忍。\n"
        "本批各指标的标杆锚点分（1~5）：\n"
        + "\n".join(lines)
        + "\n打分规则：\n"
        "1. 被评街巷与标杆同档（同类型知名代表街区）时，应直接给到锚点分，"
        "不要因细节不如标杆而扣分；\n"
        "2. 被评街巷存在与标杆类似的弱项（见上方标注）时，同样给到锚点分，不应重扣；\n"
        "3. 仅当与标杆存在实质性差距（业态缺失、明显衰败、数据显著落后）时"
        "才低于锚点分扣分，扣减幅度与差距相称；\n"
        "4. 原则上不应超过锚点分。\n\n"
    )


# ──────────────── 权重推导（纯函数，供校准脚本与单测） ────────────────

def _normalized_squares(strengths: list[float]) -> list[float]:
    """强度平方加权归一：w_i = s_i² / Σs²，4 位小数、末项补差使和恰为 1。

    全零强度退化为等权（沿用 _equal_split 的舍入模式）。
    """
    if not strengths:
        return []
    sq = [max(s, 0.0) ** 2 for s in strengths]
    total = sum(sq)
    if total <= 0:
        n = len(strengths)
        base = round(1 / n, 4)
        return [base] * (n - 1) + [round(1 - base * (n - 1), 4)]
    ws = [round(x / total, 4) for x in sq]
    ws[-1] = round(1 - sum(ws[:-1]), 4)
    return ws


def derive_weights(
    metric_tree: list[dict[str, Any]],
    anchors: dict[str, float],
) -> list[dict[str, Any]]:
    """由标杆锚点分推导三级全部层级权重，返回替换权重后的 metric_tree 副本。

    - 三级：同一二级下 w_i = a_i² / Σa²（标杆强的指标占比高）
    - 二级强度 = Σ(w_i·a_i)；二级权重 = 强度² 在同级归一
    - 一级强度 = Σ(w_sub·强度_sub)；一级权重 = 强度² 归一
    锚点缺失的 code 按 NEUTRAL_ANCHOR 处理；各级权重和恰为 1，
    可通过 metric_template_service.validate_tree_weights。
    """
    # 按二级分组（保持行序），先算三级权重与二级强度
    subs: dict[int, dict[str, Any]] = {}
    for row in metric_tree:
        grp = subs.setdefault(row["sub_id"], {"dim_id": row["dim_id"], "rows": []})
        grp["rows"].append(row)

    metric_w: dict[int, float] = {}
    sub_strength: dict[int, float] = {}
    for sub_id, grp in subs.items():
        strengths = [float(anchors.get(r["metric_code"], NEUTRAL_ANCHOR)) for r in grp["rows"]]
        ws = _normalized_squares(strengths)
        for r, w in zip(grp["rows"], ws):
            metric_w[r["metric_id"]] = w
        sub_strength[sub_id] = sum(w * a for w, a in zip(ws, strengths))

    # 按一级分组二级，算二级权重与一级强度
    dims: dict[int, list[int]] = {}
    for sub_id, grp in subs.items():
        dims.setdefault(grp["dim_id"], []).append(sub_id)

    sub_w: dict[int, float] = {}
    dim_strength: dict[int, float] = {}
    for dim_id, sub_ids in dims.items():
        strengths = [sub_strength[s] for s in sub_ids]
        ws = _normalized_squares(strengths)
        for s, w in zip(sub_ids, ws):
            sub_w[s] = w
        dim_strength[dim_id] = sum(w * a for w, a in zip(ws, strengths))

    dim_w = dict(zip(dim_strength.keys(), _normalized_squares(list(dim_strength.values()))))

    return [
        dict(
            r,
            metric_weight=metric_w[r["metric_id"]],
            sub_weight=sub_w[r["sub_id"]],
            dim_weight=dim_w[r["dim_id"]],
        )
        for r in metric_tree
    ]