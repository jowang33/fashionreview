"""画像名称检索、故障降级及图片向量回归。"""

from datetime import datetime
from decimal import Decimal
from contextlib import contextmanager
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

import chromadb
from chromadb.config import Settings

from app.services import evaluation_service, retriever, vector_store
from app.services.annotation.matcher import match_image
from app.services.rag import profiles
from app.services import profile_service
from app.api.v1 import resource_poi


@contextmanager
def fake_scope():
    yield MagicMock()


class FactsTests(unittest.TestCase):
    def test_profile_keeps_original_dimension_facts(self):
        facts = retriever.StreetFacts(
            has_data=True,
            profile={"poi_count": 7},
            poi_summary={"designer_store": 2},
        )
        self.assertIn("7 POIs", facts.to_prompt_facts_for("BUSINESS"))
        self.assertIn("设计师/买手店:2", facts.to_prompt_facts_for("BUSINESS"))
        self.assertIn("7 POIs", facts.to_prompt_facts_for("CULTURE"))
        self.assertNotIn("设计师/买手店", facts.to_prompt_facts_for("CULTURE"))

    def test_no_profile_returns_empty_facts(self):
        facts = retriever.StreetFacts()
        self.assertEqual(facts.to_prompt_facts_for("BUSINESS"), "")
        self.assertEqual(facts.to_prompt_facts_for("SPACE"), "")

    def test_failure_returns_empty_facts(self):
        with (
            patch.object(retriever.profile_service, "ensure_profiles"),
            patch.object(profiles, "search_profile", side_effect=RuntimeError("不可用")),
        ):
            actual = retriever.get_retriever().retrieve("上海新天地", "上海")
        self.assertFalse(actual.has_data)

    def test_final_recognized_name_reaches_search(self):
        with (
            patch.object(retriever.profile_service, "ensure_profiles"),
            patch.object(profiles, "search_profile", return_value=None) as search,
        ):
            retriever.get_retriever().retrieve("上海新天地", "上海", "黄浦区")
        search.assert_called_once_with("上海新天地", "上海", "黄浦区")

    def test_disabled_rag_skips_build_and_search(self):
        with (
            patch.object(retriever, "get_settings", return_value=MagicMock(rag_enabled=False)),
            patch.object(retriever.profile_service, "ensure_profiles") as build,
            patch.object(profiles, "search_profile") as search,
        ):
            self.assertFalse(retriever.get_retriever().retrieve("新天地").has_data)
        build.assert_not_called()
        search.assert_not_called()

    def test_all_metrics_still_score_without_reference(self):
        dimensions = ("SPACE", "BUSINESS", "CULTURE", "VITALITY", "INFLUENCE")
        metrics = []
        batches = []
        for dim in dimensions:
            rows = []
            for number in range(15):
                row = {
                    "metric_id": len(metrics) + 1,
                    "metric_code": f"{dim}_{number}", "dim_code": dim,
                }
                metrics.append(row)
                rows.append(row)
            batches.append({"dim_code": dim, "dim_name": dim, "metrics": rows})

        def score(street_name, batch, facts, task_id):
            self.assertIn("公开常识", facts)
            return [
                {"code": row["metric_code"], "score": 4, "reason": "原评分"}
                for row in batch["metrics"]
            ]

        with (
            patch.object(evaluation_service.pb, "group_metrics_by_dimension", return_value=batches),
            patch.object(evaluation_service, "_score_one_dimension", side_effect=score) as scoring,
            patch.object(evaluation_service, "progress"),
        ):
            result = evaluation_service.score_all_metrics(
                "无本地资料的街区", metrics, retriever.StreetFacts(), 1,
            )
        self.assertEqual(len(result), 75)
        self.assertEqual(scoring.call_count, 5)
        self.assertTrue(all(row["score"] == 4 for row in result.values()))


