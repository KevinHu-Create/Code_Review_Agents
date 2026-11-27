"""Provider switches must not consume a previous experiment's checkpoint."""

from argparse import Namespace
from types import SimpleNamespace

import pytest

from github_ai_review.nodes import (
    _llm_identity_fields,
    _review_thread_id,
    _versioned_completion,
    _validate_llm_identity,
    _workflow_frozen_request,
    UserLLMReviewNode,
)
from github_ai_review.persistence import request_digest


def args(**overrides):
    values = dict(repo="owner/repo", limit=None, review_model="same-model-name",
                  include_readme_context=True, max_readme_chars=4000,
                  max_chunk_chars=12000)
    values.update(overrides)
    return Namespace(**values)


def frozen(config):
    return _workflow_frozen_request(args=config, mode="user", owner="alice",
                                    query_params={"after": "2024-03-01"})


def thread(config):
    return _review_thread_id(args=config, mode="user", owner="alice",
                             query_params={"after": "2024-03-01"})


def test_legacy_openai_identity_unchanged():
    legacy = args()
    explicit = args(llm_provider="openai", llm_base_url="https://api.openai.com/v1/",
                    llm_reasoning_effort=None, llm_max_output_tokens=None)
    assert _llm_identity_fields(legacy) == _llm_identity_fields(explicit) == {}
    assert frozen(legacy) == frozen(explicit)
    assert thread(legacy) == thread(explicit)


@pytest.mark.parametrize("overrides", [
    {"llm_provider": "nvidia"},
    {"llm_provider": "deepseek"},
    {"llm_base_url": "https://other.example/v1"},
    {"llm_reasoning_effort": "high"},
    {"llm_max_output_tokens": 16384},
])
def test_provider_or_generation_change_gets_independent_identity(overrides):
    baseline, other = args(), args(**overrides)
    assert request_digest(frozen(baseline)) != request_digest(frozen(other))
    assert thread(baseline) != thread(other)


def test_explicit_thread_still_has_provider_separated_workflow_digest():
    old = args(thread_id="explicit")
    new = args(thread_id="explicit", llm_provider="nvidia")
    assert thread(old) == thread(new) == "explicit"
    assert request_digest(frozen(old)) != request_digest(frozen(new))


def test_chunk_policy_change_gets_independent_workflow_identity(monkeypatch):
    import github_ai_review.nodes as nodes
    config = args()
    current = frozen(config)
    monkeypatch.setattr(nodes, "CHUNKING_CONTRACT", "historical-capped-plan")
    assert request_digest(current) != request_digest(frozen(config))


def test_review_input_contract_separates_old_ranked_checkpoints(monkeypatch):
    import github_ai_review.nodes as nodes
    config = args(thread_id="same-explicit-thread")
    current = frozen(config)
    monkeypatch.setattr(nodes, "REVIEW_INPUT_CONTRACT", "legacy-ranked-chunks")
    assert request_digest(current) != request_digest(frozen(config))
    legacy = {key: value for key, value in current.items() if key != "review_input_contract"}
    assert request_digest(current) != request_digest(legacy)


def test_credentials_and_timeout_not_in_persisted_model_identity():
    first = args(llm_provider="nvidia", llm_api_key="secret-a", llm_timeout_seconds=300)
    second = args(llm_provider="nvidia", llm_api_key="secret-b", llm_timeout_seconds=400)
    assert frozen(first) == frozen(second)
    assert "secret" not in repr(frozen(first))


def test_versioned_call_binds_client_identity_before_cached_result_lookup():
    seen = {}

    class Versions:
        def sources(self, source_ids):
            return {item: 1 for item in source_ids}

        def call(self, task_id, inputs, sources, evidence, fn):
            seen.update(inputs)
            return fn(inputs)

    config = _llm_identity_fields(args(llm_provider="nvidia"))["llm_config"]
    client = SimpleNamespace(model="same-model-name", identity_config=config,
                             complete_json=lambda **request: {"ok": True})
    result = _versioned_completion(
        client, SimpleNamespace(versions=Versions()), task_id="chunk-1",
        pr_number=1, evidence={}, name="chunk_review", payload={},
    )
    assert result == {"ok": True}
    assert seen["llm_config"] == config


@pytest.mark.parametrize("overrides", [
    {}, {"llm_provider": "nvidia"},
    {"llm_provider": "deepseek"},
    {"llm_provider": "deepseek", "llm_reasoning_effort": "none", "llm_max_output_tokens": 8192},
    {"llm_provider": "nvidia", "llm_reasoning_effort": "high", "llm_max_output_tokens": 32000},
    {"llm_base_url": "https://other.example/v1/", "llm_reasoning_effort": "low"},
])
def test_client_and_workflow_resolve_the_same_configuration(overrides):
    from github_ai_review.openai_client import OpenAIReviewClient
    config = args(**overrides)
    client = OpenAIReviewClient(
        "offline-test-key", config.review_model,
        provider=getattr(config, "llm_provider", "openai"),
        base_url=getattr(config, "llm_base_url", None),
        reasoning_effort=getattr(config, "llm_reasoning_effort", None),
        max_output_tokens=getattr(config, "llm_max_output_tokens", None),
    )
    try:
        assert client.identity_config == _llm_identity_fields(config).get("llm_config", {})
        _validate_llm_identity(config, client)
    finally:
        client.client.close()


@pytest.mark.parametrize("mismatch", ["provider", "model"])
def test_mismatched_client_fails_before_loading_any_checkpoint(monkeypatch, mismatch):
    from github_ai_review import nodes
    config = args()
    client = SimpleNamespace(model=config.review_model, identity_config={})
    if mismatch == "provider":
        client.identity_config = _llm_identity_fields(args(llm_provider="nvidia"))["llm_config"]
    else:
        client.model = "different-model"
    monkeypatch.setattr(nodes, "_new_checkpoint_run", lambda **kwargs: pytest.fail("must not access checkpoints"))
    with pytest.raises(ValueError, match="differs from workflow identity"):
        UserLLMReviewNode(None, config, client).run()
