"""NVIDIA wire calls use a mock transport; recovery uses the real local ledger."""

import json
from contextlib import contextmanager

import httpx
import pytest
from openai import OpenAI

from github_ai_review.openai_client import OpenAIReviewClient
from github_ai_review.persistence import SideEffectStore
from github_ai_review.side_effects import RetryableSideEffectError
from github_ai_review.provider_transport import ProviderGate


MODEL = "moonshotai/kimi-k3"
BASE_URL = "https://integrate.api.nvidia.com/v1"
POLL_ID = "55e428c4-b62c-4b08-a2a1-791b319bef32"
SCHEMA = {
    "type": "object",
    "properties": {"summary": {"type": "string"}},
    "required": ["summary"],
    "additionalProperties": False,
}


def _request():
    return {
        "name": "chunk_review",
        "schema": SCHEMA,
        "instructions": "Review this chunk.",
        "payload": {
            "pull_request": {"repo": "owner/repo", "number": 1},
            "chunk": {"chunk_id": "pr-1:chunk-1", "patch": "+line"},
        },
        "max_output_tokens": 100,
    }


def _completion(content='{"summary":"persisted"}', *, model=MODEL):
    return {
        "id": "chatcmpl-not-a-polling-uuid",
        "object": "chat.completion",
        "created": 1,
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    }


