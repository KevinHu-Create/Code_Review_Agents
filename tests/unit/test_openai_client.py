"""Offline provider contracts; HTTP is intercepted and no credentials are read."""

from contextlib import nullcontext
from copy import deepcopy
import json
from types import SimpleNamespace

import httpx
from openai import APIStatusError, OpenAI
import pytest

from github_ai_review import openai_client as module
from github_ai_review.persistence import request_digest
from github_ai_review.side_effects import RetryableSideEffectError
from github_ai_review.task_versions import CURRENT_INVOCATION, Invocation
from github_ai_review.tracing import ReviewRunTrace
from github_ai_review.provider_transport import ProviderGate


SCHEMA = {"type": "object", "properties": {"summary": {"type": "string"}},
          "required": ["summary"], "additionalProperties": False}
CALL = {"name": "chunk_review", "schema": SCHEMA, "instructions": "Review the change.",
        "payload": {"chunk": {"chunk_id": "chunk-1", "patch": "+a"}}, "max_output_tokens": 123}
POLL_ID = "abcdf012-0123-4567-89ab-0123456789ab"


def chat_response(content='{"summary":"ok"}', finish="stop", **message_fields):
    return {"id": "chatcmpl-1", "object": "chat.completion", "created": 1,
            "model": "moonshotai/kimi-k3", "choices": [{"index": 0,
            "finish_reason": finish, "message": {"role": "assistant", "content": content,
            "reasoning_content": "not part of the review", **message_fields}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}}


@pytest.fixture
def build(monkeypatch):
    clients = []
    def factory(provider="nvidia", handler=None, **options):
        requests, constructors = [], []
        def dispatch(request):
            requests.append(request)
            if handler:
                return handler(request)
            response = chat_response()
            if provider == "deepseek":
                choice = response["choices"][0]
                choice["finish_reason"] = "tool_calls"
                choice["message"]["tool_calls"] = [{"id": "submit-1", "type": "function", "function": {
                    "name": "submit_review", "arguments": choice["message"]["content"]}}]
                choice["message"]["content"] = None
            return httpx.Response(200, json=response)
        def construct(**kwargs):
            constructors.append(kwargs)
            client = OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(dispatch)))
            clients.append(client)
            return client
        monkeypatch.setattr(module, "OpenAI", construct)
        options.setdefault("admission_gate", ProviderGate(requests_per_minute=1e9,
            backoff_base_seconds=.00001, backoff_max_seconds=.00001))
        model = options.pop("model", "deepseek-flash" if provider == "deepseek" else "moonshotai/kimi-k3")
        client = module.OpenAIReviewClient("unit-test-key", model,
                                           provider=provider, **options)
        return client, requests, constructors
    yield factory
    for client in clients:
        client.close()


@pytest.mark.parametrize("effort", ["none", "low", "high", "max"])
def test_deepseek_wire_contract_and_thinking_mode(build, effort):
    trace = ReviewRunTrace(run_id="deepseek-test")
    client, requests, constructors = build(provider="deepseek", reasoning_effort=effort, trace=trace)
    assert client.complete_json(**CALL) == {"summary": "ok"}
    body = json.loads(requests[0].content)
    assert str(requests[0].url) == "https://api.deepseek.com/beta/chat/completions"
    assert body["model"] == "deepseek-flash" and body["max_tokens"] == 393216
    assert body["thinking"] == {"type": "disabled" if effort == "none" else "enabled"}
    assert body["reasoning_effort"] == effort
    assert body["tools"][0]["function"]["strict"] is True
    assert body["tools"][0]["function"]["name"] == "submit_review"
    assert "tool_choice" not in body  # Forced choices reject thinking mode.
    assert set(body) == {"model", "messages", "max_tokens", "reasoning_effort", "stream", "thinking", "tools"}
    assert json.loads(body["messages"][1]["content"]) == CALL["payload"]
    assert constructors[0]["max_retries"] == 0
    events = trace.to_dict()["events"]
    assert "not part of the review" not in repr(events)
    assert any(e["metadata"].get("provider") == "deepseek" for e in events)
    adapter = client._chat_adapter(SCHEMA)
    assert type(adapter) is module.DeepSeekChatAdapter
    assert not any(vars(adapter.capabilities).values())
    assert adapter.retrieve(None).status == "unsupported"


