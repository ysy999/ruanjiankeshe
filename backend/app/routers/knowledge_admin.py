"""Knowledge base administration: listing, version history, upload, reindex and deletion."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, HTTPException, UploadFile
from sqlalchemy import delete as sql_delete
from sqlalchemy import select, update

from app.db import SessionLocal
from app.services.ingest_pipeline import doc_versions
from app.services.knowledge_watcher import SOURCE_ROOT, _store_source, source_files

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/knowledge", tags=["knowledge"])

ALLOWED_SUFFIXES = {".md", ".txt", ".pdf"}


def _encode_id(path: str) -> str:
    """URL-safe opaque id derived from the path relative to the source root."""
    relative = Path(path).resolve().relative_to(SOURCE_ROOT.resolve()).as_posix()
    return base64.urlsafe_b64encode(relative.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_id(token: str) -> Path:
    padding = "=" * (-len(token) % 4)
    try:
        relative = base64.urlsafe_b64decode(token + padding).decode("utf-8")
    except Exception as exc:  # noqa: BLE001 - any malformed token is a client error
        raise HTTPException(status_code=400, detail="文档 ID 无效") from exc
    root = SOURCE_ROOT.resolve()
    target = (root / relative).resolve()
    if root not in target.parents:
        raise HTTPException(status_code=400, detail="文档 ID 无效")
    return target


def _active_versions() -> dict[str, str]:
    """Map doc_name to its latest active version, tolerating a missing table."""
    try:
        with SessionLocal() as db:
            rows = db.execute(
                select(doc_versions.c.doc_name, doc_versions.c.version)
                .where(doc_versions.c.status == "active")
                .order_by(doc_versions.c.created_at.desc(), doc_versions.c.id.desc())
            ).all()
    except Exception:  # noqa: BLE001 - the table is created on first ingest
        logger.warning("读取文档版本记录失败，暂按无版本处理", exc_info=True)
        return {}
    versions: dict[str, str] = {}
    for doc_name, version in rows:
        versions.setdefault(doc_name, version)
    return versions


def _serialize(row: Any, versions: dict[str, str]) -> dict[str, Any]:
    path = Path(row.path)
    updated = row.last_indexed_at
    if updated is None:
        try:
            updated = datetime.fromtimestamp(path.stat().st_mtime)
        except OSError:
            updated = None
    try:
        doc_id = _encode_id(row.path)
    except ValueError:
        doc_id = base64.urlsafe_b64encode(str(row.path).encode("utf-8")).decode("ascii").rstrip("=")
    return {
        "id": doc_id,
        "filename": path.name,
        "doc_type": path.suffix.lstrip(".").lower(),
        "chunk_count": int(row.chunk_count or 0),
        "dropped_count": int(row.dropped_count or 0),
        "version": versions.get(path.name, ""),
        "updated_at": updated.isoformat(timespec="seconds") if updated else "",
        "status": row.status,
        "path": str(row.path),
    }


def _ingest_document(path: str) -> dict[str, Any]:
    """Run the ingest pipeline, reporting failures instead of raising."""
    from app.services.ingest_pipeline import ingest

    try:
        return {"ok": True, **ingest(path)}
    except Exception as exc:  # noqa: BLE001 - surfaced to the caller as a status
        logger.exception("文档入库失败：%s", path)
        return {"ok": False, "error": str(exc)}


@router.get("")
def list_documents() -> dict[str, Any]:
    versions = _active_versions()
    with SessionLocal() as db:
        rows = db.execute(
            select(source_files).order_by(source_files.c.last_indexed_at.desc(), source_files.c.path)
        ).all()
    documents = [_serialize(row, versions) for row in rows]
    return {"code": 0, "msg": "ok", "data": {"documents": documents, "total": len(documents)}}


@router.get("/{doc_id}")
def get_document(doc_id: str) -> dict[str, Any]:
    target = str(_decode_id(doc_id))
    versions = _active_versions()
    with SessionLocal() as db:
        row = db.execute(select(source_files).where(source_files.c.path == target)).first()
    if row is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"code": 0, "msg": "ok", "data": _serialize(row, versions)}


@router.get("/{doc_id}/versions")
def list_versions(doc_id: str) -> dict[str, Any]:
    target = _decode_id(doc_id)
    try:
        with SessionLocal() as db:
            rows = db.execute(
                select(doc_versions.c.version, doc_versions.c.status, doc_versions.c.created_at)
                .where(doc_versions.c.doc_name == target.name)
                .order_by(doc_versions.c.created_at.desc(), doc_versions.c.id.desc())
            ).all()
    except Exception as exc:  # noqa: BLE001 - table absent means no history yet
        logger.warning("读取版本历史失败：%s", exc)
        rows = []
    history = [
        {
            "version": row.version,
            "status": row.status,
            "created_at": row.created_at.isoformat(timespec="seconds") if row.created_at else "",
        }
        for row in rows
    ]
    return {"code": 0, "msg": "ok", "data": {"doc_name": target.name, "versions": history}}


@router.post("/upload")
async def upload_document(file: UploadFile = File(...)) -> dict[str, Any]:
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise HTTPException(status_code=400, detail="仅支持上传 .md、.pdf、.txt 文件")
    name = Path(file.filename or "").name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="文件名不能为空")

    SOURCE_ROOT.mkdir(parents=True, exist_ok=True)
    destination = (SOURCE_ROOT / name).resolve()
    if SOURCE_ROOT.resolve() not in destination.parents:
        raise HTTPException(status_code=400, detail="文件名不合法")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="文件内容为空")
    destination.write_bytes(content)

    normalized = str(destination)
    digest = hashlib.md5(content).hexdigest()
    await asyncio.to_thread(_store_source, normalized, digest)
    result = await asyncio.to_thread(_ingest_document, normalized)
    return {"code": 0, "msg": "upload completed", "data": {"filename": name, "ingest": result}}


@router.post("/{doc_id}/reindex")
async def reindex_document(doc_id: str) -> dict[str, Any]:
    target = _decode_id(doc_id)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="源文件不存在，无法重新索引")
    digest = hashlib.md5(target.read_bytes()).hexdigest()
    await asyncio.to_thread(_store_source, str(target), digest)
    result = await asyncio.to_thread(_ingest_document, str(target))
    return {"code": 0, "msg": "reindex completed", "data": result}


@router.delete("/{doc_id}")
def delete_document(doc_id: str) -> dict[str, Any]:
    target = _decode_id(doc_id)
    doc_name = target.name

    version_rows = []
    try:
        with SessionLocal() as db:
            version_rows = db.execute(
                select(doc_versions.c.version)
                .where(doc_versions.c.doc_name == doc_name, doc_versions.c.status == "active")
            ).all()
            db.execute(update(doc_versions).where(doc_versions.c.doc_name == doc_name).values(status="deprecated"))
            db.execute(sql_delete(source_files).where(source_files.c.path == str(target)))
            db.commit()
    except Exception:  # noqa: BLE001 - removal below still frees the source file
        logger.exception("删除知识库记录失败：%s", doc_name)
        raise HTTPException(status_code=500, detail="删除知识库记录失败") from None

    # Vectors live in Milvus; when it is unreachable the file still stops being re-indexed.
    try:
        from app.services.vector_store import mark_deprecated

        for row in version_rows:
            mark_deprecated(doc_name, row.version)
    except Exception:  # noqa: BLE001 - vector cleanup is best effort
        logger.warning("向量库清理失败，已跳过：%s", doc_name)

    if target.is_file():
        target.unlink()
    return {"code": 0, "msg": "deleted", "data": {"filename": doc_name}}