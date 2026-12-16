"""Query-time retrieval over the Milvus knowledge index.

The retriever is intentionally defensive: a missing embedding key or an unreachable
Milvus must degrade to "no knowledge this turn" so the chat still answers and the
orchestrator can tell the user the evidence was insufficient.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


def _retrieve_sync(query: str, top_k: int) -> list[dict[str, Any]]:
    from app.services.embedding_client import EmbeddingClient
    from app.services.vector_store import search

    vector = EmbeddingClient().embed_query(query)
    hits = search(vector, top_k=top_k)

    results: list[dict[str, Any]] = []
    for hit in hits:
        snippet = str(hit.get("chunk_text") or hit.get("snippet") or "").strip()
        if not snippet:
            continue
        results.append(
            {
                "doc_name": str(hit.get("doc_name") or ""),
                "snippet": snippet,
                "score": hit.get("score"),
                "page": hit.get("page"),
            }
        )
    return results


async def retrieve(query: str, top_k: int = 4) -> list[dict[str, Any]]:
    """Return the most relevant knowledge chunks for a user question."""
    text = (query or "").strip()
    if not text or top_k <= 0:
        return []
    try:
        return await asyncio.to_thread(_retrieve_sync, text, top_k)
    except Exception:  # noqa: BLE001 - retrieval must never break the chat turn
        logger.exception("知识库检索失败，本轮按无资料处理")
        return []