import json
from argparse import Namespace

from github_ai_review.nodes import UserLLMReviewBatchNode, UserLLMReviewNode, _select_all_reviewable_chunk_ids


class FakeService:
    def clone(self):  # type: ignore[no-untyped-def]
        return self

    def discover_users(self, query_params, limit: int):  # type: ignore[no-untyped-def]
        return ["alice", "dependabot[bot]"]

    def search_changes(self, query_params, limit: int):  # type: ignore[no-untyped-def]
        return [
            {
                "repo": "owner/repo",
                "number": 1,
                "owner": "alice",
                "title": "Fix parser",
                "description": "Fix parser edge case.",
                "status": "merged",
                "url": "https://github.com/owner/repo/pull/1",
            }
        ]

    def get_change_files(self, pr_number: int):  # type: ignore[no-untyped-def]
        return [
            {
                "filename": "src/parser.py",
                "status": "modified",
                "additions": 2,
                "deletions": 1,
                "changes": 3,
                "patch": "@@ -1 +1 @@\n-old\n+new",
            }
        ]

    def get_readme(self, max_chars: int = 4000) -> str:
        return "Example parser library README."[:max_chars]

    def get_repository_tree(self, max_entries: int = 80):  # type: ignore[no-untyped-def]
        return [{"path": "src", "type": "tree"}, {"path": "src/parser.py", "type": "blob", "size": 100}]


class FakeLLM:
    def complete_json(self, *, name, schema, instructions, payload, max_output_tokens):  # type: ignore[no-untyped-def]
        if name == "pr_lightweight_review":
            return {
                "pr_number": 1,
                "summary": "Parser edge-case PR.",
                "score": 0.91,
                "risk_level": "medium",
                "reason": "Core parser file changed.",
                "key_files": ["src/parser.py"],
                "recommended_focus": ["Parser behavior"],
            }
        if name == "chunk_lightweight_review":
            return {
                "chunk_id": payload["chunk_summary"]["chunk_id"],
                "summary": "Parser hunk changes behavior.",
                "score": 0.91,
                "risk_level": "medium",
                "reason": "Core parser change",
                "focus_areas": ["Parser edge case"],
            }
        if name == "chunk_review":
            return {
                "chunk_id": "pr-1:src_parser.py:hunk-1",
                "summary": "Small parser update.",
                "findings": [],
                "test_notes": "Check parser edge-case tests.",
                "confidence": "medium",
            }
        if name == "pr_review_report":
            return {
                "pr_number": 1,
                "title": "Fix parser",
                "summary": "The PR updates parser behavior for one edge case.",
                "risk_level": "high",
                "risk_rationale": "Parser behavior changes can affect callers.",
                "module_impact": [{"module": "src/parser.py", "impact": "Parser behavior changed.", "risk": "medium"}],
                "findings": [],
                "test_assessment": "Tests should cover the edge case.",
                "review_coverage": "Reviewed the selected parser chunk.",
                "recommendation": "approve",
            }
        return {
            "overall_summary": "Alice made a small parser fix.",
            "project_context": "The repository appears to be a parser library.",
            "change_intent": "The PR updates parser behavior for an edge case.",
            "risk_level": "medium",
            "risk_rationale": "Parser behavior changes can affect callers.",
            "reviewed_prs": [1],
            "key_changes": ["Updated parser behavior."],
            "module_impact": [{"module": "src/parser.py", "impact": "Parser behavior changed.", "risk": "medium"}],
            "findings": [],
            "test_assessment": "Tests should cover the edge case.",
            "reviewed_evidence": ["src/parser.py hunk-1"],
            "open_questions": ["Is the edge case covered by regression tests?"],
            "contribution_summary": "Focused parser maintenance contribution.",
            "recommendation": "needs_human_review",
        }