@pytest.mark.parametrize("content,finish", [
    ("", "stop"), ("not JSON", "stop"), ('{"summary":7}', "stop"),
    ('{"summary":"partial"}', "insufficient_system_resource"),
    ('{"summary":"partial"}', "aborted"),
])
def test_deepseek_incomplete_or_invalid_review_is_retryable(build, content, finish):
    client, requests, _ = build(provider="deepseek",
        handler=lambda req: httpx.Response(200, json=chat_response(content, finish)))
    with pytest.raises(RetryableSideEffectError) as error:
        client.complete_json(**CALL)
    assert error.value.action == "resubmit" and error.value.possible_duplicate
    assert len(requests) == 1


def test_deepseek_429_keeps_headers_and_has_no_hidden_sdk_retry(build):
    trace = ReviewRunTrace(run_id="deepseek-429")
    client, requests, _ = build(provider="deepseek", trace=trace,
        handler=lambda req: httpx.Response(429, headers={"retry-after": "2", "x-request-id": "ds-request"},
            json={"error": {"message": "too busy", "code": "rate_limit"}}))
    with pytest.raises(Exception) as error:
        client.complete_json(**CALL)
    assert error.value.status_code == 429 and len(requests) == 1
    detail = error.value.provider_diagnostics
    assert detail["response_headers"]["retry-after"] == "2"
    assert detail["provider_request_id"] == "ds-request"
    assert "unit-test-key" not in repr(trace.to_dict())


@pytest.mark.parametrize("options", [
    {"reasoning_effort": "medium"}, {"max_output_tokens": 393217},
])
def test_deepseek_client_rejects_invalid_parameters(build, options):
    with pytest.raises(ValueError):
        build(provider="deepseek", **options)


@pytest.mark.parametrize("provider", ["deepseek", "nvidia"])
def test_length_limit_is_not_retried_by_controller(build, provider):
    from github_ai_review.thread_pool import ThreadPoolTask, run_thread_pool_tasks
    client, requests, _ = build(provider=provider,
        handler=lambda req: httpx.Response(200, json=chat_response('', 'length')))
    result = run_thread_pool_tasks(tasks=[ThreadPoolTask(task_id="length", fn=lambda: client.complete_json(**CALL))],
        task_group="review", max_workers=1, max_retries=2, max_failed_tasks=1, retry_base_seconds=0)
    assert len(requests) == 1
    assert result["failures"][0]["error"]["type"] == "generation_length_limit"
    assert result["failures"][0]["error"]["retryable"] is False


class MemoryLedger:
    """Minimal in-memory storage for the real SideEffectExecutor contract."""
    def __init__(self):
        self.reservations, self.rows, self.successes, self.accepted = [], {}, [], []

    def reserve(self, **kwargs):
        self.reservations.append(deepcopy(kwargs))
        key = (kwargs["provider"], kwargs["operation"], kwargs["thread_id"], kwargs["operation_key"])
        if key not in self.rows:
            self.rows[key] = SimpleNamespace(effect_id=str(len(self.rows)), status="pending",
                response=None, provider_response_id=None, provider_request_id=None,
                dispatch_count=0, retry_action="reconcile", frozen_request=deepcopy(kwargs["frozen_request"]),
                request_digest=kwargs["request_digest_value"])
        row = self.rows[key]
        assert row.request_digest == kwargs["request_digest_value"]
        return row

    def load(self, effect_id):
        return next(row for row in self.rows.values() if row.effect_id == effect_id)

    def execution_guard(self, effect_id):
        return nullcontext(True)

    def begin_attempt(self, effect_id, **kwargs):
        return "attempt"

    def record_attempt(self, *args, **kwargs):
        pass

    def prepare_dispatch(self, effect_id, attempt_id, **kwargs):
        row = self.load(effect_id)
        row.dispatch_count += 1
        row.provider_response_id = None
        row.retry_action = "reconcile"
        return row

    def mark_provider_accepted(self, effect_id, **kwargs):
        self.accepted.append(kwargs)
        row = self.load(effect_id)
        for name, value in kwargs.items():
            if value is not None:
                setattr(row, name, value)

    def mark_succeeded(self, effect_id, result, **kwargs):
        self.successes.append(result)
        row = self.load(effect_id)
        row.status, row.response = "succeeded", result

    def mark_retry(self, effect_id, error, *, action):
        self.load(effect_id).retry_action = action

    def mark_unknown(self, effect_id, error):
        self.load(effect_id).status = "unknown"


