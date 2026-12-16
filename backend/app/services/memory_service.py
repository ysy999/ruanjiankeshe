"""Rule-based long-term memory for visitor-specific conversation facts.

Mem0 was removed because its current releases reject the in-process "memory"
vector store used by the original configuration, which made long-term memory
silently fail. Facts are now extracted with deterministic rules and stored in
the application database (table ``visitor_memories``), so the feature needs
no extra LLM or embedding calls.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, delete, select, update

from app.db import SessionLocal, engine

logger = logging.getLogger(__name__)

metadata = MetaData()
visitor_memories = Table(
    "visitor_memories",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("visitor_id", String(64), nullable=False, index=True),
    Column("content", String(512), nullable=False),
    Column("created_at", DateTime, nullable=False, default=datetime.utcnow),
    Column("updated_at", DateTime, nullable=False, default=datetime.utcnow),
)

MAX_MEMORIES_PER_VISITOR = 20
RECALL_LIMIT = 3

# Questions such as "我喜欢什么" must not be stored as preferences.
_QUESTION_HINT = re.compile(r"[?？]|吗[。！!]*$|什么|怎么|哪|多少个|多少|如何|为什么|几点|几天")

_REMEMBER_PATTERN = re.compile(r"^记住[：:，,\s]*(.+)$")

# Ordered from most specific to most generic; each template formats regex groups.
_FACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:我叫|我的名字是|我名字叫|你可以叫我|叫我)([^\s，。,.!?！？]{1,20})"), "用户希望被称为{0}"),
    (re.compile(r"我(?:最)?(?:喜欢|偏爱|偏好|习惯)([^。！？!?，,]{1,40})"), "用户喜欢{0}"),
    (re.compile(r"我(?:不喜欢|讨厌|不想要)([^。！？!?，,]{1,40})"), "用户不喜欢{0}"),
    (re.compile(r"我是([^。！？!?，,]{0,20}(?:学生|老师|工程师|程序员|上班族))"), "用户是{0}"),
    (re.compile(r"我(?:住在|来自)([\u4e00-\u9fa5A-Za-z]{2,12})"), "用户在{0}"),
    (re.compile(r"我在([\u4e00-\u9fa5A-Za-z]{2,12})(?:工作|上班|生活|上学|读书)"), "用户在{0}"),
    (re.compile(r"我的([^\s，。,.!?！？]{1,12})(?:是|叫)([^。！？!?，,]{1,40})"), "用户的{0}：{1}"),
)

_TOKEN_WORD = re.compile(r"[a-z0-9]{2,}")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")


def _ensure_table() -> None:
    """Create the memory table on first use (existing databases are not migrated)."""
    metadata.create_all(bind=engine, tables=[visitor_memories])


def extract_facts(message: str) -> list[str]:
    """Extract stable visitor facts/preferences from one user message."""
    text = (message or "").strip()
    if not text:
        return []

    remember = _REMEMBER_PATTERN.search(text)
    if remember:
        fact = re.sub(r"\s+", " ", remember.group(1)).strip()[:500]
        return [fact] if fact else []

    if _QUESTION_HINT.search(text):
        return []

    facts: list[str] = []
    for pattern, template in _FACT_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        groups = [group.strip() for group in match.groups()]
        fact = re.sub(r"\s+", " ", template.format(*groups)).strip()[:500]
        if fact and fact not in facts:
            facts.append(fact)
    return facts


def _tokens(text: str) -> set[str]:
    tokens = set(_TOKEN_WORD.findall(text.lower()))
    for run in _CJK_RUN.findall(text):
        tokens.update(run)
        tokens.update(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def _remember(visitor_id: str, user_msg: str, ai_msg: str) -> int:
    """Store facts extracted from the user message; returns the number of facts found."""
    facts = extract_facts(user_msg)
    if not facts:
        return 0
    _ensure_table()
    now = datetime.utcnow()
    stored = 0
    with SessionLocal() as db:
        rows = db.execute(
            select(visitor_memories.c.id, visitor_memories.c.content)
            .where(visitor_memories.c.visitor_id == visitor_id)
        ).all()
        existing = {row.content: row.id for row in rows}
        for fact in facts:
            if fact in existing:
                db.execute(
                    update(visitor_memories)
                    .where(visitor_memories.c.id == existing[fact])
                    .values(updated_at=now)
                )
            else:
                db.execute(
                    visitor_memories.insert().values(
                        visitor_id=visitor_id,
                        content=fact,
                        created_at=now,
                        updated_at=now,
                    )
                )
            stored += 1
        db.commit()

        keep_rows = db.execute(
            select(visitor_memories.c.id)
            .where(visitor_memories.c.visitor_id == visitor_id)
            .order_by(visitor_memories.c.updated_at.desc(), visitor_memories.c.id.desc())
            .limit(MAX_MEMORIES_PER_VISITOR)
        ).all()
        keep_ids = [row.id for row in keep_rows]
        if keep_ids:
            db.execute(
                delete(visitor_memories).where(
                    visitor_memories.c.visitor_id == visitor_id,
                    visitor_memories.c.id.notin_(keep_ids),
                )
            )
            db.commit()
    logger.info("长期记忆已更新 visitor_id=%s facts=%d", visitor_id, stored)
    return stored


async def remember_turn(visitor_id: str, user_msg: str, ai_msg: str) -> None:
    """Store one completed user/assistant exchange."""
    await asyncio.to_thread(_remember, visitor_id, user_msg, ai_msg)


def _recall(visitor_id: str, query: str) -> list[str]:
    _ensure_table()
    with SessionLocal() as db:
        rows = db.execute(
            select(visitor_memories.c.content)
            .where(visitor_memories.c.visitor_id == visitor_id)
            .order_by(visitor_memories.c.updated_at.desc(), visitor_memories.c.id.desc())
            .limit(100)
        ).all()
    contents: list[str] = [str(row.content) for row in rows]
    if not contents:
        return []

    query_tokens = _tokens(query or "")
    scored: list[tuple[int, int, str]] = [
        (len(query_tokens & _tokens(content)), -index, content)
        for index, content in enumerate(contents)
    ]
    scored.sort(reverse=True)
    relevant = [content for overlap, _, content in scored if overlap > 0][:RECALL_LIMIT]
    if relevant:
        return relevant
    # No lexical overlap: fall back to the most recent facts (name, style...).
    return contents[:RECALL_LIMIT]


async def recall(visitor_id: str, query: str) -> list[str]:
    """Return up to three relevant memories for a visitor."""
    return await asyncio.to_thread(_recall, visitor_id, query)