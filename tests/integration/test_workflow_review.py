import json

import pytest

from github_ai_review.nodes import UserLLMReviewBatchNode, UserLLMReviewNode
from tests.support.review_fakes import FakeService, FakeLLM, args_for
from github_ai_review.side_effects import RetryableSideEffectError


@pytest.mark.parametrize("damaged_step", ["pr_review", "pr_planning"])
def test_workflow_blob_fallback_preserves_reviews_and_replans_from_frozen_sources(
    tmp_path, postgres_store, postgres_url, damaged_step
):
    class CountingLLM(FakeLLM):
        def __init__(self):
            self.calls = []

        def complete_json(self, **kwargs):
            self.calls.append(kwargs["name"])
            return super().complete_json(**kwargs)

    class CountingService(FakeService):
        def __init__(self):
            self.searches = 0
            self.file_reads = 0

        def search_changes(self, *args, **kwargs):
            self.searches += 1
            return super().search_changes(*args, **kwargs)

        def get_change_files(self, *args, **kwargs):
            self.file_reads += 1
            return super().get_change_files(*args, **kwargs)

    args = args_for(tmp_path, postgres_store, postgres_url)
    service, llm = CountingService(), CountingLLM()
    first = UserLLMReviewNode(service, args, llm).run()
    with postgres_store._connect() as connection:
        rows = connection.execute("SELECT checkpoint_id, superstep, metadata, channel_versions FROM checkpoints ORDER BY superstep").fetchall()
        cutoff = next(row["superstep"] for row in rows if row["metadata"]["step_key"] == damaged_step)
        for row in rows:
            if row["superstep"] >= cutoff:
                connection.execute("DELETE FROM checkpoint_blobs WHERE channel = 'artifacts' AND version = %s", (row["channel_versions"]["artifacts"],))
    before_calls = list(llm.calls)
    second = UserLLMReviewNode(service, args, llm).run()
    assert second["report"] == first["report"]
    assert second["state"]["artifacts"]["pr_reviews"] == first["state"]["artifacts"]["pr_reviews"]
    assert llm.calls == before_calls
    recovery = second["state"]["execution"]["checkpoint"]["recovery"]
    assert recovery["fallback"] is True
    assert len(recovery["skipped_checkpoints"]) == (4 if damaged_step == "pr_planning" else 3)
    trace = json.loads(second["outputs"][2].read_text())
    assert any(event["category"] == "checkpoint" and event["status"] == "fallback" for event in trace["events"])
    assert service.searches == 1
    assert service.file_reads == 1


def test_user_aggregation_recovery_uses_controller_without_rerunning_chunks(tmp_path, postgres_store, postgres_url):
    class RetryAggregationLLM(FakeLLM):
        def __init__(self):
            self.calls = []

        def complete_json(self, **kwargs):
            name = kwargs["name"]
            self.calls.append(name)
            if name == "user_code_review_report" and self.calls.count(name) == 1:
                raise RetryableSideEffectError(
                    "provider_result_unrecoverable", effect_id="aggregate-effect",
                    action="resubmit", possible_duplicate=True,
                )
            return super().complete_json(**kwargs)

    args = args_for(tmp_path, postgres_store, postgres_url, max_review_retries=1, max_failed_review_tasks=0)
    llm = RetryAggregationLLM()
    result = UserLLMReviewNode(FakeService(), args, llm).run()
    assert llm.calls.count("chunk_review") == 1
    assert llm.calls.count("pr_review_report") == 1
    assert llm.calls.count("user_code_review_report") == 2
    aggregation = result["state"]["execution"]["user_aggregation_thread_pool"]
    assert aggregation["retry_count"] == 1


