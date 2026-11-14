"""Chroma 图片匹配，沿用 Top-1 属性关联和 Top-N 留痕。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.core.config import get_settings
from app.core.logging import get_logger
from app.db import repository as repo
from app.services.annotation.embedding import embed_image
from app.services import vector_store as vectors

logger = get_logger(__name__)


@dataclass
class MatchResult:
    """一次匹配的结果。"""

    annotation_id: int
    file_name: str
    similarity: float
    candidates: list[dict[str, Any]]  # Top-N 留痕 [{annotation_id, file_name, similarity}]
    model: str


def cosine(a: list[float], b: list[float]) -> float:
    """两个**单位**向量的余弦相似度（即点积）。

    长度不等时按较短者截断 —— 维度不一致本应在取数时就被过滤掉，这里只做兜底
    以免抛异常拖垮整条点评链路。
    """
    n = min(len(a), len(b))
    if n == 0:
        return 0.0
    return sum(a[i] * b[i] for i in range(n))


def similarity_matrix(vectors: list[list[float]]) -> list[list[float]]:
    """两两相似度矩阵（供 calibrate.py 标定使用）。

    与 match_image 共用 cosine()，保证标定脚本量到的分布与线上口径完全一致。
    """
    n = len(vectors)
    matrix = [[0.0] * n for _ in range(n)]
    for i in range(n):
        matrix[i][i] = cosine(vectors[i], vectors[i])
        for j in range(i + 1, n):
            s = cosine(vectors[i], vectors[j])
            matrix[i][j] = s
            matrix[j][i] = s
    return matrix


def match_image(conn, image_path: str) -> MatchResult | None:
    """把上传照片与标注库比对，返回 Top-1。

    只与**当前配置的 model + dim** 一致的向量比对：换过模型的旧向量属于另一个
    语义空间，混比会算出毫无意义的相似度且不会报错，必须显式跳过。

    :return: Top-1 结果；标注库无可比向量时返回 None
    """
    settings = get_settings()
    model = settings.annotation_embedding_model
    dim = settings.annotation_embedding_dim

    store = vectors.collection("case_image")
    if store is None or store.count() == 0:
        logger.debug(
            "标注库暂无可比向量（model=%s dim=%s），跳过图片属性匹配", model, dim,
        )
        return None
    records = vectors.image_records()
    rows = {}
    for row in repo.list_annotation_images(conn):
        meta = records.get(row["id"])
        path = vectors.image_path(row["image_url"])
        if (row["enabled"] and meta and path.is_file()
                and meta.get("content_hash") == vectors.content_hash(path.read_bytes())):
            rows[str(row["id"])] = row
    if not rows:
        return None
    top_n = max(1, settings.annotation_match_top_n)
    query = vectors.checked_vector(embed_image(image_path), dim)
    result = store.query(
        query_embeddings=[query],
        ids=list(rows),
        n_results=min(top_n, len(rows)),
        include=["distances"],
    )
    candidates = [
        {
            "annotation_id": int(key),
            "file_name": rows[key]["file_name"],
            "similarity": round(1.0 - float(distance), 5),
        }
        for key, distance in zip(result["ids"][0], result["distances"][0])
    ]
    if not candidates:
        return None
    best = candidates[0]
    return MatchResult(
        annotation_id=best["annotation_id"],
        file_name=best["file_name"],
        similarity=best["similarity"],
        candidates=candidates,
        model=model,
    )
