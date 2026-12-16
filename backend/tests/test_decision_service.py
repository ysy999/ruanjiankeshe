import json

import httpx
import pytest

from app.models import CallLog, Session as ChatSession, User
from app.services import decision_service, orchestrator


def test_rule_classifier_signals():
    order = decision_service.classify_by_rule("查一下订单 O20261001001")
    assert order is not None and order.intent == "order" and order.confidence >= 0.9

    human = decision_service.classify_by_rule("我要转人工客服")
    assert human is not None and human.intent == "human" and human.confidence >= 0.9

    knowledge = decision_service.classify_by_rule("退货政策是什么")
    assert knowledge is not None and knowledge.intent == "knowledge"

    chitchat = decision_service.classify_by_rule("你好")
    assert chitchat is not None and chitchat.intent == "chitchat"

    assert decision_service.classify_by_rule("那个事情你们看着办吧") is None


@pytest.mark.asyncio
async def test_call_jev_parses_typed_answers():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={
            "model": "jev-1.14.0",
            "answers": {
                "intent": {
                    "type": "choice",
                    "choice": "knowledge",
                    "confidence": 0.97,
                    "probabilities": {"knowledge": 0.97, "order": 0.02, "chitchat": 0.0, "human": 0.01},
                },
                "human_needed": {"type": "noul", "noul": 0.03},
            },
            "usage": {"input_tokens": 420, "output_tokens": 20},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await decision_service.call_jev("怎么申请退货", client=client, api_key="sk-test")

    assert seen["url"].endswith("/v1/systemone")
    assert seen["auth"] == "Bearer sk-test"
    assert seen["body"]["model"] == decision_service.settings.JEV_MODEL
    assert seen["body"]["state"]["user_message"] == "怎么申请退货"
    assert seen["body"]["questions"]["intent"]["type"] == "choice"
    assert seen["body"]["questions"]["human_needed"]["type"] == "noul"

    assert result.intent == "knowledge"
    assert result.source == "jev"
    assert result.confidence == pytest.approx(0.97)
    assert result.to_human == pytest.approx(0.03)
    assert result.cost_usd == pytest.approx(420 / 1_000_000 * 0.042)
    assert result.trace[0]["input_tokens"] == 420


@pytest.mark.asyncio
async def test_decide_intent_uses_jev_and_human_threshold():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "model": "jev-1.14.0",
            "answers": {
                "intent": {"type": "choice", "choice": "knowledge", "confidence": 0.9},
                "human_needed": {"type": "noul", "noul": 0.85},
            },
            "usage": {"input_tokens": 300},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await decision_service.decide_intent(
            "你们这个东西到底怎么回事", mode="hybrid", jev_client=client, jev_api_key="sk-test"
        )
    assert result.source == "jev"
    assert result.intent == "human"
    assert any(item.get("stage") == "human_threshold" for item in result.trace)


@pytest.mark.asyncio
async def test_low_confidence_jev_falls_back_to_llm(monkeypatch):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "model": "jev-1.14.0",
            "answers": {
                "intent": {"type": "choice", "choice": "knowledge", "confidence": 0.4},
                "human_needed": {"type": "noul", "noul": 0.1},
            },
            "usage": {"input_tokens": 200},
        })

    async def fake_llm(_messages):
        return "order"

    monkeypatch.setattr(decision_service.llm_client, "classify_intent", fake_llm)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await decision_service.decide_intent(
            "帮我看看那个东西", mode="hybrid", jev_client=client, jev_api_key="sk-test"
        )
    assert result.source == "llm"
    assert result.intent == "order"
    assert result.fallback_reason is not None and result.fallback_reason.startswith("jev_low_confidence")
    assert [item.get("method") for item in result.trace if item.get("method")] == ["jev", "jev", "llm"]


@pytest.mark.asyncio
async def test_jev_error_then_llm_error_falls_back_to_rule_or_human(monkeypatch):
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("jev timeout", request=request)

    async def failing_llm(_messages):
        raise RuntimeError("llm unavailable")

    monkeypatch.setattr(decision_service.llm_client, "classify_intent", failing_llm)
    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
        human = await decision_service.decide_intent(
            "那个事情你们看着办吧", mode="hybrid", jev_client=client, jev_api_key="sk-test"
        )
        ruled = await decision_service.decide_intent(
            "退款政策", mode="hybrid", jev_client=client, jev_api_key="sk-test"
        )

    assert human.intent == "human" and human.source == "fallback"
    assert human.fallback_reason is not None and human.fallback_reason.startswith("jev_error")
    assert any(item.get("method") == "jev" and item.get("status") == "error" for item in human.trace)

    assert ruled.intent == "knowledge" and ruled.source == "rule_fallback"
    assert ruled.fallback_reason is not None and ruled.fallback_reason.startswith("jev_error")


@pytest.mark.asyncio
async def test_orchestrator_handoff_skips_llm_and_rag(test_db, monkeypatch):
    with test_db() as db:
        user = User(username="visitor-handoff", password_hash="")
        db.add(user)
        db.flush()
        session = ChatSession(user_id=user.id, title="新对话")
        db.add(session)
        db.commit()
        session_id = session.id

    async def no_memory(*_args, **_kwargs):
        return []

    async def no_remember(*_args, **_kwargs):
        return None

    async def fake_decide(*_args, **_kwargs):
        return decision_service.DecisionResult(
            intent="human", source="jev", confidence=0.98, latency_ms=120, to_human=0.95
        )

    async def forbidden_stream(*_args, **_kwargs):
        raise AssertionError("handoff must not call the answer LLM")
        yield ""  # pragma: no cover

    async def forbidden_retrieve(*_args, **_kwargs):
        raise AssertionError("handoff must not call RAG")

    monkeypatch.setattr(orchestrator, "get_profile", lambda _visitor: {"style": "friendly", "length": "medium"})
    monkeypatch.setattr(orchestrator, "recall", no_memory)
    monkeypatch.setattr(orchestrator, "remember_turn", no_remember)
    monkeypatch.setattr(orchestrator.decision_service, "decide_intent", fake_decide)
    monkeypatch.setattr(orchestrator.llm_client, "chat_stream", forbidden_stream)
    monkeypatch.setattr(orchestrator.rag_service, "retrieve", forbidden_retrieve)

    events = [event async for event in orchestrator.handle_chat(str(session_id), "你们必须给我一个说法", "handoff")]
    decoded = [event.decode("utf-8") for event in events]
    assert any("event: decision" in item and '"intent": "human"' in item for item in decoded)
    assert any(orchestrator.HANDOFF_ANSWER in item for item in decoded)
    assert any("event: done" in item for item in decoded)

    with test_db() as db:
        logs = db.query(CallLog).filter(CallLog.tool_name == "decision").all()
        assert len(logs) == 1
        assert logs[0].result["intent"] == "human"
        assert logs[0].result["source"] == "jev"