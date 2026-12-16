"""Benchmark rule / Jev / ordinary-LLM intent routing on the labeled dataset."""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.config import settings  # noqa: E402
from app.services import decision_service  # noqa: E402
from app.services.llm_client import _client  # noqa: E402

LABELS = ("knowledge", "order", "chitchat", "human")
LLM_SYSTEM_PROMPT = (
    "判断用户消息属于以下四类中的哪一类，只返回一个英文词："
    "knowledge（商品或售后政策咨询）、order（查询订单或物流）、"
    "chitchat（问候闲聊）、human（要求人工客服或投诉升级）。"
)


def load_dataset(path: Path, limit: int) -> list[dict[str, str]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    items = [{"text": str(row["text"]), "label": str(row["label"])} for row in data]
    for row in items:
        if row["label"] not in LABELS:
            raise ValueError(f"Unknown label {row['label']!r} in dataset")
    return items[:limit] if limit and limit > 0 else items


def summarize(method: str, items: list[dict[str, str]], details: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(details)
    correct = sum(1 for row in details if row["pred"] == row["label"])
    latencies = sorted(row["latency_ms"] for row in details)
    p95 = latencies[min(len(latencies) - 1, int(round(0.95 * (len(latencies) - 1))))] if latencies else 0
    per_class: dict[str, dict[str, float]] = {}
    f1_values: list[float] = []
    for label in LABELS:
        tp = sum(1 for row in details if row["label"] == label and row["pred"] == label)
        fp = sum(1 for row in details if row["label"] != label and row["pred"] == label)
        fn = sum(1 for row in details if row["label"] == label and row["pred"] != label)
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        recall = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
        f1_values.append(f1)
        per_class[label] = {
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "f1": round(f1, 4),
            "support": sum(1 for row in details if row["label"] == label),
        }
    total_cost_usd = sum(float(row.get("cost_usd", 0.0)) for row in details)
    total_tokens = sum(int(row.get("input_tokens", 0)) for row in details)
    errors = sum(1 for row in details if row["pred"] in {"error", "invalid", "uncertain"})
    confusion = Counter(f"{row['label']}->{row['pred']}" for row in details if row["pred"] != row["label"])
    return {
        "method": method,
        "samples": total,
        "accuracy": round(correct / total, 4) if total else 0.0,
        "macro_f1": round(sum(f1_values) / len(f1_values), 4) if f1_values else 0.0,
        "avg_latency_ms": round(statistics.mean(latencies), 1) if latencies else 0.0,
        "p95_latency_ms": p95,
        "total_input_tokens": total_tokens,
        "total_cost_usd": round(total_cost_usd, 6),
        "avg_cost_usd": round(total_cost_usd / total, 8) if total else 0.0,
        "unresolved_or_error": errors,
        "per_class": per_class,
        "errors": dict(sorted(confusion.items())),
        "details": details,
    }


async def eval_rule(items: list[dict[str, str]], concurrency: int) -> dict[str, Any]:
    details: list[dict[str, Any]] = []
    for row in items:
        started = time.perf_counter()
        result = decision_service.classify_by_rule(row["text"])
        latency_ms = int((time.perf_counter() - started) * 1000)
        if result is None:
            pred, confidence, trace_note = "uncertain", 0.0, "no_keyword_match"
        else:
            pred, confidence, trace_note = result.intent, result.confidence, result.trace[0].get("signal", "rule")
        details.append({
            "text": row["text"],
            "label": row["label"],
            "pred": pred,
            "confidence": round(confidence, 4),
            "latency_ms": latency_ms,
            "input_tokens": 0,
            "cost_usd": 0.0,
            "note": trace_note,
        })
    return summarize("rule", items, details)


async def eval_jev(items: list[dict[str, str]], concurrency: int, api_key: str) -> dict[str, Any]:
    semaphore = asyncio.Semaphore(max(1, concurrency))
    details: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=settings.JEV_TIMEOUT_SECONDS) as client:
        async def one(row: dict[str, str]) -> dict[str, Any]:
            async with semaphore:
                started = time.perf_counter()
                try:
                    result = await decision_service.call_jev(row["text"], client=client, api_key=api_key)
                except Exception as exc:
                    return {
                        "text": row["text"],
                        "label": row["label"],
                        "pred": "error",
                        "confidence": 0.0,
                        "latency_ms": int((time.perf_counter() - started) * 1000),
                        "input_tokens": 0,
                        "cost_usd": 0.0,
                        "note": f"{type(exc).__name__}: {str(exc)[:120]}",
                    }
                pred = result.intent
                if result.to_human is not None and result.to_human >= settings.JEV_HUMAN_THRESHOLD:
                    pred = "human"
                trace = result.trace[0] if result.trace else {}
                return {
                    "text": row["text"],
                    "label": row["label"],
                    "pred": pred,
                    "confidence": round(result.confidence, 4),
                    "to_human": result.to_human,
                    "latency_ms": result.latency_ms,
                    "input_tokens": int(trace.get("input_tokens", 0)),
                    "cost_usd": float(result.cost_usd),
                    "note": trace.get("model", settings.JEV_MODEL),
                }
        details = await asyncio.gather(*(one(row) for row in items))
    return summarize("jev", items, list(details))


async def eval_llm(items: list[dict[str, str]], concurrency: int, input_price: float, output_price: float) -> dict[str, Any]:
    semaphore = asyncio.Semaphore(max(1, concurrency))
    client = _client(settings.LLM_API_KEY, settings.LLM_BASE_URL, 30.0)

    def sync_call(text: str) -> Any:
        return client.chat.completions.create(
            model=settings.LLM_MODEL,
            messages=[
                {"role": "system", "content": LLM_SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
            stream=False,
            max_tokens=16,
            extra_body={"thinking": {"type": "disabled"}},
        )

    async def one(row: dict[str, str]) -> dict[str, Any]:
        async with semaphore:
            started = time.perf_counter()
            try:
                response = await asyncio.wait_for(asyncio.to_thread(sync_call, row["text"]), timeout=30)
            except Exception as exc:
                return {
                    "text": row["text"],
                    "label": row["label"],
                    "pred": "error",
                    "confidence": 0.0,
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": 0.0,
                    "note": f"{type(exc).__name__}: {str(exc)[:120]}",
                }
            latency_ms = int((time.perf_counter() - started) * 1000)
            content = (response.choices[0].message.content or "").strip().lower()
            pred = content if content in LABELS else "invalid"
            usage = response.usage
            prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
            completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
            cost_cny = prompt_tokens / 1_000_000 * input_price + completion_tokens / 1_000_000 * output_price
            return {
                "text": row["text"],
                "label": row["label"],
                "pred": pred,
                "confidence": 0.0,
                "latency_ms": latency_ms,
                "input_tokens": prompt_tokens,
                "output_tokens": completion_tokens,
                "cost_usd": cost_cny / 7.2,
                "note": f"raw={content[:20]!r}",
            }

    details = list(await asyncio.gather(*(one(row) for row in items)))
    summary = summarize("llm", items, details)
    total_prompt = sum(row.get("input_tokens", 0) for row in details)
    total_completion = sum(row.get("output_tokens", 0) for row in details)
    summary["total_output_tokens"] = total_completion
    summary["total_cost_cny"] = round(
        total_prompt / 1_000_000 * input_price + total_completion / 1_000_000 * output_price, 6
    )
    return summary


def print_report(results: list[dict[str, Any]]) -> None:
    print(f"dataset={len(results[0]['details'])} samples")
    header = f"{'method':<6} {'acc':>6} {'macroF1':>8} {'avg_ms':>8} {'p95_ms':>8} {'tokens':>8} {'total_usd':>10} {'err/unc':>8}"
    print(header)
    for result in results:
        print(
            f"{result['method']:<6} {result['accuracy']:>6.3f} {result['macro_f1']:>8.3f} "
            f"{result['avg_latency_ms']:>8.1f} {result['p95_latency_ms']:>8.1f} "
            f"{result['total_input_tokens']:>8} {result['total_cost_usd']:>10.6f} {result['unresolved_or_error']:>8}"
        )
    for result in results:
        print(f"\n[{result['method']}] per-class:")
        for label, stats in result["per_class"].items():
            print(
                f"  {label:<9} P={stats['precision']:.3f} R={stats['recall']:.3f} "
                f"F1={stats['f1']:.3f} support={stats['support']}"
            )
        if result["errors"]:
            print(f"  errors: {result['errors']}")


async def main_async(args: argparse.Namespace) -> int:
    dataset_path = Path(args.dataset) if args.dataset else ROOT / "scripts" / "jev_eval_dataset.json"
    items = load_dataset(dataset_path, args.limit)
    methods = [item.strip().lower() for item in args.methods.split(",") if item.strip()]
    results: list[dict[str, Any]] = []

    if "rule" in methods:
        results.append(await eval_rule(items, args.concurrency))

    if "jev" in methods:
        api_key = (args.jev_api_key or settings.JEV_API_KEY or "").strip()
        if not api_key:
            print("Jev skipped: JEV_API_KEY is not configured (set it in backend/.env or pass --jev-api-key).")
        else:
            results.append(await eval_jev(items, args.concurrency, api_key))

    if "llm" in methods:
        if not (settings.LLM_API_KEY or "").strip():
            print("LLM skipped: LLM_API_KEY is not configured.")
        else:
            results.append(await eval_llm(items, args.concurrency, args.llm_input_price, args.llm_output_price))

    if not results:
        print("No method produced results.")
        return 1
    print_report(results)
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps({
            "config": {
                "dataset": str(dataset_path),
                "samples": len(items),
                "jev_model": settings.JEV_MODEL,
                "llm_model": settings.LLM_MODEL,
                "llm_input_price_cny_per_m": args.llm_input_price,
                "llm_output_price_cny_per_m": args.llm_output_price,
                "jev_input_price_usd_per_m": settings.JEV_INPUT_PRICE_PER_M_USD,
            },
            "results": results,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\njson saved to {output_path}")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Benchmark rule / Jev / LLM intent classifiers")
    parser.add_argument("--dataset", default="")
    parser.add_argument("--methods", default="rule,jev,llm")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--jev-api-key", default="")
    parser.add_argument("--llm-input-price", type=float, default=2.0, help="CNY per 1M LLM input tokens (peak cache-miss default)")
    parser.add_argument("--llm-output-price", type=float, default=8.0, help="CNY per 1M LLM output tokens (peak default)")
    parser.add_argument("--output", default="")
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async(parse_args())))