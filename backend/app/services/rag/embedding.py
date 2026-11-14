"""百炼文本向量，查询缓存仅保存在进程内。"""

from __future__ import annotations

import time
from functools import lru_cache

import httpx

from app.core.config import get_settings
from app.services.vector_store import checked_vector

_ENDPOINT = (
    "https://dashscope.aliyuncs.com/api/v1/services/embeddings"
    "/text-embedding/text-embedding"
)


def embed_texts(texts: list[str], *, text_type: str) -> list[list[float]]:
    settings = get_settings()
    if not settings.llm_api_key:
        raise RuntimeError("文本向量服务未配置 API Key")
    if not texts or len(texts) > 10:
        raise ValueError("每次文本向量请求应包含 1～10 条文本")
    payload = {
        "model": settings.rag_embedding_model,
        "input": {"texts": texts},
        "parameters": {
            "dimension": settings.rag_embedding_dim,
            "text_type": text_type,
        },
    }
    for attempt in range(3):
        try:
            response = httpx.post(
                _ENDPOINT,
                json=payload,
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                timeout=settings.rag_embedding_timeout,
            )
            if (response.status_code in (429, 500, 502, 503, 504)
                    and attempt < 2 and text_type == "document"):
                time.sleep(attempt + 1)
                continue
            response.raise_for_status()
            break
        except httpx.TransportError:
            if attempt == 2 or text_type == "query":
                raise
            time.sleep(attempt + 1)
    rows = response.json().get("output", {}).get("embeddings", [])
    by_index = {int(row["text_index"]): row["embedding"] for row in rows}
    if set(by_index) != set(range(len(texts))):
        raise RuntimeError("文本向量接口返回条数或索引异常")
    return [
        checked_vector(by_index[i], settings.rag_embedding_dim)
        for i in range(len(texts))
    ]


@lru_cache(maxsize=128)
def query_vectors(
    texts: tuple[str, ...], model: str, dimension: int,
) -> tuple[tuple[float, ...], ...]:
    return tuple(tuple(v) for v in embed_texts(list(texts), text_type="query"))
