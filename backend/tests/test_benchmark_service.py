"""标杆街巷：匹配、锚点读取、参照文案与权重推导（数据读库，mock repository）。"""

import unittest
from contextlib import ExitStack, contextmanager, nullcontext
from unittest import mock

import pymysql

from app.services import benchmark_service as bm

# 测试夹具：与 seed.sql 的 benchmark_street 种子一致（14 条）
BENCHMARKS = {
    "WATER_TOWN": [
        {"name": "山塘街", "city": "苏州", "district": None},
        {"name": "南长街", "city": "无锡", "district": None},
    ],
    "REPUBLICAN": [
        {"name": "张园", "city": "上海", "district": "静安"},
        {"name": "五马街", "city": "温州", "district": None},
    ],
    "COMMERCIAL_WALK": [
        {"name": "南京路步行街", "city": "上海", "district": "黄浦"},
        {"name": "淮河路步行街", "city": "合肥", "district": None},
    ],
    "CREATIVE_ART": [
        {"name": "上生·新所", "city": "上海", "district": "长宁"},
        {"name": "合柴1972", "city": "合肥", "district": None},
    ],
    "MARKET_LIFE": [
        {"name": "双塔市集", "city": "苏州", "district": None},
        {"name": "荷兰街", "city": "南通", "district": None},
    ],
    "HERITAGE_TOURISM": [
        {"name": "鲁迅故里", "city": "绍兴", "district": None},
        {"name": "倒扒狮街", "city": "安庆", "district": None},
    ],
    "SPECIALTY": [
        {"name": "欧风花街", "city": "盐城", "district": None},
        {"name": "中国丝绸城", "city": "杭州", "district": None},
    ],
}
STREET_ROWS = [
    {"type_code": tc, **b} for tc, entries in BENCHMARKS.items() for b in entries
]


@contextmanager
def fake_db(streets=STREET_ROWS, anchors=(), calibration=None):
    """mock 连接与 repository 读函数，返回预设的表数据。"""
    with mock.patch.object(bm, "connection_scope", return_value=nullcontext(None)), \
            mock.patch.object(bm.repo, "list_benchmark_streets", return_value=list(streets)), \
            mock.patch.object(bm.repo, "fetch_benchmark_anchors", return_value=list(anchors)), \
            mock.patch.object(bm.repo, "fetch_benchmark_calibration", return_value=calibration):
        yield


def _anchor_rows(pairs):
    """{code: (raw, normalized)} → fetch_benchmark_anchors 行格式。"""
    return [
        {"metric_code": code, "raw_score": raw, "anchor_score": norm}
        for code, (raw, norm) in pairs.items()
    ]


class MatchBenchmarkTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        stack.enter_context(fake_db())
        self.addCleanup(stack.close)

    def test_exact_match(self):
        hit = bm.match_benchmark("山塘街", "苏州")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["type_code"], "WATER_TOWN")

    def test_city_suffix_and_embedded_name(self):
        # 「苏州市」↔「苏州」视为匹配；名称嵌在更长输入里也能命中
        self.assertIsNotNone(bm.match_benchmark("苏州市山塘街", "苏州市"))

    def test_dot_alias(self):
        # 「上生·新所」归一化后与「上生新所」互认
        hit = bm.match_benchmark("上生新所", "上海")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["type_code"], "CREATIVE_ART")

    def test_district_disambiguation(self):
        self.assertIsNotNone(bm.match_benchmark("张园", "上海", "静安区"))
        self.assertIsNone(bm.match_benchmark("张园", "上海", "黄浦区"))
        # district 未知时不排除
        self.assertIsNotNone(bm.match_benchmark("张园", "上海"))

    def test_city_mismatch_rejected(self):
        self.assertIsNone(bm.match_benchmark("山塘街", "无锡"))

    def test_city_unknown_allows_name_only(self):
        self.assertIsNotNone(bm.match_benchmark("山塘街", None))

    def test_unrelated_and_too_short(self):
        self.assertIsNone(bm.match_benchmark("某条普通街道", "北京"))
        self.assertIsNone(bm.match_benchmark("街", "苏州"))
        self.assertIsNone(bm.match_benchmark(None, "苏州"))

    def test_all_14_benchmarks_self_match(self):
        for type_code, entries in BENCHMARKS.items():
            for b in entries:
                hit = bm.match_benchmark(b["name"], b["city"], b["district"])
                self.assertIsNotNone(hit, f"{b['name']} 应命中自身")
                self.assertEqual(hit["type_code"], type_code)

    def test_empty_table_degrades(self):
        with fake_db(streets=[]):
            self.assertIsNone(bm.match_benchmark("山塘街", "苏州"))


