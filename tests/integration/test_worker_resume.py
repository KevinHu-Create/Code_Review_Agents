from argparse import Namespace


from github_ai_review.nodes import PRReviewNode
from github_ai_review.persistence import CheckpointRun


def test_pr_resume_only_reexecutes_failed_chunk(postgres_store) -> None:
    store = postgres_store
    calls: list[str] = []
    failed_once = False

    class FlakyChunkLLM:
        def complete_json(self, *, name, schema, instructions, payload, max_output_tokens):  # type: ignore[no-untyped-def]
            nonlocal failed_once
            if name == "chunk_review":
                chunk_id = payload["chunk"]["chunk_id"]
                calls.append(chunk_id)
                if chunk_id.endswith("hunk-2") and not failed_once:
                    failed_once = True
                    raise RuntimeError("chunk failed")
                return {
                    "chunk_id": chunk_id,
                    "summary": "reviewed",
                    "findings": [],
                    "test_notes": "none",
                    "confidence": "high",
                }
            return {
                "pr_number": 1,
                "title": "Two hunks",
                "summary": "partial or complete",
                "risk_level": "low",
                "risk_rationale": "small",
                "module_impact": [],
                "findings": [],
                "test_assessment": "ok",
                "review_coverage": "available chunks",
                "recommendation": "approve",
            }

    class Service:
        def get_change_files(self, pr_number: int):  # type: ignore[no-untyped-def]
            raise AssertionError("candidate already contains files")

    args = Namespace(
        max_chunk_chars=12_000,
        max_subchunks_per_hunk=4,
        max_file_chunks=20,
        chunk_review_workers=1,
        max_review_retries=0,
        max_failed_review_tasks=2,
        review_retry_base_seconds=0,
        review_attempt_timeout_seconds=0,
        review_model="model",
    )
    change = {"repo": "owner/repo", "number": 1, "title": "Two hunks", "owner": "alice"}
    files = [
        {
            "filename": "src/app.py",
            "status": "modified",
            "additions": 2,
            "deletions": 2,
            "changes": 4,
            "patch": "@@ -1 +1 @@\n-old\n+new\n@@ -10 +10 @@\n-before\n+after",
        }
    ]
    candidate = {"change": change, "pull_request": {"number": 1}, "files": files}
    first_run = CheckpointRun(store, "thread", "run-1", {"job": "review"})
    first_checkpoint = first_run.start_step(
        state={"input": {}},
        step_key="pr_review",
        next_nodes=["pr_review"],
        task_ids=["pr-1:review"],
    )
    first_result = PRReviewNode(  # type: ignore[arg-type]
        Service(), args, FlakyChunkLLM(), first_run, first_checkpoint
    ).run(candidate, {})
    assert len(first_result["failed_chunk_reviews"]) == 1

    second_run = CheckpointRun(store, "thread", "run-2", {"job": "review"})
    second_checkpoint = second_run.start_step(
        state={"input": {}},
        step_key="pr_review",
        next_nodes=["pr_review"],
        task_ids=["pr-1:review"],
    )
    second_result = PRReviewNode(  # type: ignore[arg-type]
        Service(), args, FlakyChunkLLM(), second_run, second_checkpoint
    ).run(candidate, {})

    assert second_result["failed_chunk_reviews"] == []
    assert sum(chunk_id.endswith("hunk-1") for chunk_id in calls) == 1
    assert sum(chunk_id.endswith("hunk-2") for chunk_id in calls) == 2
    assert (
        second_result["chunk_review_thread_pool"]["controller"]["recovered_successes"]
        == 1
    )
