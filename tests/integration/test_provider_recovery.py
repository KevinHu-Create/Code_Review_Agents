import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from github_ai_review.openai_client import OpenAIReviewClient
from github_ai_review.provider_transport import ProviderGate
from github_ai_review.persistence import SideEffectStore
from github_ai_review.side_effects import (
    ProviderCapabilities,
    ProviderOutcome,
    RetryableSideEffectError,
    SideEffectExecutor,
)
from github_ai_review.thread_pool import ThreadPoolTask


from tests.support.provider_fakes import BUSINESS_FIELDS, reserve, sent_request, FakeProvider, controlled


@pytest.mark.parametrize("tier", ["idempotency", "reference", "business"])
def test_provider_side_fallbacks_retrieve_result_with_real_query_data(
    postgres_store, tier
):
    ledger = SideEffectStore(postgres_store)
    request = sent_request(ledger)
    provider = FakeProvider(
        ProviderCapabilities(
            idempotency_replay=True, reference_lookup=True, business_lookup=True
        ),
        **{
            tier: ProviderOutcome(
                "completed",
                {"review": "from-provider"},
                provider_response_id="external-42",
            )
        },
    )
    result = SideEffectExecutor(ledger).run(
        provider, request, run_id="resume", task_id="chunk-3"
    )
    order = ["idempotency", "reference", "business"]
    assert [name for name, _ in provider.calls] == order[: order.index(tier) + 1]
    assert result.value == {"review": "from-provider"}
    queried = provider.calls[-1][1]
    assert queried.idempotency_key == "provider-idem-1"
    assert queried.reference_key == "client-ref-1"
    assert queried.business_fields == BUSINESS_FIELDS
    saved = ledger.load(request.effect_id)
    assert saved.provider_response_id == "external-42"
    assert saved.response == result.value


def test_query_error_falls_through_to_other_provider_queries(postgres_store):
    ledger = SideEffectStore(postgres_store)
    request = sent_request(ledger)
    provider = FakeProvider(
        ProviderCapabilities(
            idempotency_replay=True, reference_lookup=True, business_lookup=True
        ),
        idempotency=TimeoutError("lookup disconnected"),
        reference=ProviderOutcome("unavailable"),
        business=ProviderOutcome("completed", {"ok": True}),
    )
    result = SideEffectExecutor(ledger).run(
        provider, request, run_id="resume", task_id="chunk-3"
    )
    assert result.value == {"ok": True}
    assert result.metadata["recovery_path"][0]["status"] == "unknown"
    assert "execute" not in [name for name, _ in provider.calls]


def test_unsupported_capabilities_do_not_invoke_fictitious_apis(postgres_store):
    ledger = SideEffectStore(postgres_store)
    request = sent_request(ledger)
    provider = FakeProvider(
        ProviderCapabilities(business_lookup=True),
        business=ProviderOutcome("completed", {"ok": True}),
    )
    SideEffectExecutor(ledger).run(
        provider, request, run_id="resume", task_id="chunk-3"
    )
    assert [name for name, _ in provider.calls] == ["business"]


def test_explicit_terminal_provider_query_error_never_falls_through(postgres_store):
    class TerminalReviewError(ValueError):
        retryable = False

    ledger = SideEffectStore(postgres_store)
    request = sent_request(ledger)
    provider = FakeProvider(
        ProviderCapabilities(reference_lookup=True, business_lookup=True),
        reference=TerminalReviewError("Provider explicitly refused this review"),
        business=ProviderOutcome("completed", {"must_not_be_used": True}),
    )
    with pytest.raises(TerminalReviewError):
        SideEffectExecutor(ledger).run(provider, request, run_id="resume", task_id="chunk-3")
    assert [name for name, _ in provider.calls] == ["reference"]
    saved = ledger.load(request.effect_id)
    assert saved.status == "unknown"
    assert saved.retry_action != "resubmit"


