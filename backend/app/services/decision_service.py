"""Decision routing for customer-service chat.

Primary path in hybrid mode:
1. Strong rule signals short-circuit (explicit order id / explicit human request).
2. Jev (TypeSafe System One decision model) classifies intent and transfer-to-human
   probability in a single structured call when JEV_API_KEY is configured.
3. When Jev is unconfigured, uncertain (low confidence), or fails/times out, the
   request degrades to the ordinary LLM classifier.
4. If the LLM is also unavailable, keyword rules decide; if even keywords are
   inconclusive, the safe default is handoff to a human agent.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import settings
from app.services import llm_client

logger = logging.getLogger(__name__)

VALID_INTENTS = ("knowledge", "order", "chitchat", "human")

_ORDER_ID_RE = re.compile(r"\bO\d{11}\b", re.IGNORECASE)
_EXPLICIT_HUMAN_RE = re.compile(r"转人工|人工客服|找人工|接人工|真人客服|人工服务|叫你们经理|找你们领导")
_HUMAN_HINTS = ("投诉", "举报", "维权", "太气人", "骗子", "差评")
_ORDER_HINTS = ("订单", "物流", "快递", "运单", "发货", "到哪", "签收", "配送", "包裹", "什么时候到", "到货")
_KNOWLEDGE_HINTS = (
    "退货", "退款", "售后", "发票", "保修", "质保", "运费", "政策", "流程", "怎么", "如何",
    "多久", "几天", "能退", "可以退", "支持", "使用说明", "说明书", "参数", "规格",
    "价格", "多少钱", "地址", "营业时间", "客服电话", "会员", "优惠", "活动", "换货",
    "维修", "注意",
)
_CHITCHAT_HINTS = (
    "你好", "您好", "嗨", "哈喽", "在吗", "谢谢", "感谢", "再见", "拜拜", "你是谁",
    "早上好", "晚上好", "下午好", "讲个笑话", "聊聊天", "无聊",
)

INTENT_LABELS_ZH = {
    "knowledge": "知识库问答",
    "order": "订单查询",
    "chitchat": "闲聊",
    "human": "转人工",
}


@dataclass
class DecisionResult:
    intent: str
    source: str
    confidence: float = 0.0
    latency_ms: int = 0
    fallback_reason: str | None = None
    cost_usd: float = 0.0
    to_human: float | None = None
    trace: list[dict[str, Any]] = field(default_factory=list)


def _count_hits(text: str, hints: tuple[str, ...]) -> int:
    return sum(1 for hint in hints if hint in text)


def classify_by_rule(message: str) -> DecisionResult | None:
    """Cheap keyword/regex intent classifier.

    Returns None when no signal is found so callers can distinguish
    "rule has an opinion" from "rule is uncertain".
    """
    text = (message or "").strip()
    if not text:
        return None

    if _ORDER_ID_RE.search(text):
        return DecisionResult(
            intent="order",
            source="rule",
            confidence=0.99,
            trace=[{"method": "rule", "signal": "order_id_regex", "intent": "order", "confidence": 0.99}],
        )

    if _EXPLICIT_HUMAN_RE.search(text):
        return DecisionResult(
            intent="human",
            source="rule",
            confidence=0.95,
            trace=[{"method": "rule", "signal": "explicit_human_regex", "intent": "human", "confidence": 0.95}],
        )

    scores = {
        "human": _count_hits(text, _HUMAN_HINTS),
        "order": _count_hits(text, _ORDER_HINTS),
        "knowledge": _count_hits(text, _KNOWLEDGE_HINTS),
        "chitchat": _count_hits(text, _CHITCHAT_HINTS),
    }
    ranked = sorted(scores.items(), key=lambda pair: pair[1], reverse=True)
    best_intent, best_score = ranked[0]
    second_score = ranked[1][1]
    if best_score <= 0 or best_score == second_score:
        return None

    confidence = min(0.85, 0.6 + 0.1 * best_score)
    return DecisionResult(
        intent=best_intent,
        source="rule",
        confidence=confidence,
        trace=[{
            "method": "rule",
            "signal": "keyword_score",
            "intent": best_intent,
            "confidence": confidence,
            "scores": scores,
        }],
    )


def _jev_questions() -> dict[str, Any]:
    return {
        "intent": {
            "type": "choice",
            "instructions": "判断这条电商智能客服的用户消息应走哪条处理路径。",
            "criteria": {
                "knowledge": "咨询商品信息、售后政策、退款退货规则、发票、保修、使用说明等可由知识库回答的问题。",
                "order": "需要查询具体订单状态、物流进度、发货、签收、配送进度等信息，通常包含订单号或指代某笔订单。",
                "chitchat": "问候、寒暄、感谢、告别、与业务无关的闲聊，或没有明确业务诉求。",
                "human": "明确要求人工客服，或投诉、维权、情绪激烈、要求升级处理。",
            },
        },
        "human_needed": {
            "type": "noul",
            "instructions": "用户是否明确要求转人工，或表达投诉、强烈不满、要求升级处理？",
            "criteria": {
                "true": "明确要求人工客服，或表达投诉、维权、强烈不满、要求升级处理。",
                "false": "普通的业务咨询、订单查询、问候或闲聊，没有投诉升级诉求。",
            },
        },
    }


def _jev_state(message: str, history: list[dict[str, str]] | None) -> dict[str, Any]:
    state: dict[str, Any] = {"user_message": message}
    if history:
        recent = [
            {"role": item.get("role", ""), "content": str(item.get("content", ""))[:300]}
            for item in history[-4:]
            if item.get("content")
        ]
        if recent:
            state["recent_messages"] = recent
    return state


async def call_jev(
    message: str,
    history: list[dict[str, str]] | None = None,
    *,
    client: httpx.AsyncClient | None = None,
    api_key: str | None = None,
) -> DecisionResult:
    """Call Jev's System One endpoint and parse its typed answers."""
    api_key = (settings.JEV_API_KEY if api_key is None else api_key) or ""
    if not api_key.strip():
        raise RuntimeError("JEV_API_KEY is not configured")

    url = settings.JEV_BASE_URL.rstrip("/") + "/v1/systemone"
    payload = {
        "model": settings.JEV_MODEL,
        "state": _jev_state(message, history),
        "questions": _jev_questions(),
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Idempotency-Key": f"chat-{uuid.uuid4()}",
    }
    started = time.perf_counter()
    if client is not None:
        response = await client.post(url, json=payload, headers=headers, timeout=settings.JEV_TIMEOUT_SECONDS)
    else:
        async with httpx.AsyncClient(timeout=settings.JEV_TIMEOUT_SECONDS) as own_client:
            response = await own_client.post(url, json=payload, headers=headers)
    latency_ms = int((time.perf_counter() - started) * 1000)
    response.raise_for_status()
    data = response.json()

    answers = data.get("answers") or {}
    intent_answer = answers.get("intent") or {}
    human_answer = answers.get("human_needed") or {}
    choice = intent_answer.get("choice")
    if choice not in VALID_INTENTS:
        raise ValueError(f"Jev returned invalid intent choice: {choice!r}")
    confidence = intent_answer.get("confidence")
    if confidence is None:
        confidence = (intent_answer.get("probabilities") or {}).get(choice, 0.0)
    confidence = float(confidence)
    if not 0.0 <= confidence <= 1.0:
        raise ValueError(f"Jev returned invalid confidence: {confidence!r}")
    human_prob = human_answer.get("noul")
    if human_prob is not None:
        human_prob = float(human_prob)
        if not 0.0 <= human_prob <= 1.0:
            raise ValueError(f"Jev returned invalid human probability: {human_prob!r}")

    input_tokens = int((data.get("usage") or {}).get("input_tokens", 0) or 0)
    cost_usd = input_tokens / 1_000_000 * settings.JEV_INPUT_PRICE_PER_M_USD
    trace = {
        "method": "jev",
        "model": data.get("model", settings.JEV_MODEL),
        "intent": choice,
        "confidence": confidence,
        "to_human": human_prob,
        "input_tokens": input_tokens,
        "latency_ms": latency_ms,
        "cost_usd": cost_usd,
    }
    return DecisionResult(
        intent=choice,
        source="jev",
        confidence=confidence,
        latency_ms=latency_ms,
        cost_usd=cost_usd,
        to_human=human_prob,
        trace=[trace],
    )


