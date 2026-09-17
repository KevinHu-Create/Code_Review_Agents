"""Actual PR/chunk graph recovery with two independent PR branches."""
import json
from collections import Counter

import pytest

from github_ai_review.nodes import UserLLMReviewNode
from tests.support.review_fakes import FakeLLM, FakeService, args_for


class TwoPRs(FakeService):
    def __init__(self):
        self.changed = False
        self.reads = Counter()
        self.searches = 0

    def search_changes(self, *args, **kwargs):
        self.searches += 1
        first = super().search_changes(*args, **kwargs)[0]
        return [first, {**first, "number": 2, "title": "Second PR"}]

    def get_change_files(self, number):
        self.reads[number] += 1
        files = super().get_change_files(number)
        if self.changed and number == 1:
            files[0]["patch"] = "@@ -1 +1 @@\n-old\n+new version"
        return files


class CountingLLM(FakeLLM):
    def __init__(self):
        self.calls = Counter()

    def complete_json(self, **kwargs):
        payload = kwargs["payload"]
        number = payload.get("pull_request", {}).get("number", "user")
        self.calls[(kwargs["name"], number)] += 1
        result = super().complete_json(**kwargs)
        if kwargs["name"] == "chunk_review":
            result["chunk_id"] = payload["chunk"]["chunk_id"]
            result["summary"] = json.dumps(payload["chunk"], sort_keys=True)
        elif kwargs["name"] == "pr_review_report":
            result["pr_number"] = number
            result["summary"] = json.dumps(payload["chunk_reviews"], sort_keys=True)
        return result


@pytest.mark.parametrize("changed", [True, False])
def test_missing_planning_and_source_input_recovery(tmp_path, postgres_store, postgres_url, changed):
    args = args_for(tmp_path, postgres_store, postgres_url)
    service, llm = TwoPRs(), CountingLLM()
    first = UserLLMReviewNode(service, args, llm).run()
    assert llm.calls[("chunk_review", 1)] == llm.calls[("chunk_review", 2)] == 1
    with postgres_store._connect() as connection:
        # Lose all post-planning full-input snapshots plus PR 1's planning
        # replica. Only a pre-planning ancestor and trusted source digest remain.
        rows = connection.execute("SELECT * FROM checkpoints ORDER BY superstep").fetchall()
        cutoff = next(row["superstep"] for row in rows if row["metadata"]["step_key"] == "pr_planning")
        for row in rows:
            if row["superstep"] >= cutoff:
                connection.execute("DELETE FROM checkpoint_blobs WHERE channel = '_runtime' AND version = %s", (row["channel_versions"]["_runtime"],))
        connection.execute("DELETE FROM checkpoint_writes WHERE channel = 'pr_planning' AND task_id = 'pr-1:planning'")
        connection.execute("UPDATE review_task_versions SET input_blob = NULL WHERE task_id = 'source:pr-1:files'")
    service.changed = changed
    second = UserLLMReviewNode(service, args, llm).run()
    assert service.searches == 1
    assert service.reads == {1: 2, 2: 1}
    assert llm.calls[("chunk_review", 1)] == (2 if changed else 1)
    assert llm.calls[("pr_review_report", 1)] == (2 if changed else 1)
    assert llm.calls[("chunk_review", 2)] == 1
    assert llm.calls[("pr_review_report", 2)] == 1
    assert second["state"]["_durability"]["input_generation"] == int(changed)
    if changed:
        trace = json.loads(second["outputs"][2].read_text())
        assert any(event["name"] == "version_gc" and event["metadata"]["collected"] for event in trace["events"])
        assert any(event["name"] == "restore" and event["metadata"].get("source_update", {}).get("to_revision") == 2 for event in trace["events"])
    before = llm.calls.copy()
    third = UserLLMReviewNode(service, args, llm).run()
    assert third["report"] == second["report"]
    assert before == llm.calls
    assert service.reads == {1: 2, 2: 1}
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT count(*) AS n FROM review_task_versions WHERE status = 'superseded'").fetchone()["n"] == 0
        checkpoints = connection.execute("SELECT metadata, parent_checkpoint_id FROM checkpoints").fetchall()
        if changed:
            assert len(checkpoints) == 1
            assert checkpoints[0]["metadata"]["gc_anchor"]
            assert checkpoints[0]["parent_checkpoint_id"] is None


def test_checkpoint_replica_repairs_source_without_refetch_or_review(tmp_path, postgres_store, postgres_url):
    args = args_for(tmp_path, postgres_store, postgres_url)
    service, llm = TwoPRs(), CountingLLM()
    first = UserLLMReviewNode(service, args, llm).run()
    before = llm.calls.copy()
    with postgres_store._connect() as connection:
        connection.execute("UPDATE review_task_versions SET input_blob = NULL WHERE task_id = 'source:pr-1:files'")
    service.changed = True  # Must NOT read this when a complete local replica exists.
    second = UserLLMReviewNode(service, args, llm).run()
    assert second["report"] == first["report"]
    assert before == llm.calls
    assert service.reads == {1: 1, 2: 1}
    assert second["state"]["_durability"]["input_generation"] == 0


def test_empty_file_snapshot_is_complete_input(tmp_path, postgres_store, postgres_url):
    class EmptyFiles(TwoPRs):
        def get_change_files(self, number):
            self.reads[number] += 1
            return []
    args = args_for(tmp_path, postgres_store, postgres_url)
    service, llm = EmptyFiles(), CountingLLM()
    UserLLMReviewNode(service, args, llm).run()
    UserLLMReviewNode(service, args, llm).run()
    assert service.reads == {1: 1, 2: 1}
    assert not any(name == "chunk_review" for name, _ in llm.calls)