class LoadAnchorsTests(unittest.TestCase):
    def test_no_rows_degrades(self):
        with fake_db(anchors=[]):
            self.assertIsNone(bm.load_anchors("WATER_TOWN"))
            self.assertIsNone(bm.load_anchors(None))
            self.assertEqual(bm.load_raw_anchors("WATER_TOWN"), {})

    def test_reads_type_rows(self):
        rows = _anchor_rows({"SPACE_S1_M1": (3.0, 4.5)})
        with fake_db(anchors=rows):
            self.assertEqual(bm.load_anchors("WATER_TOWN"), {"SPACE_S1_M1": 4.5})
            self.assertEqual(bm.load_raw_anchors("WATER_TOWN"), {"SPACE_S1_M1": 3.0})

    def test_db_error_degrades(self):
        with mock.patch.object(bm, "connection_scope", return_value=nullcontext(None)), \
                mock.patch.object(
                    bm.repo, "fetch_benchmark_anchors",
                    side_effect=pymysql.err.ProgrammingError(1146, "table missing"),
                ):
            self.assertIsNone(bm.load_anchors("WATER_TOWN"))
            self.assertEqual(bm.load_raw_anchors("WATER_TOWN"), {})


class BenchmarkBlockTests(unittest.TestCase):
    METRICS = [
        {"metric_code": "SPACE_S1_M1", "metric_name": "天际线"},
        {"metric_code": "SPACE_S1_M2", "metric_name": "街廓形态"},
    ]

    def test_empty_without_anchors(self):
        with fake_db(anchors=[]):
            self.assertEqual(bm.build_benchmark_block("WATER_TOWN", self.METRICS), "")
        self.assertEqual(bm.build_benchmark_block(None, self.METRICS), "")

    def test_block_lists_benchmarks_and_anchors(self):
        rows = _anchor_rows({"SPACE_S1_M1": (3.0, 4.5)})
        with fake_db(anchors=rows):
            block = bm.build_benchmark_block("WATER_TOWN", self.METRICS)
        self.assertIn("山塘街", block)
        self.assertIn("南长街", block)
        self.assertIn("SPACE_S1_M1", block)
        self.assertIn("4.5", block)
        # 无锚点的指标不列出
        self.assertNotIn("SPACE_S1_M2", block)
        self.assertTrue(block.endswith("\n\n"))

    def test_weakness_annotation_and_rules(self):
        rows = _anchor_rows({"SPACE_S1_M1": (3.0, 5.0), "SPACE_S1_M2": (2.0, 3.0)})
        with fake_db(anchors=rows):
            block = bm.build_benchmark_block("WATER_TOWN", self.METRICS)
        # 原始≤2.5 的指标标注标杆弱项；强项不标注
        self.assertIn("标杆自身此项较弱，原始评价仅 2 分", block)
        self.assertNotIn("原始评价仅 3 分", block)
        # 同档即给锚点分的新规则
        self.assertIn("应直接给到锚点分", block)
        self.assertIn("包含对弱项的容忍", block)

    def test_empty_when_no_metric_has_anchor(self):
        rows = _anchor_rows({"OTHER": (3.0, 4.0)})
        with fake_db(anchors=rows):
            self.assertEqual(bm.build_benchmark_block("WATER_TOWN", self.METRICS), "")


class NormalizationTests(unittest.TestCase):
    def test_factor(self):
        self.assertEqual(bm.normalization_factor(3.0), 2.0)
        self.assertEqual(bm.normalization_factor(5.0), 1.0)
        self.assertEqual(bm.normalization_factor(1.0), 1.0)  # 无拉伸空间
        self.assertEqual(bm.normalization_factor(0.5), 1.0)

    def test_normalize_anchors_maps_benchmark_level_to_five(self):
        raw = {"A": 3.0, "B": 2.0, "C": 1.0, "D": 4.0}
        norm = bm.normalize_anchors(raw, 2.0)
        self.assertEqual(norm["A"], 5.0)  # 标杆水平 → 满分
        self.assertEqual(norm["B"], 3.0)  # 弱项同步上移
        self.assertEqual(norm["C"], 1.0)  # 1→1 不动
        self.assertEqual(norm["D"], 5.0)  # 超 5 截断

    def test_normalize_keeps_order(self):
        raw = {"A": 1.5, "B": 2.5, "C": 3.5}
        norm = bm.normalize_anchors(raw, 1.67)
        self.assertLess(norm["A"], norm["B"])
        self.assertLess(norm["B"], norm["C"])
        self.assertTrue(all(1.0 <= v <= 5.0 for v in norm.values()))

    def test_load_scale(self):
        with fake_db(calibration={"raw_total": 3.0, "scale_k": 1.67}):
            self.assertEqual(bm.load_scale("WATER_TOWN"), 1.67)
            self.assertIsNone(bm.load_scale(None))
        with fake_db(calibration=None):
            self.assertIsNone(bm.load_scale("WATER_TOWN"))