def durable_client(build, **options):
    ledger = MemoryLedger()
    client, requests, constructors = build(side_effect_store=ledger, thread_id="thread",
                                          run_id="run", **options)
    return client, ledger, requests, constructors


def test_nvidia_request_uses_only_documented_fields_and_validates_json(build):
    trace = ReviewRunTrace(run_id="trace")
    client, requests, constructors = build(trace=trace)
    assert client.complete_json(**CALL) == {"summary": "ok"}
    body = json.loads(requests[0].content)
    assert str(requests[0].url) == "https://integrate.api.nvidia.com/v1/chat/completions"
    assert set(body) == {"model", "messages", "max_tokens", "temperature", "reasoning_effort", "stream"}
    assert body["max_tokens"] == 16384 and body["reasoning_effort"] == "max"
    assert body["temperature"] == 1.0 and body["stream"] is False
    assert json.loads(body["messages"][1]["content"]) == CALL["payload"]
    assert json.dumps(SCHEMA, sort_keys=True, separators=(",", ":")) in body["messages"][0]["content"]
    assert constructors[0]["max_retries"] == 0 and constructors[0]["timeout"] == 300
    event = [e for e in trace.to_dict()["events"] if e["category"] == "llm"][0]
    assert event["metadata"]["provider"] == "nvidia"
    assert event["metadata"]["response_model"] == "moonshotai/kimi-k3"
    assert event["usage"] == {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14}
    assert "unit-test-key" not in json.dumps(trace.to_dict())


