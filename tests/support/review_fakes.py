"""Deterministic external-service doubles shared by tests."""
from argparse import Namespace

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


def args_for(tmp_path, store, url, **overrides):
    values = dict(repo="owner/repo", owner="alice", status="merged", month=None,
        after="2025-03-01", before="2025-03-08", days=30, limit=10,
        output_dir=str(tmp_path), checkpoint_database_url=url,
        checkpoint_schema=store.schema, all_users=False,
        user_review_workers=2, pr_review_workers=2, chunk_review_workers=2,
        max_review_retries=0, max_failed_review_tasks=2, review_retry_base_seconds=0,
        include_readme_context=True, max_readme_chars=4000, max_chunk_chars=12_000,
        max_subchunks_per_hunk=4, max_file_chunks=20)
    values.update(overrides)
    return Namespace(**values)
