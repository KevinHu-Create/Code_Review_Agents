"""Official DeepSeek wire mocks plus a real, isolated PostgreSQL ledger."""
from contextlib import contextmanager
import json

import httpx
from openai import OpenAI
import pytest

from github_ai_review.openai_client import OpenAIReviewClient
from github_ai_review.persistence import SideEffectStore, request_digest
from github_ai_review.provider_transport import ProviderGate
from github_ai_review.side_effects import RetryableSideEffectError


SCHEMA = {"type": "object", "properties": {"summary": {"type": "string"}},
          "required": ["summary"], "additionalProperties": False}
CALL = {"name": "chunk_review", "schema": SCHEMA, "instructions": "Review the patch.",
        "payload": {"pull_request": {"repo": "owner/repo", "number": 1},
                    "chunk": {"chunk_id": "pr-1:chunk-1", "patch": "+line"}}}


def completion(content='{"summary":"saved"}'):
    return {"id": "deepseek-diagnostic-not-retrievable", "model": "deepseek-flash",
            "object": "chat.completion", "created": 1,
            "choices": [{"index": 0, "finish_reason": "tool_calls",
                         "message": {"role": "assistant", "content": None,
                                     "tool_calls": [{"id": "submit-1", "type": "function", "function": {
                                         "name": "submit_review", "arguments": content}}],
                                     "reasoning_content": "private reasoning"}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28}}


@contextmanager
def client(store, handler, *, run_id="run-1", model="deepseek-flash"):
    review = OpenAIReviewClient("offline-deepseek-key", model, provider="deepseek",
        side_effect_store=SideEffectStore(store), thread_id="deepseek-test", run_id=run_id,
        admission_gate=ProviderGate(requests_per_minute=1e9,
                                   backoff_base_seconds=.00001, backoff_max_seconds=.00001))
    review.client.close()
    review.client = OpenAI(api_key="offline-deepseek-key", base_url="https://api.deepseek.com",
        max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    try:
        yield review
    finally:
        review.client.close()


def rows(store):
    with store._connect() as connection:
        return connection.execute("SELECT * FROM side_effects ORDER BY created_at").fetchall()


def test_deepseek_freezes_exact_wire_body_and_replays_local_success(postgres_store):
    calls = []
    def handle(request):
        calls.append(request)
        assert request.method == "POST" and request.url.path == "/beta/chat/completions"
        return httpx.Response(200, headers={"x-request-id": "deepseek-request"}, json=completion())
    with client(postgres_store, handle) as review:
        first = review.complete_json(**CALL)
    with client(postgres_store, handle, run_id="run-2") as review:
        assert review.complete_json(**CALL) == first == {"summary": "saved"}
    assert len(calls) == 1
    row = rows(postgres_store)[0]
    assert row["provider"] == "deepseek" and row["operation"] == "chat.completions.create"
    assert row["frozen_request"] == json.loads(calls[0].content)
    assert row["request_digest"] == request_digest(row["frozen_request"])
    assert row["frozen_request"]["thinking"] == {"type": "enabled"}
    assert row["provider_response_id"] is None  # Never invent a GET /status endpoint.
    assert row["provider_request_id"] == "deepseek-request"
    assert "private reasoning" not in repr(row) and "offline-deepseek-key" not in repr(row)


@pytest.mark.parametrize("content", ["", "not JSON", '{"summary":7}'])
def test_deepseek_invalid_result_retries_same_frozen_body(postgres_store, content):
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(200, json=completion(content if len(calls) == 1 else '{"summary":"saved"}'))
    with client(postgres_store, handle) as review:
        with pytest.raises(RetryableSideEffectError) as error:
            review.complete_json(**CALL)
    assert error.value.action == "resubmit" and error.value.possible_duplicate
    assert rows(postgres_store)[0]["response_blob"] is None
    with client(postgres_store, handle, run_id="run-2") as review:
        assert review.complete_json(**CALL) == {"summary": "saved"}
    assert len(calls) == 2 and calls[0].content == calls[1].content
    assert all(r.method == "POST" for r in calls)
    row = rows(postgres_store)[0]
    assert row["status"] == "succeeded" and row["dispatch_count"] == 2


def test_deepseek_unknown_outcome_returns_to_controller_before_resubmission(postgres_store):
    calls = []
    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(200, json=completion())
    with client(postgres_store, handle) as review:
        with pytest.raises(Exception):
            review.complete_json(**CALL)
    assert len(calls) == 1
    with client(postgres_store, handle, run_id="run-2") as review:
        with pytest.raises(RetryableSideEffectError) as error:
            review.complete_json(**CALL)
        assert error.value.action == "resubmit" and error.value.possible_duplicate
        assert len(calls) == 1  # Reconciliation cannot invent a lookup or resend inline.
        assert review.complete_json(**CALL) == {"summary": "saved"}
    assert len(calls) == 2 and calls[0].content == calls[1].content
    assert all(r.method == "POST" for r in calls)


def test_deepseek_model_change_does_not_reuse_old_completion(postgres_store):
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(200, json=completion())
    for model in ("deepseek-flash", "deepseek-v4-pro"):
        with client(postgres_store, handle, model=model) as review:
            review.complete_json(**CALL)
    assert len(calls) == len(rows(postgres_store)) == 2