def test_openai_keeps_responses_schema_and_explicit_default_endpoint(build, monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://ambient.invalid/v1")
    def handler(request):
        return httpx.Response(200, json={"id": "resp-1", "object": "response", "created_at": 1,
            "status": "completed", "model": "test", "output": [{"type": "message", "id": "m1",
            "role": "assistant", "status": "completed", "content": [
            {"type": "output_text", "text": '{"summary":"ok"}', "annotations": []}]}]})
    client, requests, _ = build(provider="openai", handler=handler)
    assert client.complete_json(**CALL) == {"summary": "ok"}
    body = json.loads(requests[0].content)
    assert str(requests[0].url) == "https://api.openai.com/v1/responses"
    assert body["text"]["format"]["strict"] is True
    assert body["text"]["format"]["schema"] == SCHEMA
    assert body["max_output_tokens"] == 123 and body["store"] is False
    assert "messages" not in body and client.identity_config == {}


def test_openai_outcome_keeps_legacy_pending_empty_and_invalid_json_contract():
    adapter = module.OpenAIResponsesAdapter
    pending = SimpleNamespace(id="resp-1", status="in_progress", output_text="")
    assert adapter._outcome(pending, SCHEMA).status == "pending"
    pending.status = "completed"
    assert adapter._outcome(pending, SCHEMA).status == "unavailable"
    pending.output_text = "not json"
    with pytest.raises(json.JSONDecodeError):
        adapter._outcome(pending, SCHEMA)


def test_clone_preserves_provider_configuration_and_persistence(build):
    client, ledger, _, _ = durable_client(build, base_url="https://provider.invalid/v1/",
        reasoning_effort="high", max_output_tokens=32000, timeout_seconds=450)
    clone = client.clone_with_trace(ReviewRunTrace(run_id="cloned"))
    assert clone.identity_config == client.identity_config
    assert clone.base_url == "https://provider.invalid/v1"
    assert clone.timeout_seconds == 450 and clone.side_effect_store is ledger
    assert clone.admission_gate is client.admission_gate
    assert clone.thread_id == "thread" and clone.run_id == "run"


@pytest.mark.parametrize("base_url", ["https://user:secret@example.com/v1", "https://example.com/v1?key=secret",
    "https://example.com/v1#secret", "file:///tmp/provider", "https://exa mple.com/v1",
    "https://example.com/v1?", "https://example.com/v1#", "https://example.com:invalid/v1"])
def test_base_url_rejects_credentials_and_non_endpoint_content(build, base_url):
    with pytest.raises(ValueError, match="base URL"):
        build(base_url=base_url)


@pytest.mark.parametrize("content", ["not json", "```json\n{}\n```", "[]", "{}", '{"summary":1}', '{"summary":NaN}', ""])
def test_nvidia_rejects_invalid_json_or_schema_without_hidden_retry(build, content):
    client, requests, _ = build(handler=lambda _: httpx.Response(200, json=chat_response(content)))
    with pytest.raises(RetryableSideEffectError) as error:
        client.complete_json(**CALL)
    assert error.value.action == "resubmit"
    assert len(requests) == 1


@pytest.mark.parametrize("finish,fields", [("content_filter", {}), ("stop", {"refusal": "declined"}),
                                          ("tool_calls", {"tool_calls": []})])
def test_nvidia_refusal_or_tool_call_is_not_retryable(build, finish, fields):
    client, requests, _ = build(handler=lambda _: httpx.Response(200, json=chat_response(finish=finish, **fields)))
    with pytest.raises(ValueError) as error:
        client.complete_json(**CALL)
    assert error.value.retryable is False
    assert len(requests) == 1


@pytest.mark.parametrize("content,finish", [("", "stop"), (None, "stop"), ("[]", "stop"),
    ('{"summary":42}', "stop"), ('{"summary":NaN}', "stop"),
    ("not json", "stop")])
@pytest.mark.parametrize("polled", [False, True])
def test_invalid_completion_resubmits_frozen_request_and_retains_safe_billable_usage(
        build, content, finish, polled):
    reasoning = "PRIVATE REASONING MUST NOT BE RECORDED"
    replies = ([httpx.Response(202, headers={"NVCF-REQID": POLL_ID})] if polled else []) + [
        httpx.Response(200, json=chat_response(content, finish, reasoning_content=reasoning)),
        httpx.Response(200, json=chat_response())]
    trace = ReviewRunTrace(run_id="invalid-review", input_cost_per_1m=1, output_cost_per_1m=2)
    client, ledger, requests, _ = durable_client(build, trace=trace, handler=lambda _: replies.pop(0))
    if polled:
        with pytest.raises(RetryableSideEffectError) as pending:
            client.complete_json(**CALL)
        assert pending.value.action == "reconcile"
    with pytest.raises(RetryableSideEffectError) as invalid:
        client.complete_json(**CALL)
    assert invalid.value.action == "resubmit"
    assert ledger.successes == []
    row = next(iter(ledger.rows.values()))
    assert row.retry_action == "resubmit"
    event = trace.to_dict()["events"][-1]
    assert event["status"] == "error"
    assert event["usage"] == {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14}
    assert event["estimated_cost_usd"] == pytest.approx(0.000018)
    assert event["metadata"]["http_status_code"] == 200
    assert event["metadata"]["response_status"] == "completed"
    assert event["metadata"]["finish_reason"] == finish
    assert event["metadata"]["content_length"] == (len(content) if content is not None else 0)
    assert event["metadata"]["reasoning_length"] == len(reasoning)
    assert reasoning not in json.dumps(trace.to_dict())
    assert "unit-test-key" not in json.dumps(trace.to_dict())
    assert client.complete_json(**CALL) == {"summary": "ok"}
    assert [request.method for request in requests] == (["POST", "GET", "POST"] if polled else ["POST", "POST"])
    assert requests[0].content == requests[-1].content
    assert len(ledger.rows) == 1
    # Completed local replay makes no HTTP request and must not count usage twice.
    assert client.complete_json(**CALL) == {"summary": "ok"}
    assert trace.aggregate()["total_tokens"] == 28


def test_invalid_nondurable_completion_keeps_usage_and_safe_error(build):
    private = "PRIVATE INVALID RESPONSE MUST NOT BE RECORDED"
    trace = ReviewRunTrace(run_id="nondurable-invalid")
    client, requests, _ = build(trace=trace, handler=lambda _: httpx.Response(200,
        json=chat_response(json.dumps({"summary": {"private": private}}), reasoning_content=private)))
    with pytest.raises(RetryableSideEffectError) as error:
        client.complete_json(**CALL)
    assert error.value.action == "resubmit" and len(requests) == 1
    assert trace.aggregate()["total_tokens"] == 14
    assert private not in json.dumps(trace.to_dict())


@pytest.mark.parametrize("polled", [False, True])
def test_malformed_http200_body_is_retryable_without_leaking_body(build, polled):
    replies = ([httpx.Response(202, headers={"NVCF-REQID": POLL_ID})] if polled else []) + [
        httpx.Response(200, content=b"PRIVATE NON-JSON BODY", headers={"content-type": "application/json"})]
    trace = ReviewRunTrace(run_id="invalid-body")
    client, ledger, requests, _ = durable_client(build, trace=trace, handler=lambda _: replies.pop(0))
    if polled:
        with pytest.raises(RetryableSideEffectError):
            client.complete_json(**CALL)
    with pytest.raises(RetryableSideEffectError) as error:
        client.complete_json(**CALL)
    assert error.value.action == "resubmit" and not ledger.successes
    event = trace.to_dict()["events"][-1]
    assert event["metadata"]["http_status_code"] == 200
    assert event["metadata"]["response_status"] == "completed"
    assert "PRIVATE NON-JSON BODY" not in json.dumps(trace.to_dict())
    assert len(requests) == (2 if polled else 1)


def test_invalid_completion_then_new_pending_request_polls_new_invocation(build):
    replies = [httpx.Response(200, json=chat_response("")),
        httpx.Response(202, headers={"NVCF-REQID": POLL_ID}),
        httpx.Response(200, json=chat_response())]
    client, ledger, requests, _ = durable_client(build, handler=lambda _: replies.pop(0))
    for action in ("resubmit", "reconcile"):
        with pytest.raises(RetryableSideEffectError) as error:
            client.complete_json(**CALL)
        assert error.value.action == action
    assert client.complete_json(**CALL) == {"summary": "ok"}
    assert [request.method for request in requests] == ["POST", "POST", "GET"]
    assert requests[0].content == requests[1].content


@pytest.mark.parametrize("polled", [False, True])
def test_completed_refusal_is_terminal_and_retains_usage(build, polled):
    replies = ([httpx.Response(202, headers={"NVCF-REQID": POLL_ID})] if polled else []) + [
        httpx.Response(200, json=chat_response(content=None, refusal="PRIVATE REFUSAL"))]
    trace = ReviewRunTrace(run_id="refusal")
    client, ledger, requests, _ = durable_client(build, trace=trace, handler=lambda _: replies.pop(0))
    if polled:
        with pytest.raises(RetryableSideEffectError):
            client.complete_json(**CALL)
    with pytest.raises(ValueError) as error:
        client.complete_json(**CALL)
    assert error.value.retryable is False
    assert ledger.successes == []
    assert len(requests) == (2 if polled else 1)
    assert trace.aggregate()["total_tokens"] == 14
    assert "PRIVATE REFUSAL" not in json.dumps(trace.to_dict())


@pytest.mark.parametrize("status", [400, 401, 403])
@pytest.mark.parametrize("polled", [False, True])
def test_invalid_request_or_auth_is_not_converted_to_review_resubmit(build, status, polled):
    replies = ([httpx.Response(202, headers={"NVCF-REQID": POLL_ID})] if polled else []) + [
        httpx.Response(status, json={"error": {"message": "unit request rejected", "type": "invalid_request_error"}})]
    client, _, requests, _ = durable_client(build, handler=lambda _: replies.pop(0))
    if polled:
        with pytest.raises(RetryableSideEffectError):
            client.complete_json(**CALL)
    with pytest.raises(APIStatusError) as error:
        client.complete_json(**CALL)
    assert error.value.status_code == status
    assert len(requests) == (2 if polled else 1)


def test_durable_nvidia_freezes_chat_body_and_replays_completed_result(build):
    client, ledger, requests, _ = durable_client(build)
    assert client.complete_json(**CALL) == client.complete_json(**CALL) == {"summary": "ok"}
    assert len(requests) == 1
    reservation = ledger.reservations[0]
    assert reservation["provider"] == "nvidia" and reservation["operation"] == "chat.completions.create"
    assert reservation["frozen_request"] == json.loads(requests[0].content)
    assert reservation["request_digest_value"] == request_digest(reservation["frozen_request"])
    assert reservation["legacy_operation_key"] is None
    assert all(row.provider_response_id is None for row in ledger.rows.values())
    capabilities = module.NVIDIAChatAdapter.capabilities
    assert capabilities.resource_retrieval is True
    assert not any((capabilities.idempotency_replay, capabilities.reference_lookup,
                    capabilities.business_lookup, capabilities.diagnostic_tracking))


def test_durable_validation_failure_cannot_be_marked_successful(build):
    client, ledger, requests, _ = durable_client(build,
        handler=lambda _: httpx.Response(200, json=chat_response('{"summary":42}')))
    with pytest.raises(RetryableSideEffectError) as error:
        client.complete_json(**CALL)
    assert error.value.action == "resubmit"
    assert ledger.successes == [] and len(requests) == 1


@pytest.mark.parametrize("change", [{"base_url": "https://other.invalid/v1"},
    {"reasoning_effort": "low"}, {"max_output_tokens": 32768}, {"provider": "openai"}])
def test_provider_settings_isolate_durable_identity_even_with_same_invocation(build, change):
    client, ledger, _, _ = durable_client(build)
    token = CURRENT_INVOCATION.set(Invocation("thread", "workflow", "chunk", 1))
    try:
        client.complete_json(**CALL)
        original_key = ledger.reservations[-1]["operation_key"]
        other, _, _ = build(side_effect_store=ledger, thread_id="thread", run_id="new", **change)
        # Reserve only: the OpenAI variant has a different response protocol.
        class StopBeforeDispatch(Exception):
            pass
        def stopped_run(*args, **kwargs):
            raise StopBeforeDispatch
        from unittest.mock import patch
        with patch.object(module.SideEffectExecutor, "run", stopped_run), pytest.raises(StopBeforeDispatch):
            other.complete_json(**CALL)
        assert ledger.reservations[-1]["operation_key"] != original_key
        if change.get("provider") != "openai":
            assert ledger.reservations[-1]["legacy_operation_key"] is None
    finally:
        CURRENT_INVOCATION.reset(token)


def test_known_202_is_polled_across_controller_attempts_without_reposting(build):
    replies = [httpx.Response(202, headers={"NVCF-REQID": POLL_ID}),
               httpx.Response(202, headers={"NVCF-REQID": POLL_ID}),
               httpx.Response(200, json=chat_response())]
    trace = ReviewRunTrace(run_id="poll-trace")
    client, ledger, requests, _ = durable_client(build, handler=lambda _: replies.pop(0), trace=trace)
    for _ in range(2):
        with pytest.raises(RetryableSideEffectError) as error:
            client.complete_json(**CALL)
        assert error.value.action == "reconcile" and ledger.successes == []
    assert client.complete_json(**CALL) == {"summary": "ok"}
    assert [r.method for r in requests] == ["POST", "GET", "GET"]
    assert str(requests[-1].url) == f"https://integrate.api.nvidia.com/v1/status/{POLL_ID}"
    assert ledger.accepted[0]["provider_response_id"] == POLL_ID
    assert trace.to_dict()["events"][-1]["usage"] == {
        "input_tokens": 10, "output_tokens": 4, "total_tokens": 14}


@pytest.mark.parametrize("failure", [429, 503, "timeout"])
def test_failed_poll_keeps_known_invocation_and_never_resubmits(build, failure):
    calls = 0
    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(202, headers={"NVCF-REQID": POLL_ID})
        if calls == 2:
            if failure == "timeout":
                raise httpx.ReadTimeout("unit timeout", request=request)
            return httpx.Response(failure, json={"error": "temporarily unavailable"})
        return httpx.Response(200, json=chat_response())
    client, _, requests, _ = durable_client(build, handler=handler)
    for _ in range(2):
        with pytest.raises(RetryableSideEffectError) as error:
            client.complete_json(**CALL)
        assert error.value.action == "reconcile"
    assert client.complete_json(**CALL) == {"summary": "ok"}
    assert [r.method for r in requests] == ["POST", "GET", "GET"]


def test_nondurable_202_fails_with_explicit_checkpoint_requirement(build):
    client, requests, _ = build(handler=lambda _: httpx.Response(202, headers={"NVCF-REQID": POLL_ID}))
    with pytest.raises(ValueError, match="Enable checkpoints"):
        client.complete_json(**CALL)
    assert len(requests) == 1


def test_poll_rejects_completion_id_without_any_http_request(build):
    client, requests, _ = build()
    adapter = module.NVIDIAChatAdapter(client.client, SCHEMA)
    assert adapter.retrieve(SimpleNamespace(provider_response_id="chatcmpl-1")).status == "conflict"
    assert requests == []


def test_rate_limit_metadata_survives_trace_ledger_and_controller_wrapper(build, tmp_path):
    from evals.business.end_to_end import EvaluationClient, AttemptCounter, ProviderCallError
    from github_ai_review.thread_pool import _classify_error
    trace = ReviewRunTrace(run_id="http-diagnostics")
    client, ledger, requests, _ = durable_client(build, trace=trace, handler=lambda _: httpx.Response(429,
        headers={"Retry-After": "12", "NVCF-REQID": "request-123", "X-RateLimit-Remaining-Requests": "0",
                 "Authorization": "Bearer unit-test-key", "Set-Cookie": "private"},
        json={"error": {"code": "rate_limit", "message": "PRIVATE BODY unit-test-key"}}))
    errors = []
    ledger.mark_unknown = lambda _, error: errors.append(error)
    wrapped = EvaluationClient(client, AttemptCounter(tmp_path / "attempts.json"))
    with pytest.raises(ProviderCallError) as caught:
        wrapped.complete_json(**CALL)
    envelope = _classify_error(caught.value)
    assert envelope["retryable"] and envelope["type"] == "rate_limit"
    detail = envelope["provider_http"]
    assert detail["response_headers"]["retry-after"] == "12"
    assert detail["provider_request_id"] == "request-123"
    assert detail["retry_decision"]["cooldown_seconds"] == 12
    assert errors[0]["provider_http"] == detail
    assert trace.to_dict()["events"][-1]["metadata"]["provider_http"] == detail
    assert trace.aggregate()["provider_http_429_count"] == 1
    assert len(requests) == 1
    serialized = json.dumps([errors, trace.to_dict(), envelope])
    assert "PRIVATE BODY" not in serialized and "unit-test-key" not in serialized
    assert "set-cookie" not in serialized and "authorization" not in serialized.lower()


def test_poll_error_metadata_is_retained_in_retry_envelope(build):
    responses = [httpx.Response(202, headers={"NVCF-REQID": POLL_ID}),
                 httpx.Response(429, headers={"Retry-After": "0", "NVCF-REQID": POLL_ID}, json={})]
    client, ledger, requests, _ = durable_client(build, handler=lambda _: responses.pop(0))
    saved = []
    ledger.mark_retry = lambda effect, error, **kw: saved.append(error)
    for _ in range(2):
        with pytest.raises(RetryableSideEffectError):
            client.complete_json(**CALL)
    assert saved[-1]["provider_http"]["http_status_code"] == 429
    assert saved[-1]["provider_http"]["operation"] == "chat.completions.poll"
    assert saved[-1]["next_action"] == "reconcile"
    assert [r.method for r in requests] == ["POST", "GET"]


def test_local_replay_does_not_enter_http_admission_or_count_tokens_twice(build):
    trace = ReviewRunTrace(run_id="replay-no-http")
    client, _, _, _ = durable_client(build, trace=trace)
    client.complete_json(**CALL)
    client.admission_gate.acquire = lambda: pytest.fail("Local replay entered HTTP gate")
    client.complete_json(**CALL)
    assert trace.aggregate()["provider_http_call_count"] == 1
    assert trace.aggregate()["total_tokens"] == 14
