import json
from types import SimpleNamespace

import pytest

from github_ai_review.openai_client import OpenAIReviewClient
from github_ai_review.persistence import SideEffectStore
from github_ai_review.provider_transport import ProviderGate
from tests.support.provider_fakes import RawResponses


class _FakeResponses:
    def __init__(self) -> None:
        self.create_calls: list[dict] = []
        self.retrieve_calls: list[str] = []
        self.with_raw_response = RawResponses(self)

    def create(self, **kwargs):  # type: ignore[no-untyped-def]
        self.create_calls.append(kwargs)
        return SimpleNamespace(
            id="resp-1",
            _request_id="req-1",
            output_text=json.dumps({"summary": "persisted"}),
            usage={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
        )

    def retrieve(self, response_id: str):  # type: ignore[no-untyped-def]
        self.retrieve_calls.append(response_id)
        raise AssertionError(
            "completed local result should replay without provider lookup"
        )


def test_openai_side_effect_freezes_request_and_replays_completed_result(
    postgres_store,
) -> None:
    checkpoint_store = postgres_store
    side_effect_store = SideEffectStore(checkpoint_store)
    responses = _FakeResponses()
    client = OpenAIReviewClient(
        "sk-test",
        "model-test",
        side_effect_store=side_effect_store,
        thread_id="thread",
        run_id="run-1",
        admission_gate=ProviderGate(requests_per_minute=1e9),
    )
    client.client.close()
    client.client = SimpleNamespace(responses=responses)  # type: ignore[assignment]
    request = {
        "name": "chunk_review",
        "schema": {"type": "object", "properties": {}, "additionalProperties": True},
        "instructions": "Review this chunk.",
        "payload": {
            "pull_request": {
                "repo": "owner/repo",
                "number": 1,
                "updated_at": "2025-03-01",
            },
            "chunk": {"chunk_id": "pr-1:chunk-1", "patch": "+line"},
        },
        "max_output_tokens": 100,
    }

    first = client.complete_json(**request)
    client.run_id = "run-2"
    second = client.complete_json(**request)

    assert first == second == {"summary": "persisted"}
    assert len(responses.create_calls) == 1
    assert responses.create_calls[0]["store"] is True
    assert set(responses.create_calls[0]["extra_headers"]) == {"X-Client-Request-Id"}
    with checkpoint_store._connect() as connection:
        row = connection.execute(
            "SELECT frozen_request, request_digest, status FROM side_effects"
        ).fetchone()
    assert json.loads(row["frozen_request"]["input"])["chunk"]["patch"] == "+line"
    assert row["frozen_request"] == {
        key: value
        for key, value in responses.create_calls[0].items()
        if key != "extra_headers"
    }
    assert len(row["request_digest"]) == 64
    assert row["status"] == "succeeded"


def test_openai_side_effect_reconciles_provider_response_after_local_parse_failure(
    postgres_store,
) -> None:
    checkpoint_store = postgres_store
    side_effect_store = SideEffectStore(checkpoint_store)

    class ReconcilingResponses:
        def __init__(self) -> None:
            self.create_count = 0
            self.retrieve_count = 0
            self.with_raw_response = RawResponses(self)

        def create(self, **kwargs):  # type: ignore[no-untyped-def]
            self.create_count += 1
            return SimpleNamespace(
                id="resp-reconcile",
                _request_id="req-1",
                output_text="not-json",
                usage=None,
            )

        def retrieve(self, response_id: str):  # type: ignore[no-untyped-def]
            assert response_id == "resp-reconcile"
            self.retrieve_count += 1
            return SimpleNamespace(
                id=response_id,
                _request_id="req-2",
                output_text=json.dumps({"summary": "reconciled"}),
                usage=None,
            )

    responses = ReconcilingResponses()
    client = OpenAIReviewClient(
        "sk-test",
        "model-test",
        side_effect_store=side_effect_store,
        thread_id="thread",
        run_id="run-1",
        admission_gate=ProviderGate(requests_per_minute=1e9),
    )
    client.client.close()
    client.client = SimpleNamespace(responses=responses)  # type: ignore[assignment]
    request = {
        "name": "chunk_review",
        "schema": {"type": "object", "properties": {}, "additionalProperties": True},
        "instructions": "Review this chunk.",
        "payload": {
            "pull_request": {"repo": "owner/repo", "number": 1},
            "chunk": {"chunk_id": "pr-1:chunk-1", "patch": "+line"},
        },
        "max_output_tokens": 100,
    }

    with pytest.raises(json.JSONDecodeError):
        client.complete_json(**request)
    client.run_id = "run-2"
    result = client.complete_json(**request)

    assert result == {"summary": "reconciled"}
    assert responses.create_count == 1
    assert responses.retrieve_count == 1
