"""Offline business runner with real PostgreSQL task-version persistence."""
from argparse import Namespace
from copy import deepcopy
from threading import Barrier

import pytest

from evals.business.execute import execute_window
from github_ai_review.persistence import CheckpointRun
from tests.support.review_fakes import FakeLLM, FakeService


@pytest.mark.parametrize("pr_count", [1, 2])
def test_frozen_window_uses_production_nodes_with_persistent_versions(postgres_store, tmp_path, pr_count):
    event = {"id": "commit-" + "a" * 40, "commit": "a" * 40, "parent": "b" * 40,
             "integrated_at": "2024-03-05T12:00:00Z", "subject": "Fix parser (#1)",
             "pr": {"number": 1, "author": {"login": "alice", "identity_status": "known"},
                    "created_at": "2024-03-01T12:00:00Z", "url": "https://example.invalid/pr/1"},
             "changed_paths": ["src/parser.py"]}
    raw = {"dataset_id": "synthetic-not-golden", "repository": "owner/repo",
           "window": {"id": "dev-mar", "split": "development", "start": "2024-03-01T00:00:00Z", "end": "2024-04-01T00:00:00Z"},
           "events": [event], "task": "Review all integrations", "cutoff_commit": "a" * 40}
    args = Namespace(review_model="fake", max_chunk_chars=12000,
                     pr_review_workers=pr_count, chunk_review_workers=1, max_review_retries=0,
                     max_failed_review_tasks=2, review_retry_base_seconds=0,
                     review_attempt_timeout_seconds=0)
    if pr_count == 2:
        other = deepcopy(event)
        other.update(id="commit-" + "c" * 40, commit="c" * 40, parent="a" * 40,
                     integrated_at="2024-03-06T12:00:00Z")
        other["pr"]["number"] = 2
        raw["events"].append(other)
        raw["cutoff_commit"] = other["commit"]
    overlap = Barrier(pr_count)

    class Reviewer(FakeLLM):
        model = "fake"
        identity_config = {}
        run_id = "offline-test"

        def __init__(self):
            self.calls = []

        def complete_json(self, **kwargs):
            self.calls.append(kwargs["name"])
            if kwargs["name"] == "chunk_review":
                overlap.wait(timeout=5)
            if kwargs["name"] == "repository_window_report":
                return {"window_id": "dev-mar", "summary": "No supported finding.",
                        "findings": [], "limitations": []}
            response = super().complete_json(**kwargs)
            if kwargs["name"] == "pr_review_report":
                response["pr_number"] = kwargs["payload"]["pull_request"]["number"]
            return response

    client = Reviewer()
    run = CheckpointRun(postgres_store, "business-offline", "run1", {"raw": raw})
    run.enable_input_versions()
    files = {item["id"]: FakeService().get_change_files(item["pr"]["number"]) for item in raw["events"]}
    first = execute_window(raw, files, {}, args, client, tmp_path, checkpoint_run=run)
    assert first["execution_completed"] is True
    assert client.calls.count("chunk_review") == pr_count
    assert client.calls.count("pr_review_report") == pr_count
    assert client.calls[-1] == "repository_window_report"
    assert len(first["trace"]["stages"]) == pr_count + 1
    run2 = CheckpointRun(postgres_store, "business-offline", "run2", {"raw": raw})
    run2.enable_input_versions()
    second = execute_window(raw, files, {}, args, client, tmp_path, checkpoint_run=run2)
    assert second == first
    assert len(client.calls) == pr_count * 2 + 1