def _tree():
    """两个一级维度，各一个二级、两个三级（code 互不相同）。"""
    rows = []
    for dim_id, code in ((1, "SPACE"), (2, "BUSINESS")):
        for i in (1, 2):
            rows.append({
                "metric_id": dim_id * 10 + i,
                "metric_code": f"{code}_S1_M{i}",
                "metric_weight": 0.5,
                "sub_id": dim_id * 10, "sub_weight": 1.0,
                "dim_id": dim_id, "dim_code": code, "dim_weight": 0.5,
            })
    return rows


class DeriveWeightsTests(unittest.TestCase):
    def test_strength_squared_within_sub(self):
        anchors = {"SPACE_S1_M1": 5.0, "SPACE_S1_M2": 1.0,
                   "BUSINESS_S1_M1": 3.0, "BUSINESS_S1_M2": 3.0}
        rows = bm.derive_weights(_tree(), anchors)
        w = {r["metric_code"]: r["metric_weight"] for r in rows}
        # 5²:1² = 25:1
        self.assertAlmostEqual(w["SPACE_S1_M1"], 25 / 26, places=4)
        self.assertAlmostEqual(w["SPACE_S1_M2"], 1 / 26, places=4)
        self.assertEqual(w["BUSINESS_S1_M1"], 0.5)

    def test_all_levels_sum_to_one(self):
        anchors = {"SPACE_S1_M1": 5.0, "SPACE_S1_M2": 4.0,
                   "BUSINESS_S1_M1": 2.0, "BUSINESS_S1_M2": 3.0}
        rows = bm.derive_weights(_tree(), anchors)
        self.assertAlmostEqual(sum({r["dim_id"]: r["dim_weight"] for r in rows}.values()), 1.0)
        # 二级权重在各一级内部归一（每个一级下和为 1）
        for dim_id in {r["dim_id"] for r in rows}:
            ws = {r["sub_id"]: r["sub_weight"] for r in rows if r["dim_id"] == dim_id}
            self.assertAlmostEqual(sum(ws.values()), 1.0)
        for sub_id in {r["sub_id"] for r in rows}:
            ws = [r["metric_weight"] for r in rows if r["sub_id"] == sub_id]
            self.assertAlmostEqual(sum(ws), 1.0)

    def test_strong_dim_gets_higher_weight(self):
        anchors = {"SPACE_S1_M1": 5.0, "SPACE_S1_M2": 5.0,
                   "BUSINESS_S1_M1": 2.0, "BUSINESS_S1_M2": 2.0}
        rows = bm.derive_weights(_tree(), anchors)
        w = {r["dim_code"]: r["dim_weight"] for r in rows}
        self.assertGreater(w["SPACE"], w["BUSINESS"])

    def test_missing_anchor_neutral(self):
        # 缺锚点按 3 处理：与显式 3 的结果一致
        partial = bm.derive_weights(_tree(), {"SPACE_S1_M1": 5.0})
        full = bm.derive_weights(
            _tree(),
            {"SPACE_S1_M1": 5.0, "SPACE_S1_M2": 3.0,
             "BUSINESS_S1_M1": 3.0, "BUSINESS_S1_M2": 3.0},
        )
        self.assertEqual(
            [r["metric_weight"] for r in partial],
            [r["metric_weight"] for r in full],
        )

    def test_original_rows_not_mutated(self):
        tree = _tree()
        bm.derive_weights(tree, {"SPACE_S1_M1": 5.0})
        self.assertTrue(all(r["metric_weight"] == 0.5 for r in tree))


if __name__ == "__main__":
    unittest.main()