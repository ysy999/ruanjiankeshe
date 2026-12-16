import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.services import memory_service


@pytest.fixture
def memory_db(monkeypatch: pytest.MonkeyPatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    memory_service.metadata.create_all(engine, tables=[memory_service.visitor_memories])
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(memory_service, "engine", engine)
    monkeypatch.setattr(memory_service, "SessionLocal", factory)
    yield factory
    engine.dispose()


def test_extract_facts_from_statements():
    facts = memory_service.extract_facts("我叫小明，我最喜欢喝奶茶")
    assert "用户希望被称为小明" in facts
    assert "用户喜欢喝奶茶" in facts


def test_questions_are_not_stored_as_facts():
    assert memory_service.extract_facts("我喜欢什么颜色？") == []
    assert memory_service.extract_facts("记住：我的会员号是 A1024") == ["我的会员号是 A1024"]


async def test_remember_turn_and_recall(memory_db):
    await memory_service.remember_turn("visitor-a", "我叫小明", "好的小明")
    await memory_service.remember_turn("visitor-b", "我喜欢安静的环境", "收到")

    assert await memory_service.recall("visitor-a", "帮我推荐一款耳机") == ["用户希望被称为小明"]
    assert await memory_service.recall("visitor-b", "耳机") == ["用户喜欢安静的环境"]
    assert await memory_service.recall("visitor-c", "你好") == []


async def test_duplicate_facts_are_merged(memory_db):
    await memory_service.remember_turn("visitor-a", "我叫小明", "你好")
    await memory_service.remember_turn("visitor-a", "我叫小明", "又见面了")
    with memory_db() as db:
        rows = db.execute(select(memory_service.visitor_memories.c.content)).all()
    assert [row.content for row in rows] == ["用户希望被称为小明"]


async def test_recall_prefers_overlapping_memory(memory_db):
    await memory_service.remember_turn("visitor-a", "我叫小明", "你好")
    await memory_service.remember_turn("visitor-a", "我喜欢喝奶茶", "好的")
    hits = await memory_service.recall("visitor-a", "有什么奶茶推荐")
    assert hits[0] == "用户喜欢喝奶茶"


async def test_memories_are_capped(memory_db):
    for index in range(memory_service.MAX_MEMORIES_PER_VISITOR + 3):
        await memory_service.remember_turn("visitor-a", f"记住：偏好编号{index}", "好的")
    with memory_db() as db:
        rows = db.execute(
            select(memory_service.visitor_memories.c.content).where(
                memory_service.visitor_memories.c.visitor_id == "visitor-a"
            )
        ).all()
    assert len(rows) == memory_service.MAX_MEMORIES_PER_VISITOR
    contents = {row.content for row in rows}
    assert "偏好编号0" not in contents
    assert f"偏好编号{memory_service.MAX_MEMORIES_PER_VISITOR + 2}" in contents