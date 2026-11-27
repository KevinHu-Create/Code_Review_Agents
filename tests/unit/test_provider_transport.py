"""Deterministic policy checks plus bounded, offline concurrent wire simulations."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import format_datetime
import json
import threading
import time

import httpx
from openai import OpenAI, APIStatusError
import pytest

from github_ai_review.admission import ATTEMPT_CLOCKS, AttemptClock, AdmissionCancelled
from github_ai_review.provider_transport import (
    ProviderGate, ProviderTransport, retry_delay, shared_gate, safe_provider_error,
)
from github_ai_review.thread_pool import ThreadPoolTask, run_thread_pool_tasks


@pytest.mark.parametrize("headers,expected", [
    ({"retry-after": "120"}, (120, "retry-after")),
    ({"retry-after-ms": "2500"}, (2.5, "retry-after-ms")),
    ({"retry-after": "NaN"}, (None, None)),
    ({"retry-after": "-1"}, (None, None)),
    ({"retry-after": "inf"}, (None, None)),
    ({"retry-after": "bad"}, (None, None)),
    ({"x-ratelimit-remaining-tokens": "0", "x-ratelimit-reset-tokens": "1m2s"}, (62, "x-ratelimit-reset-tokens")),
    ({"x-ratelimit-remaining-requests": "1", "x-ratelimit-reset-requests": "3s"}, (None, None)),
    ({"x-ratelimit-reset": "1760000000"}, (None, None)),
    ({"ratelimit-remaining": "0", "ratelimit-reset": "15"}, (15, "ratelimit-reset")),
])
def test_retry_hints(headers, expected):
    assert retry_delay(headers, 0) == expected


def test_retry_after_http_date():
    now = 1700000000
    header = format_datetime(datetime.fromtimestamp(now + 90, timezone.utc), usegmt=True)
    assert retry_delay({"retry-after": header}, now) == (90, "retry-after")


def test_throttle_is_shared_adaptive_and_not_undone_by_old_success():
    now = [100.0]
    gate = ProviderGate(max_concurrency=4, requests_per_minute=60,
                        clock=lambda: now[0], uniform=lambda low, high: high)
    a = gate.acquire()
    now[0] += 1
    b = gate.acquire()
    decision = gate.finish(429, {"retry-after": "120"}, a["generation"])
    assert decision["cooldown_seconds"] == 120  # Not clipped to fallback cap of 60.
    assert decision["effective_concurrency"] == 2
    assert decision["effective_requests_per_minute"] == 30
    assert decision["backoff_source"] == "retry-after"
    gate.finish(200, {}, b["generation"])
    assert gate._successes == 0 and gate._limit == 2
    now[0] += 120
    for _ in range(10):
        a = gate.acquire()
        gate.finish(200, {}, a["generation"])
        now[0] += 2
    assert gate._limit == 3 and gate._interval == 1


def test_no_header_uses_increasing_jitter_and_never_accumulates_burst_credit():
    now = [100.0]
    gate = ProviderGate(clock=lambda: now[0], uniform=lambda low, high: high)
    for expected in (2, 4, 8, 16, 32, 60, 60):
        a = gate.acquire()
        result = gate.finish(429, {}, a["generation"])
        assert result["cooldown_seconds"] == expected
        assert result["backoff_source"] == "exponential_jitter"
        now[0] += 600
    assert gate._next_start <= now[0]
    a = gate.acquire()
    assert gate._next_start == now[0] + gate._interval
    gate.finish(200, {}, a["generation"])


def test_account_registry_shares_gate_and_rejects_inconsistent_policy():
    a = shared_gate("test-provider", "https://offline.invalid/v1", "key-a", max_concurrency=3)
    assert shared_gate("test-provider", "https://offline.invalid/v1/", "key-a", max_concurrency=3) is a
    assert shared_gate("test-provider", "https://offline.invalid/v1", "key-b") is not a
    with pytest.raises(ValueError, match="Conflicting"):
        shared_gate("test-provider", "https://offline.invalid/v1", "key-a", max_concurrency=4)


def test_quota_is_40_starts_per_minute_not_two_in_flight_and_recovers_after_429():
    now = [100.0]
    gate = ProviderGate(requests_per_minute=40, clock=lambda: now[0],
                        uniform=lambda low, high: high)
    admissions, starts = [], []
    for _ in range(41):
        admissions.append(gate.acquire())
        starts.append(now[0])
        now[0] += 1.5
    assert gate._active == 41  # None had to finish before a new request started.
    assert starts[39] - starts[0] == 58.5
    assert starts[40] - starts[0] == 60
    assert all(a["effective_concurrency"] is None for a in admissions)
    assert all(a["effective_requests_per_minute"] == 40 for a in admissions)
    decision = gate.finish(429, {"retry-after": "120"}, admissions[0]["generation"])
    assert decision["cooldown_seconds"] == 120
    assert decision["effective_concurrency"] is None
    assert decision["effective_requests_per_minute"] == 20
    for admission in admissions[1:]:
        gate.finish(200, {}, admission["generation"])
    assert gate.effective_requests_per_minute == 20
    now[0] += 120
    for _ in range(10):
        admission = gate.acquire()
        decision = gate.finish(200, {}, admission["generation"])
        now[0] += 3
    assert decision["effective_requests_per_minute"] == 40
    assert decision["effective_concurrency"] is None


def test_unset_quota_adds_no_artificial_pacing_but_still_backs_off():
    now = [100.0]
    gate = ProviderGate(clock=lambda: now[0], uniform=lambda low, high: high)
    admissions = [gate.acquire() for _ in range(6)]
    assert gate._active == 6 and gate._next_start == now[0]
    assert admissions[0]["effective_requests_per_minute"] is None
    decision = gate.finish(429, {"retry-after": "90"}, admissions[0]["generation"])
    assert decision["cooldown_seconds"] == 90
    assert decision["effective_concurrency"] is None
    for admission in admissions[1:]:
        gate.finish(200, {}, admission["generation"])


def test_concurrent_starts_are_paced_and_bounded():
    gate = ProviderGate(max_concurrency=2, requests_per_minute=3000)  # 20 ms starts.
    starts, active, peak = [], 0, 0
    lock = threading.Lock()
    def worker():
        nonlocal active, peak
        admission = gate.acquire()
        with lock:
            starts.append(time.monotonic())
            active += 1
            peak = max(peak, active)
        time.sleep(.045)
        with lock:
            active -= 1
        gate.finish(200, {}, admission["generation"])
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: worker(), range(8)))
    assert peak == 2
    assert all(b - a >= .018 for a, b in zip(starts, starts[1:]))


@pytest.mark.parametrize("concurrency", [0, 2])
def test_fresh_work_and_poll_wait_after_rate_limit_without_hidden_retry(caplog, concurrency):
    gate = ProviderGate(max_concurrency=concurrency, requests_per_minute=60000,
                        backoff_base_seconds=.01, backoff_max_seconds=.02)
    calls = []
    def handle(request):
        calls.append((request.method, time.monotonic()))
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "0.1", "NVCF-REQID": "provider-req",
                "X-Request-Id": "key-secret", "Authorization": "Bearer key-secret",
                "Set-Cookie": "private", "x-ratelimit-remaining-requests": "0"},
                json={"error": {"code": "rate_limit", "type": "throttled",
                                "message": "key-secret PRIVATE PROMPT"}})
        return httpx.Response(200, json={})
    metadata = {}
    transport = ProviderTransport(gate, provider="nvidia", model="offline", secret="key-secret")
    with OpenAI(api_key="key-secret", max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(handle))) as client:
        with caplog.at_level("INFO"), pytest.raises(APIStatusError) as failure:
            transport.call("create", lambda: client.post("/create", cast_to=httpx.Response, body={}), metadata)
        detail = metadata["provider_http"]
        assert detail["http_status_code"] == 429
        assert detail["response_headers"]["retry-after"] == "0.1"
        assert detail["provider_error"] == {"code": "rate_limit", "type": "throttled"}
        assert len(calls) == 1
        assert "key-secret" not in json.dumps(safe_provider_error(failure.value))
        assert "PRIVATE PROMPT" not in caplog.text
        assert "key-secret" not in caplog.text and "set-cookie" not in caplog.text
        def call(operation):
            return transport.call(operation, lambda: client.get("/" + operation, cast_to=httpx.Response), {})
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(call, ["fresh", "poll"]))
    assert len(calls) == 3
    assert min(t for _, t in calls[1:]) - calls[0][1] >= .095


@pytest.mark.parametrize("concurrency", [0, 1])
def test_admission_wait_does_not_cause_child_or_parent_controller_timeout(concurrency):
    gate = ProviderGate(max_concurrency=concurrency, requests_per_minute=60000,
                        backoff_base_seconds=.001, backoff_max_seconds=.001)
    a = gate.acquire()
    gate.finish(429, {"retry-after": ".15"}, a["generation"])
    def work():
        a = gate.acquire()
        gate.finish(200, {}, a["generation"])
        return "ok"
    def run(fn, group):
        return run_thread_pool_tasks(tasks=[ThreadPoolTask(group, fn)], task_group=group,
            max_workers=1, max_retries=1, max_failed_tasks=0,
            retry_base_seconds=0, attempt_timeout_seconds=.06)
    result = run(lambda: run(work, "child"), "parent")
    child = result["successes"][0]["result"]
    assert result["retry_count"] == child["retry_count"] == 0
    assert result["timed_out_attempt_count"] == child["timed_out_attempt_count"] == 0
    assert child["status"] == result["status"] == "success"


def test_abandoned_waiter_never_dispatches_and_releases_queue():
    gate = ProviderGate(requests_per_minute=60000)
    clock = AttemptClock()
    clock.cancelled.set()
    token = ATTEMPT_CLOCKS.set((clock,))
    try:
        with pytest.raises(AdmissionCancelled):
            gate.acquire()
    finally:
        ATTEMPT_CLOCKS.reset(token)
    assert gate._active == 0 and not gate._queue


def test_transport_timeout_keeps_diagnostics_without_logging_exception_text():
    def handle(request):
        raise httpx.ReadTimeout("PRIVATE SECRET", request=request)
    gate = ProviderGate()
    transport = ProviderTransport(gate, provider="nvidia", model="offline", secret="secret")
    metadata = {}
    with OpenAI(api_key="secret", max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(handle))) as client:
        with pytest.raises(Exception) as failure:
            transport.call("create", lambda: client.get("/test", cast_to=httpx.Response), metadata)
    detail = metadata["provider_http"]
    assert detail["http_status_code"] is None and detail["response_headers"] == {}
    assert detail["error_type"] == "APITimeoutError"
    assert "PRIVATE" not in json.dumps(safe_provider_error(failure.value))
    assert gate._active == 0


def test_serialization_error_cannot_leak_an_admission_slot():
    gate = ProviderGate()
    transport = ProviderTransport(gate, provider="offline", model="offline", secret="secret")
    with pytest.raises(TypeError):
        transport.call("create", lambda: pytest.fail("Invalid request was dispatched"), {}, body={"bad": object()})
    assert gate._active == 0 and not gate._queue


def test_controller_deadline_still_applies_after_admission_wait():
    gate = ProviderGate(requests_per_minute=60000, backoff_base_seconds=.001, backoff_max_seconds=.001)
    admission = gate.acquire()
    gate.finish(429, {"retry-after": ".12"}, admission["generation"])
    dispatched, release, finished = threading.Event(), threading.Event(), threading.Event()
    def slow_network():
        a = gate.acquire()
        dispatched.set()
        try:
            release.wait(2)
        finally:
            gate.finish(200, {}, a["generation"])
            finished.set()
    try:
        result = run_thread_pool_tasks(tasks=[ThreadPoolTask("slow", slow_network)], task_group="slow",
            max_workers=1, max_retries=0, max_failed_tasks=0, retry_base_seconds=0,
            attempt_timeout_seconds=.05)
        assert dispatched.is_set()
        assert result["failures"][0]["error"]["type"] == "controller_timeout"
    finally:
        release.set()
        assert finished.wait(2)


def test_cancel_while_queued_removes_ticket_and_does_not_send():
    gate = ProviderGate(max_concurrency=1, requests_per_minute=60000)
    occupied = gate.acquire()
    clock = AttemptClock()
    entered = threading.Event()
    def waiter():
        token = ATTEMPT_CLOCKS.set((clock,))
        try:
            entered.set()
            gate.acquire()
            pytest.fail("Cancelled waiter acquired an HTTP slot")
        except AdmissionCancelled:
            return "cancelled"
        finally:
            ATTEMPT_CLOCKS.reset(token)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(waiter)
        assert entered.wait(1)
        clock.cancelled.set()
        assert future.result(timeout=2) == "cancelled"
    assert not gate._queue and gate._active == 1
    gate.finish(200, {}, occupied["generation"])