class ProfileLifecycleTests(unittest.TestCase):
    def test_rebuild_keeps_aggregation_and_writes_chroma(self):
        street = {"id": 28, "street_name": "新天地"}
        pois = [{"name": "咖啡", "source": "amap"}]
        expected = {"poi_count": 1, "extra_stats": {"fashion_tags": {}}}
        with (
            patch.object(profile_service, "connection_scope", fake_scope),
            patch.object(profile_service.repo, "get_street_by_id", return_value=street),
            patch.object(profile_service.repo, "list_pois_by_street", return_value=pois),
            patch.object(profile_service, "build_profile", return_value=expected) as build,
            patch.object(profiles, "put_profile", side_effect=lambda s, p: p) as put,
        ):
            result = profile_service.rebuild_profile(28)
        build.assert_called_once_with(pois)
        self.assertEqual(result["extra_stats"], expected["extra_stats"])
        self.assertEqual(result["street_id"], 28)
        self.assertEqual(put.call_args.args[0], street)

    def test_import_and_delete_pois_invalidate_profile(self):
        with (
            patch.object(resource_poi, "connection_scope", fake_scope),
            patch.object(resource_poi.repo, "delete_pois_by_street", return_value=4),
            patch.object(profiles, "invalidate_profile") as invalidate,
        ):
            self.assertEqual(resource_poi.delete_poi_by_street(28, "all")["deleted"], 4)
        invalidate.assert_called_once_with(28)
        from io import BytesIO
        from fastapi import UploadFile

        imported = {
            "street": {"id": 28, "name": "新天地"},
            "detected_format": "amap_csv", "source": "amap", "total_rows": 1,
            "inserted": 1, "updated": 0, "skipped": 0,
            "field_coverage": {}, "sample_rows": [], "warnings": [],
        }
        with (
            patch.object(resource_poi, "connection_scope", fake_scope),
            patch.object(resource_poi.poi_import_service, "import_upload", return_value=imported),
            patch.object(profiles, "invalidate_profile") as invalidate,
        ):
            asyncio.run(resource_poi.import_poi_file(
                file=UploadFile(filename="poi.csv", file=BytesIO(b"fixture")),
                street_name="新天地", city=None, district=None,
                source_mode="amap", clear_existing=False,
            ))
        invalidate.assert_called_once_with(28)

    def test_on_demand_build_includes_poi_places_beyond_evaluation_id(self):
        with (
            patch.object(profile_service, "connection_scope", fake_scope),
            patch.object(profile_service.repo, "list_resource_streets", return_value=[
                {"street_id": 28, "poi_total": 836},
                {"street_id": 30, "poi_total": 0},
            ]),
            patch.object(profiles, "profile_states", return_value={}),
            patch.object(profiles, "get_profile", return_value=None),
            patch.object(profile_service, "rebuild_profile") as build,
        ):
            profile_service.ensure_profiles()
        build.assert_called_once_with(28)


class ChromaTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.client = chromadb.EphemeralClient(
            settings=Settings(anonymized_telemetry=False),
        )
        self.name = "rag-test"
        try:
            self.client.delete_collection(self.name)
        except chromadb.errors.NotFoundError:
            pass
        self.store = self.client.create_collection(
            self.name, embedding_function=None, metadata={"hnsw:space": "cosine"},
        )
        self.addCleanup(self.client.delete_collection, self.name)

    def test_complete_profile_round_trip_invalidation_and_delete(self):
        street = {"id": 28, "street_name": "新天地", "city": None}
        profile = {
            "street_id": 28, "poi_count": 776, "avg_price": Decimal("114.78"),
            "extra_stats": '{"fashion_tags":{"nightlife":8}}',
            "update_time": datetime(2026, 11, 14),
        }
        with (
            patch.object(vector_store, "collection", return_value=self.store),
            patch.object(profiles, "embed_texts", return_value=[[1.0, 0.0]]) as embed,
        ):
            saved = profiles.put_profile(street, profile)
            self.assertEqual(saved, profiles.get_profile(28))
            self.assertEqual(saved["avg_price"], 114.78)
            self.assertEqual(saved["extra_stats"]["fashion_tags"], {"nightlife": 8})
            self.assertIn(28, profiles.profile_states())
            profiles.invalidate_profile(28)
            self.assertIsNone(profiles.get_profile(28))
            self.assertNotIn(28, profiles.profile_states())
            self.assertEqual(self.store.get(include=["documents"])["documents"], ["{}"])
            profiles.put_profile(street, profile)
            embed.assert_called_once_with(["新天地"], text_type="document")
            self.assertEqual(profiles.delete_profile(28), 1)
            self.assertIsNone(profiles.get_profile(28))

    def test_query_uses_only_recognized_name_and_accepts_missing_area(self):
        with (
            patch.object(vector_store, "collection", return_value=self.store),
            patch.object(profiles, "embed_texts", return_value=[[1.0, 0.0]]),
            patch.object(profiles, "query_vectors", return_value=((1.0, 0.0),)) as query,
        ):
            profiles.put_profile(
                {"id": 28, "street_name": "新天地"}, {"street_id": 28},
            )
            result = profiles.search_profile("上海新天地", "上海", "黄浦区")
            self.assertEqual(result, {"street_id": 28})
            self.assertEqual(query.call_args.args[0], ("上海新天地",))

    def test_low_similarity_ambiguity_and_area_conflict_return_none(self):
        with (
            patch.object(vector_store, "collection", return_value=self.store),
            patch.object(profiles, "embed_texts", return_value=[[1.0, 0.0]]),
            patch.object(profiles, "query_vectors", return_value=((0.0, 1.0),)),
        ):
            profiles.put_profile(
                {"id": 28, "street_name": "新天地", "city": "上海"},
                {"street_id": 28},
            )
            self.assertIsNone(profiles.search_profile("未知地点"))
        with (
            patch.object(vector_store, "collection", return_value=self.store),
            patch.object(profiles, "embed_texts", return_value=[[1.0, 0.0]]),
            patch.object(profiles, "query_vectors", return_value=((1.0, 0.0),)),
        ):
            self.assertIsNone(profiles.search_profile("新天地", "南京"))
            profiles.put_profile(
                {"id": 29, "street_name": "另一个新天地", "city": "上海"},
                {"street_id": 29},
            )
            self.assertIsNone(profiles.search_profile("新天地", "上海"))

    def test_image_top_one_excludes_disabled_records(self):
        path = Path(self.folder.name) / "image.jpg"
        path.write_bytes(b"fixture")
        checksum = vector_store.content_hash(b"fixture")
        self.store.upsert(
            ids=["1", "2"], embeddings=[[1.0, 0.0], [0.8, 0.6]],
            metadatas=[{"content_hash": checksum}] * 2,
        )
        rows = [
            {"id": 1, "file_name": "disabled", "image_url": "x", "enabled": 0},
            {"id": 2, "file_name": "enabled", "image_url": "x", "enabled": 1},
        ]
        settings = MagicMock(
            annotation_embedding_model="test", annotation_embedding_dim=2,
            annotation_match_top_n=5,
        )
        with (
            patch("app.services.annotation.matcher.get_settings", return_value=settings),
            patch.object(vector_store, "collection", return_value=self.store),
            patch.object(vector_store, "image_path", return_value=path),
            patch("app.services.annotation.matcher.embed_image", return_value=[1.0, 0.0]),
            patch("app.services.annotation.matcher.repo.list_annotation_images", return_value=rows),
        ):
            result = match_image(MagicMock(), "upload")
        self.assertEqual(result.annotation_id, 2)
        self.assertAlmostEqual(result.similarity, 0.8, places=4)

    def test_model_change_requires_explicit_rebuild(self):
        settings = MagicMock(rag_embedding_model="model-a", rag_embedding_dim=2)
        try:
            self.client.delete_collection("place_profile")
        except chromadb.errors.NotFoundError:
            pass
        self.addCleanup(self.client.delete_collection, "place_profile")
        with (
            patch.object(vector_store, "client", return_value=self.client),
            patch.object(vector_store, "get_settings", return_value=settings),
        ):
            store = vector_store.collection("place_profile", create=True)
            store.upsert(
                ids=["1"], embeddings=[[1.0, 0.0]], metadatas=[{"record_id": 1}],
            )
            settings.rag_embedding_model = "model-b"
            with self.assertRaisesRegex(RuntimeError, "强制重建"):
                vector_store.collection("place_profile")
            self.assertEqual(store.count(), 1)
            rebuilt = vector_store.collection("place_profile", create=True, rebuild=True)
            self.assertEqual(rebuilt.count(), 0)
            self.assertEqual(rebuilt.metadata["model"], "model-b")


if __name__ == "__main__":
    unittest.main()
