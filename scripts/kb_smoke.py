"""知识库端到端自检：向量库连通性、文档入库、检索回捞、引用生成。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from app.config import settings  # noqa: E402
from app.services import rag_service  # noqa: E402


def check_milvus() -> dict:
    from app.services.vector_store import COLLECTION_NAME, init_collection

    init_collection()
    from pymilvus import MilvusClient

    client = MilvusClient(uri=f"http://{settings.MILVUS_HOST}:{settings.MILVUS_PORT}")
    try:
        has = client.has_collection(collection_name=COLLECTION_NAME)
        stats = client.get_collection_stats(collection_name=COLLECTION_NAME) if has else {}
    finally:
        client.close()
    return {"uri": f"{settings.MILVUS_HOST}:{settings.MILVUS_PORT}", "collection": COLLECTION_NAME, "exists": has, "stats": stats}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="只检查向量库连通性")
    parser.add_argument("--doc", action="append", default=[], help="待入库文档路径，可重复")
    parser.add_argument("--query", default="签收后几天内可以无理由退货", help="检索用的问题")
    args = parser.parse_args()

    report: dict = {
        "embedding_key_configured": bool(settings.EMBEDDING_API_KEY or settings.DASHSCOPE_API_KEY),
        "embedding_model": settings.EMBEDDING_MODEL,
        "embedding_dim": settings.EMBEDDING_DIM,
    }

    try:
        report["milvus"] = check_milvus()
    except Exception as exc:  # noqa: BLE001
        report["milvus"] = {"error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1

    if not args.check:
        from app.services.ingest_pipeline import ingest

        docs = args.doc or [str(p) for p in sorted((BACKEND.parent / "data" / "source_docs").glob("*.md"))]
        ingested = []
        for doc in docs:
            try:
                ingested.append({"doc": Path(doc).name, **ingest(doc)})
            except Exception as exc:  # noqa: BLE001
                ingested.append({"doc": Path(doc).name, "error": f"{type(exc).__name__}: {exc}"})
        report["ingested"] = ingested
        hits = asyncio.run(rag_service.retrieve(args.query, top_k=3))
        report["query"] = args.query
        report["hits"] = hits

    print(json.dumps(report, ensure_ascii=False, indent=2))
    has_hits = bool(report.get("hits"))
    return 0 if (args.check or has_hits) else 2


if __name__ == "__main__":
    raise SystemExit(main())