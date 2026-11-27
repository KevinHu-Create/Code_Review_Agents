"""Targeted development diagnostics are not full-window evaluation scores."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from evals.business import targeted


def request(chunk_id="c1"):
    return {"name": "chunk_review", "instructions": "old", "schema": {},
            "payload": {"pull_request": {"number": 1}, "repository_context": {},
                        "file_summary": [], "chunk": {"chunk_id": chunk_id, "patch": "+x"}}}


def event(*requests):
    return ("event.json", {"event": {"id": "e1", "commit": "a" * 40, "parent": "b" * 40},
            "calls": [{"request": r, "status": "success"} for r in requests]})


def test_selection_deduplicates_retries_and_never_supplies_prior_answers():
    r = request()
    e = event(r, deepcopy(r), request("c2"))
    e[1]["calls"][0]["response"] = {"findings": ["OLD ANSWER"]}
    selected, parents = targeted.select_requests([e], ["c1"])
    assert len(selected) == len(parents) == 1
    assert selected[0]["request"] == r and "response" not in selected[0]
    updated = targeted.current_request(r)
    assert updated["payload"] == r["payload"]
    assert updated["instructions"] != "old" and r["instructions"] == "old"


@pytest.mark.parametrize("ids", [[], ["c1", "c1"], ["missing"]])
def test_selection_rejects_missing_or_duplicate_ids(ids):
    with pytest.raises(ValueError):
        targeted.select_requests([event(request())], ids)


def test_conflicting_frozen_requests_and_extra_payload_labels_rejected():
    changed = request()
    changed["payload"]["chunk"]["patch"] = "+different"
    with pytest.raises(ValueError, match="Conflicting"):
        targeted.select_requests([event(request(), changed)], ["c1"])
    changed["payload"]["golden"] = "answer"
    with pytest.raises(ValueError, match="Unexpected fields"):
        targeted.select_requests([event(changed)], ["c1"])


def test_pr_replacement_preserves_siblings_and_complete_context_without_mutation():
    original = {"name": "pr_review_report", "instructions": "old", "schema": {},
                "payload": {"chunk_reviews": [{"chunk_id": "c1", "summary": "old"},
                                               {"chunk_id": "c2", "summary": "sibling"}],
                            "pull_request": {"number": 1}, "file_summary": ["same"]}}
    frozen = deepcopy(original)
    result = targeted.replace_chunk_reviews(original, {"c1": {"chunk_id": "c1", "summary": "new"}})
    assert original == frozen
    assert result["payload"]["chunk_reviews"] == [{"chunk_id": "c1", "summary": "new"},
                                                 {"chunk_id": "c2", "summary": "sibling"}]
    assert result["payload"]["file_summary"] == ["same"]
    for replacements in ({"unknown": {"chunk_id": "unknown"}}, {"c1": {"chunk_id": "c2"}}):
        with pytest.raises(ValueError):
            targeted.replace_chunk_reviews(original, replacements)
    with pytest.raises(ValueError, match="never runs a window"):
        targeted.current_request({"name": "repository_window_report"})


def test_targeted_phase_uses_pinned_tools_frozen_payload_and_controller_artifact(tmp_path, monkeypatch):
    bound, invoked = [], []
    monkeypatch.setattr(targeted, "SnapshotRepository", lambda repo, **kw: bound.append(kw) or object())
    monkeypatch.setattr(targeted, "BoundedSourceRegistry", lambda repo: repo)
    r = request()
    r["schema"] = {"type": "object", "properties": {"chunk_id": {"type": "string"}},
                   "required": ["chunk_id"]}
    class Client:
        identity_config = {"model": "fake"}
        def with_source_tools(self, registry, versions):
            return self
        def complete_json(self, **kwargs):
            invoked.append(kwargs)
            return {"chunk_id": kwargs["payload"]["chunk"]["chunk_id"]}
    versions = SimpleNamespace(call=lambda task_id, inputs, sources, evidence, fn: fn(inputs))
    settings = SimpleNamespace(llm_api_key="SECRET", max_review_retries=0,
                               review_retry_base_seconds=0, review_attempt_timeout_seconds=0)
    item = {"task_id": "c1", "event": event(r)[1]["event"], "request": r}
    result = targeted._phase([item], Client(), SimpleNamespace(versions=versions), tmp_path,
                             "fixture/repo", settings, tmp_path, "chunk", False)
    assert result["success_count"] == 1 and invoked == [r]
    assert bound == [{"repo_id": "fixture/repo", "head_sha": "a" * 40, "base_sha": "b" * 40}]
    artifact = targeted._read_sealed(tmp_path / "chunk-0001.json")
    assert artifact["request"] == r and artifact["envelope"]["result"] == {"chunk_id": "c1"}
    assert "SECRET" not in (tmp_path / "chunk-0001.json").read_text()
