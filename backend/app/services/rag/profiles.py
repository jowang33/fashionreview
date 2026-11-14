"""地点名称向量检索；完整画像 JSON 仅存 Chroma。"""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from threading import RLock
from typing import Any

from app.core.config import get_settings
from app.core.logging import get_logger
from app.services import vector_store
from app.services.rag.embedding import embed_texts, query_vectors

logger = get_logger(__name__)
mutation_lock = RLock()


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(f"不支持的画像字段类型：{type(value).__name__}")


def profile_json(profile: dict[str, Any]) -> str:
    payload = dict(profile)
    extra = payload.get("extra_stats")
    if isinstance(extra, (str, bytes)):
        payload["extra_stats"] = json.loads(extra)
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, default=_json_value,
    )


def put_profile(street: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    """只对导入地点名编码，刷新画像时复用名称向量。"""
    name = street["street_name"].strip()
    if not name:
        raise ValueError("地点名称为空")
    key = str(street["id"])
    with mutation_lock:
        store = vector_store.collection("place_profile", create=True)
        previous = store.get(ids=[key], include=["metadatas", "embeddings"])
        checksum = vector_store.content_hash(name)
        if (previous["ids"]
                and previous["metadatas"][0].get("name_hash") == checksum):
            vector = previous["embeddings"][0].tolist()
        else:
            vector = embed_texts([name], text_type="document")[0]
        document = profile_json(profile)
        metadata = {
            "street_id": street["id"], "street_name": name,
            "city": street.get("city") or "",
            "district": street.get("district") or "",
            "name_hash": checksum,
            "content_hash": vector_store.content_hash(document),
            "update_time": str(profile.get("update_time") or ""),
            "ready": True,
        }
        store.upsert(
            ids=[key], embeddings=[vector], documents=[document],
            metadatas=[metadata],
        )
    logger.info("画像已保存：%s", name)
    logger.debug("RAG 画像已保存 地点=%s POI=%s", name, profile.get("poi_count"))
    return json.loads(document)


def get_profile(street_id: int) -> dict[str, Any] | None:
    store = vector_store.collection("place_profile")
    if store is None:
        return None
    data = store.get(ids=[str(street_id)], include=["documents", "metadatas"])
    if not data["ids"] or not data["metadatas"][0].get("ready"):
        return None
    return json.loads(data["documents"][0])


def profile_states() -> dict[int, dict[str, Any]]:
    store = vector_store.collection("place_profile")
    if store is None:
        return {}
    data = store.get(where={"ready": True}, include=["metadatas"])
    return {
        int(key): metadata
        for key, metadata in zip(data["ids"], data["metadatas"])
    }


def invalidate_profile(street_id: int) -> None:
    """POI 变化后清除旧画像，保留名称向量供重建复用。"""
    with mutation_lock:
        store = vector_store.collection("place_profile")
        if store is None:
            return
        data = store.get(
            ids=[str(street_id)], include=["metadatas", "embeddings"],
        )
        if data["ids"]:
            metadata = dict(
                data["metadatas"][0], ready=False,
                content_hash=vector_store.content_hash("{}"),
            )
            store.update(
                ids=data["ids"], metadatas=[metadata], documents=["{}"],
                embeddings=[data["embeddings"][0].tolist()],
            )
            logger.info("画像待刷新：%s", metadata["street_name"])
            logger.debug("RAG 画像待刷新 street_id=%s", street_id)


def delete_profile(street_id: int) -> int:
    with mutation_lock:
        store = vector_store.collection("place_profile")
        if store is None:
            return 0
        ids = store.get(ids=[str(street_id)], include=[])["ids"]
        if ids:
            store.delete(ids=ids)
        return len(ids)


def _same_area(left: str, right: str, suffix: str) -> bool:
    return left.removesuffix(suffix) == right.removesuffix(suffix)


def search_profile(
    recognized_name: str, city: str | None = None, district: str | None = None,
) -> dict[str, Any] | None:
    """检索最终识别名称，已知行政区仅用于候选核对。"""
    settings = get_settings()
    if not settings.rag_enabled or not recognized_name.strip():
        return None
    store = vector_store.collection("place_profile")
    if store is None or not store.count():
        return None
    vector = query_vectors(
        (recognized_name.strip(),),
        settings.rag_embedding_model, settings.rag_embedding_dim,
    )[0]
    result = store.query(
        query_embeddings=[list(vector)], where={"ready": True},
        n_results=min(5, store.count()),
        include=["documents", "metadatas", "distances"],
    )
    candidates = []
    for metadata, document, distance in zip(
        result["metadatas"][0], result["documents"][0], result["distances"][0],
    ):
        if (city and metadata.get("city")
                and not _same_area(city, metadata["city"], "市")):
            continue
        if (district and metadata.get("district")
                and not _same_area(district, metadata["district"], "区")):
            continue
        candidates.append((1.0 - float(distance), metadata, document))
    if not candidates:
        logger.debug("RAG 未命中 地点=%s", recognized_name)
        return None
    score, metadata, document = candidates[0]
    margin = score - candidates[1][0] if len(candidates) > 1 else 1.0
    if (score < settings.rag_profile_min_similarity
            or margin < settings.rag_profile_min_margin):
        logger.debug(
            "RAG 未采用 地点=%s 候选=%s 相似度=%.3f 分差=%.3f",
            recognized_name, metadata["street_name"], score, margin,
        )
        return None
    logger.info("命中画像：%s", metadata["street_name"])
    logger.debug(
        "RAG 命中 地点=%s → %s 相似度=%.3f",
        recognized_name, metadata["street_name"], score,
    )
    return json.loads(document)