@contextmanager
def _client(store, handler, *, run_id="run-1", base_url=BASE_URL, model=MODEL):
    client = OpenAIReviewClient(
        "offline-test-key", model, provider="nvidia", base_url=base_url,
        side_effect_store=SideEffectStore(store), thread_id="nvidia-test-thread",
        run_id=run_id,
        admission_gate=ProviderGate(requests_per_minute=1e9,
            backoff_base_seconds=.00001, backoff_max_seconds=.00001),
    )
    client.client.close()
    client.client = OpenAI(
        api_key="offline-test-key", base_url=base_url, max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    try:
        yield client
    finally:
        client.client.close()


def _rows(store):
    with store._connect() as connection:
        return connection.execute("SELECT * FROM side_effects ORDER BY created_at").fetchall()


def test_nvidia_completed_result_replays_without_another_http_request(postgres_store):
    calls = []

    def handle(request):
        calls.append(request)
        assert request.method == "POST"
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(200, json=_completion())

    with _client(postgres_store, handle) as client:
        first = client.complete_json(**_request())
    with _client(postgres_store, handle, run_id="run-2") as client:
        second = client.complete_json(**_request())

    assert first == second == {"summary": "persisted"}
    assert len(calls) == 1
    rows = _rows(postgres_store)
    assert len(rows) == 1
    row = rows[0]
    assert (row["provider"], row["operation"], row["status"]) == (
        "nvidia", "chat.completions.create", "succeeded")
    assert row["dispatch_count"] == 1
    assert row["frozen_request"] == json.loads(calls[0].content)
    assert row["provider_response_id"] is None  # Completion IDs are not poll IDs.


def test_nvidia_202_survives_new_client_and_polls_without_another_post(postgres_store):
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            assert len(calls) == 1
            return httpx.Response(202, headers={"NVCF-REQID": POLL_ID}, json={})
        assert request.url.path == f"/v1/status/{POLL_ID}"
        return httpx.Response(200, json=_completion())

    with _client(postgres_store, handle) as client:
        with pytest.raises(RetryableSideEffectError) as pending:
            client.complete_json(**_request())
    assert pending.value.action == "reconcile"
    before = _rows(postgres_store)[0]
    assert before["provider_response_id"] == before["provider_request_id"] == POLL_ID
    assert before["retry_action"] == "reconcile"
    assert before["dispatch_count"] == 1
    assert before["response_blob"] is None

    with _client(postgres_store, handle, run_id="run-2") as client:
        assert client.complete_json(**_request()) == {"summary": "persisted"}
    assert calls == [("POST", "/v1/chat/completions"), ("GET", f"/v1/status/{POLL_ID}")]
    rows = _rows(postgres_store)
    assert len(rows) == 1
    assert rows[0]["status"] == "succeeded"
    assert rows[0]["provider_response_id"] == POLL_ID
    assert rows[0]["dispatch_count"] == 1


@pytest.mark.parametrize("content", [
    "not JSON", '{"summary":7}', '{"summary":"valid","unexpected":true}',
])
def test_nvidia_invalid_output_is_retryable_and_never_succeeds(postgres_store, content):
    calls = []

    def handle(request):
        calls.append(request.method)
        return httpx.Response(200, json=_completion(content))

    with _client(postgres_store, handle) as client:
        with pytest.raises(RetryableSideEffectError) as failure:
            client.complete_json(**_request())
    assert failure.value.envelope_error()["retryable"] is True
    row = _rows(postgres_store)[0]
    assert row["status"] != "succeeded"
    assert row["response_blob"] is None
    assert row["dispatch_count"] == 1
    assert calls == ["POST"]


@pytest.mark.parametrize("changed", [
    {"base_url": "https://another-endpoint.example/v1"},
    {"model": "moonshotai/another-model"},
])
def test_nvidia_endpoint_or_model_change_does_not_reuse_old_result(postgres_store, changed):
    calls = []

    def handle(request):
        body = json.loads(request.content)
        calls.append((str(request.url), body["model"]))
        result = json.dumps({"summary": f"result-{len(calls)}"})
        return httpx.Response(200, json=_completion(result, model=body["model"]))

    with _client(postgres_store, handle) as client:
        assert client.complete_json(**_request()) == {"summary": "result-1"}
    with _client(postgres_store, handle, run_id="run-2", **changed) as client:
        assert client.complete_json(**_request()) == {"summary": "result-2"}
    assert len(calls) == 2
    assert calls[0] != calls[1]
    rows = _rows(postgres_store)
    assert len(rows) == 2
    assert len({row["operation_key"] for row in rows}) == 2
    assert all(row["status"] == "succeeded" and row["dispatch_count"] == 1 for row in rows)


def test_nvidia_transient_poll_failure_keeps_polling_the_accepted_request(postgres_store):
    calls = []

    def handle(request):
        calls.append(request.method)
        if len(calls) == 1:
            return httpx.Response(202, headers={"NVCF-REQID": POLL_ID}, json={})
        assert request.method == "GET"
        assert request.url.path == f"/v1/status/{POLL_ID}"
        if len(calls) == 2:
            return httpx.Response(503, json={"error": {"message": "temporarily unavailable"}})
        return httpx.Response(200, json=_completion())

    for run_id in ("run-1", "run-2"):
        with _client(postgres_store, handle, run_id=run_id) as client:
            with pytest.raises(RetryableSideEffectError) as pending:
                client.complete_json(**_request())
        assert pending.value.action == "reconcile"
        assert _rows(postgres_store)[0]["retry_action"] == "reconcile"
    with _client(postgres_store, handle, run_id="run-3") as client:
        assert client.complete_json(**_request()) == {"summary": "persisted"}
    assert calls == ["POST", "GET", "GET"]
    row = _rows(postgres_store)[0]
    assert row["status"] == "succeeded"
    assert row["dispatch_count"] == 1


def test_nvidia_429_diagnostics_are_durable_and_redacted(postgres_store):
    from openai import APIStatusError
    def handle(request):
        return httpx.Response(429, headers={"retry-after": "31", "NVCF-REQID": "provider-request-429",
            "x-ratelimit-limit-requests": "30", "x-ratelimit-remaining-requests": "0",
            "Authorization": "Bearer offline-test-key", "Set-Cookie": "secret-cookie"},
            json={"error": {"code": "rate_limit", "message": "PRIVATE offline-test-key"}})
    with _client(postgres_store, handle) as client:
        with pytest.raises(APIStatusError):
            client.complete_json(**_request())
    row = _rows(postgres_store)[0]
    detail = row["error"]["provider_http"]
    assert detail["response_headers"]["retry-after"] == "31"
    assert detail["provider_request_id"] == "provider-request-429"
    assert detail["retry_decision"]["cooldown_seconds"] == 31
    assert row["status"] == "unknown"  # No unsupported claim that provider never executed.
    with postgres_store._connect() as connection:
        attempt = connection.execute("SELECT * FROM side_effect_attempts").fetchone()
    assert attempt["error"]["provider_http"] == detail
    assert "offline-test-key" not in json.dumps(attempt["error"])
    assert "PRIVATE" not in json.dumps(row["error"])


def test_poll_429_survives_restart_without_turning_into_post(postgres_store):
    calls = []
    def handle(request):
        calls.append(request.method)
        if len(calls) == 1:
            return httpx.Response(202, headers={"NVCF-REQID": POLL_ID}, json={})
        if len(calls) == 2:
            return httpx.Response(429, headers={"retry-after": "0.001", "NVCF-REQID": POLL_ID}, json={})
        return httpx.Response(200, json=_completion())
    for run in ("first", "poll-failure"):
        with _client(postgres_store, handle, run_id=run) as client:
            with pytest.raises(RetryableSideEffectError):
                client.complete_json(**_request())
    with postgres_store._connect() as connection:
        attempt = connection.execute("SELECT * FROM side_effect_attempts ORDER BY created_at DESC LIMIT 1").fetchone()
    assert attempt["error"]["provider_http"]["http_status_code"] == 429
    assert attempt["error"]["next_action"] == "reconcile"
    with _client(postgres_store, handle, run_id="resumed") as client:
        assert client.complete_json(**_request()) == {"summary": "persisted"}
    assert calls == ["POST", "GET", "GET"]
    with postgres_store._connect() as connection:
        success = connection.execute("SELECT * FROM side_effect_attempts ORDER BY created_at DESC LIMIT 1").fetchone()
    assert success["recovery_path"][0]["provider_http"]["http_status_code"] == 200