def test_status_without_content_is_retried_by_controller_not_worker(postgres_store):
    ledger = SideEffectStore(postgres_store)
    request = sent_request(ledger)
    provider = FakeProvider(
        ProviderCapabilities(reference_lookup=True),
        reference=ProviderOutcome("completed", provider_response_id="already-executed"),
        execute=ProviderOutcome(
            "completed", {"review": "new-result"}, provider_response_id="new-execution"
        ),
    )
    executor = SideEffectExecutor(ledger)
    successful_worker_calls = []
    result = controlled(
        lambda: executor.run(
            provider, request, run_id="resume", task_id="chunk-3"
        ).value,
        extra_tasks=[
            ThreadPoolTask("other", lambda: successful_worker_calls.append(1) or "done")
        ],
    )
    assert result["success_count"] == 2
    assert successful_worker_calls == [1]
    assert result["retry_count"] == 1
    failed_attempt = next(
        item for item in result["attempts"] if item["status"] == "failed"
    )
    assert failed_attempt["error"]["retryable"] is True
    assert failed_attempt["error"]["next_action"] == "resubmit"
    assert failed_attempt["error"]["possible_duplicate"] is True
    assert [name for name, _ in provider.calls] == ["reference", "execute"]
    replayed = provider.calls[-1][1]
    assert replayed.frozen_request == request.frozen_request
    assert replayed.request_digest == request.request_digest
    assert (
        replayed.idempotency_key != request.idempotency_key
    )  # deliberate fresh execution
    with postgres_store._connect() as connection:
        attempts = connection.execute(
            "SELECT * FROM side_effect_attempts ORDER BY created_at"
        ).fetchall()
    assert attempts[-2]["status"] == "retryable_failed"
    assert attempts[-1]["possible_duplicate"] is True
    assert attempts[-1]["provider_response_id"] == "new-execution"
    assert attempts[-2]["provider_response_id"] == "already-executed"


def test_pending_provider_operation_retries_polling_without_new_execution(
    postgres_store,
):
    ledger = SideEffectStore(postgres_store)
    request = sent_request(ledger, "operation-1")
    provider = FakeProvider(
        ProviderCapabilities(resource_retrieval=True),
        resource=[
            ProviderOutcome("pending"),
            ProviderOutcome("completed", {"ok": True}),
        ],
    )
    result = controlled(
        lambda: SideEffectExecutor(ledger)
        .run(provider, request, run_id="resume", task_id="chunk-3")
        .value
    )
    assert result["success_count"] == 1
    assert [name for name, _ in provider.calls] == ["resource", "resource"]
    assert result["attempts"][0]["error"]["next_action"] == "reconcile"


def test_exhausted_recovery_budget_remains_retryable_on_restart(postgres_store):
    ledger = SideEffectStore(postgres_store)
    request = sent_request(ledger)
    provider = FakeProvider(
        ProviderCapabilities(diagnostic_tracking=True),
        execute=ProviderOutcome("completed", {"ok": True}),
    )

    def invoke():
        return (
            SideEffectExecutor(ledger)
            .run(provider, request, run_id="resume", task_id="chunk-3")
            .value
        )

    failed = controlled(invoke, retries=0)
    assert failed["failures"][0]["error"]["retryable"] is True
    assert provider.calls == []  # no hidden POST in recovery attempt
    assert ledger.load(request.effect_id).retry_action == "resubmit"
    assert controlled(invoke, retries=0)["success_count"] == 1


def test_provider_result_conflict_is_not_retried(postgres_store):
    ledger = SideEffectStore(postgres_store)
    request = sent_request(ledger)
    provider = FakeProvider(
        ProviderCapabilities(business_lookup=True),
        business=ProviderOutcome(
            "completed", {"wrong": True}, request_digest="different-request"
        ),
    )
    result = controlled(
        lambda: SideEffectExecutor(ledger).run(
            provider, request, run_id="resume", task_id="chunk-3"
        )
    )
    assert result["retry_count"] == 0
    assert result["failures"][0]["error"]["retryable"] is False
    assert ledger.load(request.effect_id).response is None


def test_same_operation_cannot_dispatch_concurrently(postgres_store):
    ledger = SideEffectStore(postgres_store)
    request = reserve(ledger)
    entered, release = Event(), Event()

    class SlowProvider(FakeProvider):
        def execute(self, request, diagnostic_id, accepted):
            self.calls.append(("execute", request))
            entered.set()
            assert release.wait(5)
            return ProviderOutcome("completed", {"ok": True})

    provider = SlowProvider()
    executor = SideEffectExecutor(ledger)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(
            executor.run, provider, request, run_id="first", task_id="chunk-3"
        )
        try:
            assert entered.wait(5)
            with pytest.raises(RetryableSideEffectError, match="operation_in_flight"):
                executor.run(provider, request, run_id="second", task_id="chunk-3")
        finally:
            release.set()
        assert first.result(timeout=5).value == {"ok": True}
    assert (
        executor.run(provider, request, run_id="second", task_id="chunk-3").metadata[
            "replayed"
        ]
        is True
    )
    assert len(provider.calls) == 1


