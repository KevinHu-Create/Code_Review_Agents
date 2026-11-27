from argparse import Namespace

import pytest

import github_ai_review.nodes as nodes
from github_ai_review.chunking import DuplicateChunkIdError
from github_ai_review.nodes import PRReviewNode, _build_chunk_plan
from tests.support.review_fakes import FakeLLM, FakeService

@pytest.mark.parametrize("ids", [[], ["b", "a", "c"]])
def test_chunk_plan_keeps_every_chunk_in_generation_order(ids) -> None:
    plan = _build_chunk_plan({key: {} for key in ids})
    assert plan["selected_chunk_ids"] == ids
    assert plan["selection_policy"]["generated_chunk_count"] == len(ids)
    assert plan["selection_policy"]["selected_chunk_count"] == len(ids)
    assert plan["selection_policy"]["order"] == "generation_order"
    assert set(plan) == {"selected_chunk_ids", "selection_policy"}


def review_args(workers=2):
    return Namespace(max_chunk_chars=12_000,
                     chunk_review_workers=workers, max_review_retries=0,
                     max_failed_review_tasks=0, review_retry_base_seconds=0)


class RecordingLLM(FakeLLM):
    def __init__(self):
        self.chunks = []
        self.aggregated = []
        self.calls = []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs["name"] == "chunk_review":
            self.chunks.append(kwargs["payload"]["chunk"])
        elif kwargs["name"] == "pr_review_report":
            self.aggregated.extend(kwargs["payload"]["chunk_reviews"])
        return super().complete_json(**kwargs)


@pytest.mark.parametrize("workers", [1, 2])
def test_pr_review_schedules_both_previously_colliding_files(workers):
    service, llm = FakeService(), RecordingLLM()
    change = service.search_changes({}, 10)[0]
    files = [{**service.get_change_files(1)[0], "filename": path}
             for path in ("src/a_b.py", "src_a/b.py")]
    result = PRReviewNode(service, review_args(workers), llm).run({"change": change, "files": files}, {})

    expected = {"pr-1:src/a_b.py:hunk-1", "pr-1:src_a/b.py:hunk-1"}
    assert len(llm.chunks) == len(llm.aggregated) == len(result["chunk_reviews"]) == 2
    assert {chunk["file"] for chunk in llm.chunks} == {file["filename"] for file in files}
    assert {chunk["chunk_id"] for chunk in llm.chunks} == expected
    assert {review["chunk_id"] for review in llm.aggregated} == expected
    policy = result["chunk_plan"]["selection_policy"]
    assert policy["generated_chunk_count"] == policy["selected_chunk_count"] == 2
    assert result["failed_chunk_reviews"] == []


def test_duplicate_ids_abort_before_scheduling_any_review(monkeypatch):
    chunks = [{"chunk_id": "duplicate", "file": path, "patch": "+new"}
              for path in ("src/a.py", "src/b.py")]
    monkeypatch.setattr(nodes, "build_review_chunks", lambda *args, **kwargs: (chunks, []))
    service, llm = FakeService(), RecordingLLM()
    change = service.search_changes({}, 10)[0]
    with pytest.raises(DuplicateChunkIdError, match="Duplicate chunk_id"):
        PRReviewNode(service, review_args(), llm).run({"change": change, "files": []}, {})
    assert llm.chunks == llm.aggregated == []


@pytest.mark.parametrize("workers", [1, 4])
def test_full_review_has_no_scoring_calls_or_sibling_chunk_payload(workers):
    """A 175-chunk PR must not insert an O(chunks) ranking in each request."""
    service = FakeService()
    change = service.search_changes({}, 10)[0]
    template = service.get_change_files(1)[0]
    first_request = None
    for count in (1, 175):
        # Hold PR/file metadata fixed; vary only the remaining patch hunks.
        files = [{**template, "patch": "\n".join(
            f"@@ -{i} +{i} @@\n-old{i}\n+new{i}" for i in range(1, count + 1))}]
        expected, warnings = nodes.build_review_chunks(files, pr_number=1)
        llm = RecordingLLM()
        result = PRReviewNode(service, review_args(workers), llm).run(
            {"change": change, "files": files}, {"readme_excerpt": "fixed context"})
        calls = [call for call in llm.calls if call["name"] == "chunk_review"]
        assert len(calls) == count
        assert len(llm.calls) == count + 1  # N reviews + one aggregation; no pre-review.
        assert result["chunk_plan"]["selected_chunk_ids"] == [c["chunk_id"] for c in expected]
        assert [c["chunk_id"] for c in result["chunk_reviews"]] == [c["chunk_id"] for c in expected]
        assert {c["chunk_id"]: c for c in llm.chunks} == {c["chunk_id"]: c for c in expected}
        assert "triage_result" not in result
        for call in calls:
            assert set(call["payload"]) == {"pull_request", "repository_context", "file_summary", "chunk"}
        current = next(call for call in calls if call["payload"]["chunk"]["chunk_id"] == expected[0]["chunk_id"])
        if first_request is None:
            first_request = current
        else:
            assert current == first_request  # Other 174 chunks add zero request bytes here.
        aggregate = llm.calls[-1]
        assert aggregate["name"] == "pr_review_report"
        assert set(aggregate["payload"]) == {
            "pull_request", "repository_context", "file_summary", "chunk_warnings",
            "chunk_selection_policy", "chunk_reviews", "failed_chunk_reviews"}
        assert aggregate["payload"]["chunk_selection_policy"]["selected_chunk_count"] == count
        assert aggregate["payload"]["chunk_warnings"] == warnings
        assert aggregate["payload"]["failed_chunk_reviews"] == []


def test_all_file_types_get_full_review_without_priority_ordering():
    service, llm = FakeService(), RecordingLLM()
    change = service.search_changes({}, 10)[0]
    paths = ["docs/usage.md", "tests/test_parser.py", "settings.yaml", "src/parser.py"]
    files = [{**service.get_change_files(1)[0], "filename": path} for path in paths]
    result = PRReviewNode(service, review_args(1), llm).run({"change": change, "files": files}, {})
    assert [c["file"] for c in llm.chunks] == paths
    assert len(result["chunk_reviews"]) == len(paths)