def _finalize(result: DecisionResult, started: float, trace: list[dict[str, Any]], fallback_reason: str | None) -> DecisionResult:
    result.latency_ms = int((time.perf_counter() - started) * 1000)
    result.fallback_reason = fallback_reason
    result.trace = [*trace, *result.trace] if result.source == "rule" and trace else trace or result.trace
    return result


async def decide_intent(
    message: str,
    history: list[dict[str, str]] | None = None,
    *,
    mode: str | None = None,
    jev_client: httpx.AsyncClient | None = None,
    jev_api_key: str | None = None,
) -> DecisionResult:
    """Route a user message to knowledge / order / chitchat / human."""
    started = time.perf_counter()
    selected_mode = (mode or settings.DECISION_MODE or "hybrid").strip().lower()
    trace: list[dict[str, Any]] = []
    fallback_reason: str | None = None

    rule_result = classify_by_rule(message)

    if selected_mode == "rule":
        if rule_result is not None:
            return _finalize(rule_result, started, trace, None)
        return DecisionResult(
            intent="chitchat",
            source="rule",
            confidence=0.0,
            latency_ms=int((time.perf_counter() - started) * 1000),
            fallback_reason="rule_no_match",
            trace=trace,
        )

    # Strong rule signals short-circuit every model call.
    if selected_mode in {"hybrid", "llm"} and rule_result is not None and rule_result.confidence >= 0.9:
        return _finalize(rule_result, started, trace, None)

    if selected_mode in {"hybrid", "jev"}:
        api_key = (settings.JEV_API_KEY if jev_api_key is None else jev_api_key) or ""
        if api_key.strip():
            try:
                jev_result = await call_jev(message, history, client=jev_client, api_key=api_key)
            except Exception as exc:  # timeout, HTTP error, invalid payload
                logger.warning("Jev decision failed, falling back: %s", exc)
                trace.append({"method": "jev", "status": "error", "error": type(exc).__name__, "detail": str(exc)[:200]})
                fallback_reason = f"jev_error:{type(exc).__name__}"
            else:
                trace.extend(jev_result.trace)
                human_prob = jev_result.to_human
                if jev_result.intent == "human" or (
                    human_prob is not None and human_prob >= settings.JEV_HUMAN_THRESHOLD
                ):
                    jev_result.intent = "human"
                    trace.append({"stage": "human_threshold", "to_human": human_prob, "threshold": settings.JEV_HUMAN_THRESHOLD})
                    return _finalize(jev_result, started, trace, None)
                if jev_result.confidence >= settings.JEV_CONFIDENCE_THRESHOLD:
                    return _finalize(jev_result, started, trace, None)
                trace.append({
                    "method": "jev",
                    "status": "low_confidence",
                    "confidence": jev_result.confidence,
                    "threshold": settings.JEV_CONFIDENCE_THRESHOLD,
                })
                fallback_reason = f"jev_low_confidence:{jev_result.confidence:.2f}"
        else:
            trace.append({"method": "jev", "status": "skipped", "reason": "JEV_API_KEY not configured"})

    if selected_mode in {"hybrid", "jev", "llm"}:
        try:
            llm_intent = await asyncio.wait_for(
                llm_client.classify_intent([
                    {
                        "role": "system",
                        "content": (
                            "判断用户消息属于以下四类中的哪一类，只返回一个英文词："
                            "knowledge（商品或售后政策咨询）、order（查询订单或物流）、"
                            "chitchat（问候闲聊）、human（要求人工客服或投诉升级）。"
                        ),
                    },
                    {"role": "user", "content": message},
                ]),
                timeout=settings.JEV_TIMEOUT_SECONDS * 4,
            )
        except Exception as exc:
            logger.warning("LLM intent classification failed, falling back: %s", exc)
            trace.append({"method": "llm", "status": "error", "error": type(exc).__name__, "detail": str(exc)[:200]})
            fallback_reason = fallback_reason or f"llm_error:{type(exc).__name__}"
        else:
            if llm_intent in VALID_INTENTS:
                trace.append({"method": "llm", "intent": llm_intent})
                return DecisionResult(
                    intent=llm_intent,
                    source="llm",
                    confidence=0.0,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    fallback_reason=fallback_reason,
                    trace=trace,
                )
            trace.append({"method": "llm", "status": "invalid", "raw": str(llm_intent)[:80]})
            fallback_reason = fallback_reason or "llm_invalid"

    # Fallback 3: keyword rules.
    if rule_result is not None:
        trace.extend(rule_result.trace)
        fallback_reason = fallback_reason or "rule_fallback"
        return DecisionResult(
            intent=rule_result.intent,
            source="rule_fallback",
            confidence=rule_result.confidence,
            latency_ms=int((time.perf_counter() - started) * 1000),
            fallback_reason=fallback_reason,
            trace=trace,
        )

    # Fallback 4: no method can decide confidently -> hand off to a human.
    trace.append({"method": "fallback", "reason": "all_classifiers_uncertain"})
    return DecisionResult(
        intent="human",
        source="fallback",
        confidence=0.0,
        latency_ms=int((time.perf_counter() - started) * 1000),
        fallback_reason=fallback_reason or "uncertain_default_human",
        trace=trace,
    )