"""Process-wide provider admission and safe, structured HTTP diagnostics.

No hidden HTTP retries: the controller owns retry attempts. Every actual POST
and polling GET uses the same account/endpoint gate; cached results do not.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import logging
import math
import random
import re
import threading
import time
import uuid
from typing import Any, Callable

from github_ai_review.admission import admission_wait, check_cancelled

LOGGER = logging.getLogger(__name__)
SAFE_HEADERS = {
    "retry-after", "retry-after-ms", "date", "content-type",
    "x-request-id", "request-id", "nvcf-reqid", "x-correlation-id", "traceparent",
    "x-ratelimit-limit-requests", "x-ratelimit-limit-tokens",
    "x-ratelimit-remaining-requests", "x-ratelimit-remaining-tokens",
    "x-ratelimit-reset-requests", "x-ratelimit-reset-tokens",
    "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset",
    "ratelimit-limit", "ratelimit-remaining", "ratelimit-reset",
}


def safe_text(value: Any, secret: str = "", limit: int = 256) -> str:
    text = str(value)
    if secret:
        text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"(?i)(?:bearer\s+\S+|(?:nvapi-|sk-)[a-z0-9_-]+)", "[REDACTED]", text)
    return text.replace("\r", " ").replace("\n", " ")[:limit]


def response_headers(response: Any, secret: str = "") -> dict[str, str]:
    headers = getattr(response, "headers", {}) or {}
    return {str(k).lower(): safe_text(v, secret) for k, v in headers.items()
            if str(k).lower() in SAFE_HEADERS or re.fullmatch(
                r"(?:x-)?ratelimit-(?:limit|remaining|reset)(?:-[a-z0-9-]+)?", str(k).lower())}


def _positive(value: Any) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _duration(value: str) -> float | None:
    # OpenAI reset headers are durations, not epoch timestamps.
    if re.fullmatch(r"(?:\d+(?:\.\d+)?(?:ms|s|m|h))+", value):
        seconds = sum(float(n) * {"ms": .001, "s": 1, "m": 60, "h": 3600}[u]
                      for n, u in re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", value))
        return seconds if math.isfinite(seconds) else None
    return _positive(value)


def retry_delay(headers: dict[str, str], now: float) -> tuple[float | None, str | None]:
    hints: list[tuple[float, str]] = []
    for header, scale in (("retry-after-ms", .001), ("retry-after", 1)):
        value = headers.get(header)
        seconds = _positive(value)
        if seconds is None and value and header == "retry-after":
            try:
                date = parsedate_to_datetime(value)
                server_now = now
                if headers.get("date"):
                    try:
                        server_now = parsedate_to_datetime(headers["date"]).timestamp()
                    except (TypeError, ValueError, OverflowError):
                        pass
                seconds = max(0.0, date.timestamp() - server_now)
            except (TypeError, ValueError, OverflowError):
                pass
        if seconds is not None:
            hints.append((seconds * scale, header))
    for resource in ("requests", "tokens"):
        key = f"x-ratelimit-reset-{resource}"
        if _positive(headers.get(f"x-ratelimit-remaining-{resource}")) == 0:
            seconds = _duration(headers.get(key, ""))
            if seconds is not None:
                hints.append((seconds, key))
    # Ambiguous vendor X-RateLimit-Reset is logged, never guessed as epoch vs
    # seconds. RateLimit-Reset is delta seconds (when remaining is exhausted).
    if _positive(headers.get("ratelimit-remaining")) == 0:
        seconds = _positive(headers.get("ratelimit-reset"))
        if seconds is not None:
            hints.append((seconds, "ratelimit-reset"))
    return max(hints) if hints else (None, None)


class ProviderGate:
    """FIFO provider pacing and shared backoff; zero disables an optional cap."""

    def __init__(self, *, max_concurrency: int = 0, requests_per_minute: float = 0,
                 backoff_base_seconds: float = 2, backoff_max_seconds: float = 60,
                 clock=time.monotonic, wall_clock=time.time, uniform=random.uniform):
        if type(max_concurrency) is not int or max_concurrency < 0:
            raise ValueError("Provider concurrency must be a nonnegative integer (0 = uncapped)")
        if not math.isfinite(requests_per_minute) or requests_per_minute < 0:
            raise ValueError("Provider request rate must be finite and nonnegative (0 = unset)")
        for value in (backoff_base_seconds, backoff_max_seconds):
            if not math.isfinite(value) or value <= 0:
                raise ValueError("Provider pacing/backoff must be finite and positive")
        if backoff_max_seconds < backoff_base_seconds:
            raise ValueError("Provider backoff maximum must be >= base")
        self.config = {"max_concurrency": max_concurrency,
                       "requests_per_minute": requests_per_minute,
                       "backoff_base_seconds": backoff_base_seconds,
                       "backoff_max_seconds": backoff_max_seconds}
        self._clock, self._wall, self._uniform = clock, wall_clock, uniform
        self._condition = threading.Condition()
        self._queue: deque[object] = deque()
        self._active = 0
        self._limit = max_concurrency or None
        self._base_interval = 60 / requests_per_minute if requests_per_minute else 0.0
        if not math.isfinite(self._base_interval):
            raise ValueError("Provider request interval is too large")
        self._interval = self._base_interval
        self._next_start = self._cooldown = 0.0
        self._cooldown_source: str | None = None
        self._strikes = self._successes = self._generation = 0

    @property
    def effective_requests_per_minute(self) -> float | None:
        return 60 / self._interval if self._interval else None

    def acquire(self, *, context: dict[str, Any] | None = None) -> dict[str, Any]:
        started, ticket = self._clock(), object()
        reported_wait = False
        with admission_wait(), self._condition:
            self._queue.append(ticket)
            try:
                while True:
                    check_cancelled()
                    now = self._clock()
                    delay = max(self._cooldown, self._next_start) - now
                    available = self._limit is None or self._active < self._limit
                    if self._queue[0] is ticket and available and delay <= 0:
                        self._queue.popleft()
                        self._active += 1
                        self._next_start = now + self._interval  # Never accumulate burst credits.
                        self._condition.notify_all()
                        return {"queue_wait_ms": round((now - started) * 1000, 3),
                                "in_flight_at_dispatch": self._active,
                                "effective_concurrency": self._limit,
                                "effective_requests_per_minute": self.effective_requests_per_minute,
                                "generation": self._generation}
                    if not reported_wait:
                        LOGGER.info("provider_admission_wait %s", json.dumps({**(context or {}),
                            "queue_depth": len(self._queue), "in_flight": self._active,
                            "effective_concurrency": self._limit,
                            "cooldown_remaining_seconds": max(0.0, self._cooldown - now),
                            "cooldown_source": self._cooldown_source,
                            "effective_requests_per_minute": self.effective_requests_per_minute}))
                        reported_wait = True
                    self._condition.wait(timeout=min(.25, delay) if delay > 0 else .25)
            except BaseException:
                self._queue.remove(ticket)
                self._condition.notify_all()
                raise

    def finish(self, status: int | None, headers: dict[str, str], generation: int) -> dict[str, Any]:
        with self._condition:
            now = self._clock()
            seconds, source = retry_delay(headers, self._wall())
            transient = status in {408, 429, 500, 502, 503, 504} or status is None
            if transient:
                self._strikes = min(self._strikes + 1, 20)
                self._successes = 0
                self._generation += 1
                ceiling = min(self.config["backoff_max_seconds"],
                              self.config["backoff_base_seconds"] * 2 ** (self._strikes - 1))
                fallback = self._uniform(ceiling / 2, ceiling)
                delay = max(fallback, seconds or 0)
                if seconds is None or fallback > seconds:
                    source = "exponential_jitter"
                if now + delay >= self._cooldown:
                    self._cooldown, self._cooldown_source = now + delay, source
                if status == 429:
                    if self._limit is not None:
                        self._limit = max(1, self._limit // 2)
                    self._interval = min(max(60.0, self._base_interval), self._interval * 2)
            else:
                if seconds is not None and (status == 202 or any(
                        _positive(headers.get(key)) == 0 for key in (
                            "ratelimit-remaining", "x-ratelimit-remaining-requests",
                            "x-ratelimit-remaining-tokens"))):
                    if now + seconds >= self._cooldown:
                        self._cooldown, self._cooldown_source = now + seconds, source
                # A success dispatched BEFORE a throttle cannot undo that throttle.
                if status is not None and 200 <= status < 300 and generation == self._generation:
                    self._successes += 1
                    if self._successes >= 10:
                        self._successes = self._strikes = 0
                        if self._limit is not None:
                            self._limit = min(self.config["max_concurrency"], self._limit + 1)
                        self._interval = max(self._base_interval, self._interval / 2)
            self._active -= 1
            self._condition.notify_all()
            return {"cooldown_seconds": round(max(0.0, self._cooldown - now), 3),
                    "backoff_source": self._cooldown_source if self._cooldown > now else None,
                    "server_retry_after_seconds": seconds,
                    "effective_concurrency": self._limit,
                    "effective_requests_per_minute": self.effective_requests_per_minute,
                    "throttle_generation": self._generation}


_GATES: dict[tuple[str, str, str], ProviderGate] = {}
_GATES_LOCK = threading.Lock()


def shared_gate(provider: str, endpoint: str, api_key: str, **config) -> ProviderGate:
    # Conservative account-wide quota scope: different models share one gate.
    # This registry is process-local, NOT a distributed quota service.
    scope = (provider, endpoint.rstrip("/"), hashlib.sha256(api_key.encode()).hexdigest())
    with _GATES_LOCK:
        if scope not in _GATES:
            _GATES[scope] = ProviderGate(**config)
        gate = _GATES[scope]
        if any(gate.config[k] != v for k, v in config.items()):
            raise ValueError("Conflicting admission settings for the same provider account/endpoint")
        return gate


def safe_provider_error(exc: Exception) -> dict[str, Any]:
    diagnostics = getattr(exc, "provider_diagnostics", None)
    if diagnostics is not None:
        return {"type": type(exc).__name__, "message": "Provider HTTP operation failed; see provider_http",
                "status_code": getattr(exc, "status_code", None), "provider_http": diagnostics}
    return {"type": type(exc).__name__, "message": str(exc)}


class ProviderTransport:
    def __init__(self, gate: ProviderGate, *, provider: str, model: str, secret: str,
                 emit: Callable[[dict[str, Any]], None] | None = None,
                 context: dict[str, Any] | None = None):
        self.gate, self.provider, self.model, self.secret, self.emit = gate, provider, model, secret, emit
        self.context = context or {}

    def call(self, operation: str, send: Callable[[], Any], metadata: dict[str, Any], *,
             body: dict[str, Any] | None = None, local_attempt_id: str | None = None):
        detail = {"provider": self.provider, "model": self.model, "operation": operation,
                  **self.context,
                  "http_method": "POST" if operation.endswith("create") else "GET",
                  "local_attempt_id": local_attempt_id or uuid.uuid4().hex,
                  "dispatched": False}
        if body is not None:
            encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            detail.update(request_digest=hashlib.sha256(encoded).hexdigest(),
                          request_json_bytes=len(encoded),
                          request_message_chars=sum(len(str(m.get("content", ""))) for m in body.get("messages", [])),
                          requested_max_output_tokens=body.get("max_tokens", body.get("max_output_tokens")))
            if isinstance(body.get("messages"), list):
                # Character counts, not token attribution. Never expose content.
                parts = {"initial_messages": 0, "tool_results": 0,
                         "assistant_content": 0, "assistant_reasoning": 0,
                         "assistant_tool_calls": 0, "tool_schemas": 0}
                for index, message in enumerate(body["messages"]):
                    content = message.get("content") or ""
                    if index < 2:
                        parts["initial_messages"] += len(content)
                    elif message.get("role") == "tool":
                        parts["tool_results"] += len(content)
                    else:
                        parts["assistant_content"] += len(content)
                        parts["assistant_reasoning"] += len(message.get("reasoning_content") or "")
                        parts["assistant_tool_calls"] += len(json.dumps(
                            message.get("tool_calls") or [], ensure_ascii=False, separators=(",", ":")))
                parts["tool_schemas"] = len(json.dumps(body.get("tools") or [],
                    ensure_ascii=False, separators=(",", ":")))
                detail["request_component_chars"] = parts
                detail["request_message_count"] = len(body["messages"])
        admission = self.gate.acquire(context=detail)
        started = time.monotonic()
        detail.update(started_at=datetime.now(timezone.utc).isoformat(),
                      admission={k: v for k, v in admission.items() if k != "generation"})
        response, error = None, None
        try:
            check_cancelled()
            detail["dispatched"] = True
            response = send()
            return response
        except BaseException as exc:
            error = exc
            response = getattr(exc, "response", None)
            raise
        finally:
            status = getattr(response, "status_code", None)
            headers = response_headers(response, self.secret)
            decision = self.gate.finish(status, headers, admission["generation"])
            detail.update(http_status_code=status, response_headers=headers,
                          provider_request_id=headers.get("x-request-id") or headers.get("nvcf-reqid") or headers.get("request-id"),
                          http_latency_ms=round((time.monotonic() - started) * 1000, 3),
                          retry_decision=decision, error_type=type(error).__name__ if error else None)
            if error is not None:
                raw_body = getattr(error, "body", None)
                if isinstance(raw_body, dict):
                    fields = raw_body.get("error", raw_body)
                    if isinstance(fields, dict):
                        # Codes/types only; free-form bodies can echo keys, input or reasoning.
                        detail["provider_error"] = {k: safe_text(v, self.secret, 128)
                            for k in ("code", "type") if isinstance((v := fields.get(k)), (str, int))
                            and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", str(v))}
                error.provider_diagnostics = detail
            metadata.update(http_status_code=status, provider_http=detail)
            LOGGER.info("provider_http %s", json.dumps(detail, ensure_ascii=False))
            if self.emit is not None:
                self.emit(detail)
