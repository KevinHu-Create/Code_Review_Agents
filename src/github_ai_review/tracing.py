"""Run trace and metrics helpers for review workflows."""

from __future__ import annotations

import time
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Lock
from typing import Any, Iterator


class ReviewRunTrace:
    """Thread-safe event recorder for one review run."""

    def __init__(
        self,
        *,
        run_id: str,
        metadata: dict[str, Any] | None = None,
        input_cost_per_1m: float = 0.0,
        output_cost_per_1m: float = 0.0,
    ) -> None:
        self.run_id = run_id
        self.metadata = dict(metadata or {})
        self.input_cost_per_1m = max(float(input_cost_per_1m or 0.0), 0.0)
        self.output_cost_per_1m = max(float(output_cost_per_1m or 0.0), 0.0)
        self.started_at = _now_iso()
        self._started_perf = time.perf_counter()
        self.ended_at: str | None = None
        self.status = "running"
        self.events: list[dict[str, Any]] = []
        self._lock = Lock()

    def update_metadata(self, metadata: dict[str, Any]) -> None:
        with self._lock:
            self.metadata.update(metadata)

    @contextmanager
    def span(
        self,
        *,
        category: str,
        name: str,
        metadata: dict[str, Any] | None = None,
    ) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        except Exception as exc:
            self.record_event(
                category=category,
                name=name,
                status="error",
                latency_ms=_elapsed_ms(started),
                metadata=metadata,
                error={"type": type(exc).__name__, "message": str(exc)},
            )
            raise
        else:
            self.record_event(
                category=category,
                name=name,
                status="success",
                latency_ms=_elapsed_ms(started),
                metadata=metadata,
            )

    def record_event(
        self,
        *,
        category: str,
        name: str,
        status: str,
        latency_ms: int,
        metadata: dict[str, Any] | None = None,
        usage: dict[str, int] | None = None,
        estimated_cost_usd: float = 0.0,
        error: dict[str, Any] | None = None,
    ) -> None:
        event = {
            "timestamp": _now_iso(),
            "category": category,
            "name": name,
            "status": status,
            "latency_ms": max(int(latency_ms), 0),
            "metadata": metadata or {},
        }
        if usage:
            event["usage"] = usage
        if estimated_cost_usd:
            event["estimated_cost_usd"] = round(float(estimated_cost_usd), 8)
        if error:
            event["error"] = error
        with self._lock:
            self.events.append(event)

    def aggregate(self) -> dict[str, Any]:
        with self._lock:
            events = list(self.events)

        llm_events = [event for event in events if event.get("category") == "llm"]
        github_events = [event for event in events if event.get("category") == "github"]
        http_events = [event for event in events if event.get("category") == "provider_http"
                       and (event.get("metadata") or {}).get("dispatched")]
        total_input_tokens = sum(int((event.get("usage") or {}).get("input_tokens") or 0) for event in llm_events)
        total_output_tokens = sum(int((event.get("usage") or {}).get("output_tokens") or 0) for event in llm_events)
        total_tokens = sum(int((event.get("usage") or {}).get("total_tokens") or 0) for event in llm_events)
        if total_tokens == 0:
            total_tokens = total_input_tokens + total_output_tokens

        return {
            "event_count": len(events),
            "node_latency_ms": _sum_latency(events, "node"),
            "github_latency_ms": _sum_latency(events, "github"),
            "llm_latency_ms": _sum_latency(events, "llm"),
            # HTTP-only counters exclude replay/reconcile-without-I/O and do
            # not double count the LLM token/cost measurements below.
            "provider_http_call_count": len(http_events),
            "provider_http_429_count": sum((e.get("metadata") or {}).get("http_status_code") == 429 for e in http_events),
            "provider_http_error_count": sum(e.get("status") == "error" for e in http_events),
            "provider_http_latency_ms": sum(e["latency_ms"] for e in http_events),
            "provider_queue_wait_ms": round(sum(((e.get("metadata") or {}).get("admission") or {}).get("queue_wait_ms", 0)
                                               for e in http_events), 3),
            "github_call_count": len(github_events),
            "llm_call_count": len(llm_events),
            "llm_error_count": sum(1 for event in llm_events if event.get("status") != "success"),
            "github_error_count": sum(1 for event in github_events if event.get("status") != "success"),
            "input_tokens": total_input_tokens,
            "output_tokens": total_output_tokens,
            "total_tokens": total_tokens,
            "estimated_cost_usd": round(sum(float(event.get("estimated_cost_usd") or 0.0) for event in llm_events), 8),
        }

    def finish(self, *, status: str, metrics: dict[str, Any] | None = None) -> dict[str, Any]:
        self.ended_at = _now_iso()
        self.status = status
        return self.to_dict(metrics=metrics)

    def to_dict(self, *, metrics: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            events = list(self.events)
            metadata = dict(self.metadata)
        ended_at = self.ended_at or _now_iso()
        aggregate = self.aggregate()
        return {
            "run_id": self.run_id,
            "status": self.status,
            "started_at": self.started_at,
            "ended_at": ended_at,
            "total_latency_ms": _elapsed_ms(self._started_perf),
            "metadata": metadata,
            "metrics": metrics or {},
            "aggregate": aggregate,
            "events": events,
        }

    def estimate_llm_cost(self, *, input_tokens: int, output_tokens: int) -> float:
        input_cost = (max(input_tokens, 0) / 1_000_000) * self.input_cost_per_1m
        output_cost = (max(output_tokens, 0) / 1_000_000) * self.output_cost_per_1m
        return input_cost + output_cost


def extract_usage(response: Any) -> dict[str, int]:
    """Normalize Responses and Chat Completions token usage."""
    usage = response.get("usage") if isinstance(response, dict) else getattr(response, "usage", None)
    if usage is None:
        return {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    if hasattr(usage, "model_dump"):
        raw = usage.model_dump()
    elif isinstance(usage, dict):
        raw = usage
    else:
        raw = {
            "input_tokens": getattr(usage, "input_tokens", 0),
            "output_tokens": getattr(usage, "output_tokens", 0),
            "total_tokens": getattr(usage, "total_tokens", 0),
            "prompt_tokens": getattr(usage, "prompt_tokens", 0),
            "completion_tokens": getattr(usage, "completion_tokens", 0),
        }
    input_tokens = int(raw.get("input_tokens") or raw.get("prompt_tokens") or 0)
    output_tokens = int(raw.get("output_tokens") or raw.get("completion_tokens") or 0)
    total_tokens = int(raw.get("total_tokens") or input_tokens + output_tokens)
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
    }


def _sum_latency(events: list[dict[str, Any]], category: str) -> int:
    return sum(int(event.get("latency_ms") or 0) for event in events if event.get("category") == category)


def _elapsed_ms(started_perf: float) -> int:
    return int(round((time.perf_counter() - started_perf) * 1000))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