def test_user_llm_review_node_writes_markdown_and_json(tmp_path) -> None:
    args = Namespace(
        repo="owner/repo",
        owner="alice",
        status="merged",
        month=None,
        after="2025-03-01",
        before="2025-03-08",
        days=30,
        limit=10,
        output_dir=str(tmp_path),
        all_users=False,
        max_review_prs=1,
        max_review_chunks=2,
        min_pr_review_score=0.55,
        min_review_score=0.55,
        user_review_workers=2,
        pr_review_workers=2,
        chunk_score_workers=2,
        max_review_retries=0,
        max_failed_review_tasks=2,
        review_retry_base_seconds=0,
        include_readme_context=True,
        max_readme_chars=4000,
        max_chunk_chars=12_000,
        max_subchunks_per_hunk=4,
        max_file_chunks=20,
    )

    result = UserLLMReviewNode(FakeService(), args, FakeLLM()).run()  # type: ignore[arg-type]

    assert result["metadata"]["owner"] == "alice"
    assert len(result["outputs"]) == 2
    assert result["outputs"][0].exists()
    assert "Alice made a small parser fix" in result["outputs"][0].read_text(encoding="utf-8")
    assert result["outputs"][1].exists()
    output_json = json.loads(result["outputs"][1].read_text(encoding="utf-8"))
    assert output_json["review_plan"]["selection_policy"]["selection"] == "review_all_candidates_score_priority"
    assert output_json["review_plan"]["ranked_pull_request_summaries"][0]["rank"] == 1
    assert output_json["review_plan"]["selected_count"] == output_json["review_plan"]["candidate_count"]
    assert output_json["pr_reviews"][0]["pr_report"]["risk_level"] == "high"
    assert output_json["pr_reviews"][0]["pr_report"]["recommendation"] == "needs_human_review"
    assert output_json["pr_reviews"][0]["triage_result"]["selection_policy"]["selection"] == "review_all_chunks_score_priority"
    assert output_json["pr_reviews"][0]["triage_result"]["ranked_chunk_summaries"][0]["rank"] == 1


def test_user_llm_review_node_overwrites_deterministic_outputs(tmp_path) -> None:
    args = Namespace(
        repo="owner/repo",
        owner="alice",
        status="merged",
        month=None,
        after="2025-03-01",
        before="2025-03-08",
        days=30,
        limit=10,
        output_dir=str(tmp_path),
        all_users=False,
        max_review_prs=1,
        max_review_chunks=2,
        min_pr_review_score=0.55,
        min_review_score=0.55,
        user_review_workers=2,
        pr_review_workers=2,
        chunk_score_workers=2,
        max_review_retries=0,
        max_failed_review_tasks=2,
        review_retry_base_seconds=0,
        include_readme_context=True,
        max_readme_chars=4000,
        max_chunk_chars=12_000,
        max_subchunks_per_hunk=4,
        max_file_chunks=20,
    )
    node = UserLLMReviewNode(FakeService(), args, FakeLLM())  # type: ignore[arg-type]

    first = node.run()
    for output in first["outputs"]:
        output.write_text("stale content", encoding="utf-8")

    second = node.run()

    review_files = sorted((tmp_path / "reviews").glob("*"))
    assert review_files == sorted(second["outputs"])
    assert len(review_files) == 2
    assert not list((tmp_path / "reviews").glob("*.tmp"))
    assert "stale content" not in second["outputs"][0].read_text(encoding="utf-8")


def test_user_llm_review_batch_node_filters_bots_and_writes_batch_json(tmp_path) -> None:
    args = Namespace(
        repo="owner/repo",
        owner=None,
        status="merged",
        month=None,
        after="2025-03-01",
        before="2025-03-08",
        days=30,
        limit=10,
        output_dir=str(tmp_path),
        all_users=True,
        include_bots=False,
        max_review_prs=1,
        max_review_chunks=2,
        min_pr_review_score=0.55,
        min_review_score=0.55,
        user_review_workers=2,
        pr_review_workers=2,
        chunk_score_workers=2,
        max_review_retries=0,
        max_failed_review_tasks=2,
        review_retry_base_seconds=0,
        include_readme_context=True,
        max_readme_chars=4000,
        max_chunk_chars=12_000,
        max_subchunks_per_hunk=4,
        max_file_chunks=20,
    )

    result = UserLLMReviewBatchNode(FakeService(), args, FakeLLM()).run()  # type: ignore[arg-type]

    assert len(result["reports"]) == 1
    assert result["failed_user_reviews"] == []
    assert result["user_review_thread_pool"]["success_count"] == 1
    assert any(path.name.endswith("_batch.json") for path in result["outputs"])


def test_select_all_reviewable_chunk_ids_keeps_all_chunks_in_priority_order() -> None:
    selected = _select_all_reviewable_chunk_ids(
        ranked_items=[
            {"chunk_id": "b", "score": 0.9},
            {"chunk_id": "a", "score": 0.4},
        ],
        chunks_by_id={"a": {}, "b": {}, "c": {}},
    )

    assert selected == ["b", "a", "c"]