def test_user_llm_review_node_writes_markdown_and_json(tmp_path, postgres_store, postgres_url) -> None:
    args = args_for(tmp_path, postgres_store, postgres_url, chunk_review_workers=1)

    result = UserLLMReviewNode(FakeService(), args, FakeLLM()).run()  # type: ignore[arg-type]

    assert result["metadata"]["owner"] == "alice"
    assert result["state"]["input"]["owner"] == "alice"
    assert result["state"]["report"]["final"]["risk_level"] == "medium"
    assert len(result["outputs"]) == 3
    assert result["outputs"][0].exists()
    assert "Alice made a small parser fix" in result["outputs"][0].read_text(encoding="utf-8")
    assert result["outputs"][1].exists()
    assert result["outputs"][2].exists()
    output_json = json.loads(result["outputs"][1].read_text(encoding="utf-8"))
    assert output_json["review_plan"]["selection_policy"]["selection"] == "review_all_candidates_deterministic_priority"
    assert output_json["review_plan"]["selection_policy"]["llm_scoring"] is False
    assert output_json["review_plan"]["ranked_pull_request_summaries"][0]["rank"] == 1
    assert output_json["review_plan"]["ranked_pull_request_summaries"][0]["scoring_method"] == "deterministic_pr_metadata"
    assert output_json["review_plan"]["selected_count"] == output_json["review_plan"]["candidate_count"]
    assert output_json["state"]["plan"]["review_plan"] == output_json["review_plan"]
    assert output_json["pr_reviews"][0]["pr_report"]["risk_level"] == "high"
    assert output_json["pr_reviews"][0]["pr_report"]["recommendation"] == "needs_human_review"
    assert output_json["pr_reviews"][0]["triage_result"]["selection_policy"]["selection"] == "review_all_generated_chunks_deterministic_priority"
    assert output_json["pr_reviews"][0]["triage_result"]["selection_policy"]["llm_scoring"] is False
    assert output_json["pr_reviews"][0]["triage_result"]["ranked_chunk_summaries"][0]["rank"] == 1
    trace_json = json.loads(result["outputs"][2].read_text(encoding="utf-8"))
    assert trace_json["metrics"]["total_prs"] == 1
    assert trace_json["metrics"]["reviewed_prs"] == 1
    assert trace_json["metrics"]["failed_prs"] == 0
    assert trace_json["metrics"]["reviewed_chunks"] == 1
    assert trace_json["metrics"]["success_rate"] == 1.0
    assert output_json["state"]["execution"]["run_trace"]["metrics"]["total_prs"] == 1
    assert result["state"]["execution"]["checkpoint"]["enabled"] is True
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT COUNT(*) AS count FROM checkpoints").fetchone()["count"] >= 5
        assert connection.execute("SELECT COUNT(*) AS count FROM checkpoint_writes").fetchone()["count"] >= 3


def test_user_llm_review_node_overwrites_deterministic_outputs(tmp_path, postgres_store, postgres_url) -> None:
    args = args_for(tmp_path, postgres_store, postgres_url, chunk_review_workers=1)
    node = UserLLMReviewNode(FakeService(), args, FakeLLM())  # type: ignore[arg-type]

    first = node.run()
    for output in first["outputs"]:
        output.write_text("stale content", encoding="utf-8")

    second = node.run()

    review_files = sorted((tmp_path / "reviews").glob("*"))
    assert review_files == sorted(second["outputs"])
    assert len(review_files) == 3
    assert not list((tmp_path / "reviews").glob("*.tmp"))
    assert "stale content" not in second["outputs"][0].read_text(encoding="utf-8")
    assert first["state"]["input"]["thread_id"] == second["state"]["input"]["thread_id"]
    assert first["state"]["input"]["run_id"] != second["state"]["input"]["run_id"]
    assert second["state"]["execution"]["checkpoint"]["resumed"] is True


def test_user_llm_review_batch_node_filters_bots_and_writes_batch_json(tmp_path, postgres_store, postgres_url) -> None:
    args = args_for(tmp_path, postgres_store, postgres_url, owner=None, all_users=True, include_bots=False, chunk_review_workers=1)

    result = UserLLMReviewBatchNode(FakeService(), args, FakeLLM()).run()  # type: ignore[arg-type]

    assert len(result["reports"]) == 1
    assert result["failed_user_reviews"] == []
    assert result["user_review_thread_pool"]["success_count"] == 1
    assert any(path.name.endswith("_batch.json") for path in result["outputs"])
