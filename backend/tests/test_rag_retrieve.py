import pytest

from app.services import embedding_client, rag_service, vector_store


@pytest.mark.asyncio
async def test_retrieve_maps_vector_hits_to_citations(monkeypatch):
    monkeypatch.setattr(embedding_client.EmbeddingClient, "embed_query", lambda _self, _text: [0.1, 0.2])
    captured: dict = {}

    def fake_search(vector, top_k=5, doc_type=None):
        captured["vector"] = vector
        captured["top_k"] = top_k
        return [
            {"chunk_text": "签收后七天内可申请无理由退货。", "doc_name": "售后政策.md", "score": 0.12, "page": None},
            {"chunk_text": "   ", "doc_name": "空片段.md", "score": 0.9, "page": None},
        ]

    monkeypatch.setattr(vector_store, "search", fake_search)
    results = await rag_service.retrieve("退货怎么申请", top_k=3)

    assert captured["top_k"] == 3
    assert captured["vector"] == [0.1, 0.2]
    assert len(results) == 1
    assert results[0]["doc_name"] == "售后政策.md"
    assert "七天" in results[0]["snippet"]


@pytest.mark.asyncio
async def test_retrieve_degrades_to_empty_when_embedding_fails(monkeypatch):
    def boom(_self, _text):
        raise RuntimeError("Embedding API key is missing.")

    monkeypatch.setattr(embedding_client.EmbeddingClient, "embed_query", boom)
    assert await rag_service.retrieve("退款政策是什么") == []


@pytest.mark.asyncio
async def test_retrieve_degrades_to_empty_when_vector_store_fails(monkeypatch):
    monkeypatch.setattr(embedding_client.EmbeddingClient, "embed_query", lambda _self, _text: [0.1])

    def boom(*_args, **_kwargs):
        raise ConnectionError("Milvus unreachable at 127.0.0.1:19530")

    monkeypatch.setattr(vector_store, "search", boom)
    assert await rag_service.retrieve("退款政策是什么") == []


@pytest.mark.asyncio
async def test_retrieve_skips_blank_query():
    assert await rag_service.retrieve("   ") == []