def test_openai_retrieve_timeout_returns_to_controller_before_resubmission(
    postgres_store,
):
    class Responses:
        def __init__(self):
            self.creates = []
            self.retrieves = []
            self.with_raw_response = self

        def create(self, **kwargs):
            self.creates.append(kwargs)
            response = SimpleNamespace(
                id=f"resp-{len(self.creates)}",
                _request_id="server-debug-id",
                output_text="bad-json" if len(self.creates) == 1 else '{"review":"ok"}',
                status="completed",
                usage=None,
            )
            return SimpleNamespace(status_code=200, headers={"x-request-id": "server-debug-id"},
                                   parse=lambda: response)

        def retrieve(self, response_id):
            self.retrieves.append(response_id)
            raise TimeoutError("cannot retrieve")

    client = OpenAIReviewClient(
        "sk-test",
        "test-model",
        side_effect_store=SideEffectStore(postgres_store),
        thread_id="thread",
        run_id="run",
        admission_gate=ProviderGate(requests_per_minute=1e9,
            backoff_base_seconds=.00001, backoff_max_seconds=.00001),
    )
    assert client.client.max_retries == 0
    client.client.close()
    responses = Responses()
    client.client = SimpleNamespace(responses=responses)
    arguments = dict(
        name="chunk_review",
        schema={"type": "object"},
        instructions="Review",
        payload={"chunk": {"chunk_id": "chunk-3"}},
    )
    with pytest.raises(json.JSONDecodeError):
        client.complete_json(**arguments)
    result = controlled(lambda: client.complete_json(**arguments))
    assert result["success_count"] == 1
    assert result["retry_count"] == 1
    assert responses.retrieves == ["resp-1"]
    assert len(responses.creates) == 2
    first, second = responses.creates
    assert (
        first["extra_headers"]["X-Client-Request-Id"]
        != second["extra_headers"]["X-Client-Request-Id"]
    )
    assert {k: v for k, v in first.items() if k != "extra_headers"} == {
        k: v for k, v in second.items() if k != "extra_headers"
    }
    assert "Idempotency-Key" not in second["extra_headers"]
    with postgres_store._connect() as connection:
        row = connection.execute("SELECT * FROM side_effects").fetchone()
    assert row["dispatch_count"] == 2
    assert row["status"] == "succeeded"


def test_process_crash_releases_guard_and_controller_can_recover(
    postgres_store, postgres_url
):
    script = """
import os
from github_ai_review.persistence import CheckpointStore, SideEffectStore, request_digest
with CheckpointStore(os.environ['TEST_CHECKPOINT_DATABASE_URL'], schema=os.environ['TEST_CHECKPOINT_SCHEMA']) as store:
    ledger = SideEffectStore(store)
    request = ledger.reserve(provider='fake', operation='review', operation_key='crashed',
        idempotency_key='idem', reference_key='ref', business_key='business',
        frozen_request={'input': 'frozen'}, request_digest_value=request_digest({'input': 'frozen'}),
        thread_id='thread', run_id='crash', task_id='chunk')
    with ledger.execution_guard(request.effect_id) as acquired:
        assert acquired
        attempt = ledger.begin_attempt(request.effect_id, run_id='crash', task_id='chunk')
        ledger.prepare_dispatch(request.effect_id, attempt)
        os._exit(23)
"""
    crashed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=15,
        env={
            **os.environ,
            "TEST_CHECKPOINT_DATABASE_URL": postgres_url,
            "TEST_CHECKPOINT_SCHEMA": postgres_store.schema,
            "PYTHONPATH": os.pathsep.join(sys.path),
        },
    )
    assert crashed.returncode == 23, crashed.stderr
    with postgres_store._connect() as connection:
        effect_id = connection.execute("SELECT effect_id FROM side_effects").fetchone()[
            "effect_id"
        ]
    ledger = SideEffectStore(postgres_store)
    provider = FakeProvider(
        ProviderCapabilities(diagnostic_tracking=True),
        execute=ProviderOutcome("completed", {"recovered": True}),
    )
    request = ledger.load(effect_id)
    result = controlled(
        lambda: SideEffectExecutor(ledger)
        .run(provider, request, run_id="resume", task_id="chunk")
        .value
    )
    assert result["success_count"] == 1
    assert [name for name, _ in provider.calls] == ["execute"]
    assert ledger.load(effect_id).dispatch_count == 2
