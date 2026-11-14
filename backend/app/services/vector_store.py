"""内嵌 Chroma：保存地点画像、图片向量及索引配置。"""

from __future__ import annotations

import hashlib
import math
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.config import get_settings

PROJECT_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = PROJECT_ROOT / "backend"


def chroma_path() -> Path:
    path = Path(get_settings().rag_chroma_path)
    return path.resolve() if path.is_absolute() else (PROJECT_ROOT / path).resolve()


@lru_cache(maxsize=1)
def client():
    """延迟创建客户端，关闭默认模型和遥测。"""
    import chromadb
    from chromadb.config import Settings

    return chromadb.PersistentClient(
        path=str(chroma_path()),
        settings=Settings(anonymized_telemetry=False),
    )


def collection(
    kind: str, *, create: bool = False, rebuild: bool = False,
):
    from chromadb.errors import NotFoundError

    settings = get_settings()
    if kind == "place_profile":
        config = {
            "model": settings.rag_embedding_model,
            "dimension": settings.rag_embedding_dim,
            "preprocess": "place-name-v1",
        }
    elif kind == "case_image":
        config = {
            "model": settings.annotation_embedding_model,
            "dimension": settings.annotation_embedding_dim,
            "preprocess": f"jpeg85-rgb-{settings.annotation_embed_max_px}",
        }
    else:
        raise ValueError(f"未知向量集合：{kind}")
    try:
        result = client().get_collection(kind, embedding_function=None)
    except NotFoundError:
        if not create:
            return None
        result = client().get_or_create_collection(
            kind,
            embedding_function=None,
            metadata={"hnsw:space": "cosine", **config},
        )
    if any((result.metadata or {}).get(k) != v for k, v in config.items()):
        if not rebuild:
            raise RuntimeError(f"{kind} 模型或预处理配置变化，请强制重建对应索引")
        client().delete_collection(kind)
        return collection(kind, create=True)
    return result


def checked_vector(values, dimension: int) -> list[float]:
    vector = [float(v) for v in values]
    if len(vector) != dimension or not all(math.isfinite(v) for v in vector):
        raise ValueError(f"向量维数或数值异常，预期 {dimension} 维")
    norm = math.sqrt(sum(v * v for v in vector))
    if norm <= 0:
        raise ValueError("向量范数为零")
    return [v / norm for v in vector]


def image_path(image_url: str) -> Path:
    directory = Path(get_settings().annotation_dir)
    if not directory.is_absolute():
        directory = BACKEND_ROOT / directory
    return directory / Path(image_url).name


def content_hash(content: str | bytes) -> str:
    raw = content.encode("utf-8") if isinstance(content, str) else content
    return hashlib.sha256(raw).hexdigest()


def image_records(*, include_vectors: bool = False) -> dict[int, dict[str, Any]]:
    store = collection("case_image")
    if store is None:
        return {}
    include = ["metadatas", "embeddings"] if include_vectors else ["metadatas"]
    data = store.get(include=include)
    records = {}
    for i, key in enumerate(data["ids"]):
        record = dict(data["metadatas"][i] or {})
        if include_vectors:
            record["embedding"] = data["embeddings"][i].tolist()
        records[int(key)] = record
    return records


def put_image(annotation_id: int, vector, path: Path) -> None:
    settings = get_settings()
    values = checked_vector(vector, settings.annotation_embedding_dim)
    collection("case_image", create=True).upsert(
        ids=[str(annotation_id)],
        embeddings=[values],
        metadatas=[{
            "annotation_id": annotation_id,
            "content_hash": content_hash(path.read_bytes()),
        }],
    )


def delete_images(ids: list[int]) -> None:
    store = collection("case_image")
    if store is not None and ids:
        store.delete(ids=[str(i) for i in ids])
