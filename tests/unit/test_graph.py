from argparse import Namespace

import pytest

from github_ai_review.graph import GitHubAIReviewGraph
from github_ai_review.workflow_utils import is_bot_user, month_bounds, parse_month_values, safe_repo


class FakeService:
    def __init__(self) -> None:
        self.repo = "owner/repo"

    def get_pull_request(self, pr_number: int):  # type: ignore[no-untyped-def]
        return {
            "repo": "owner/repo",
            "number": pr_number,
            "owner": "alice",
            "title": "Fix bug",
            "description": "Fixes a bug.",
        }

    def get_change_files(self, pr_number: int):  # type: ignore[no-untyped-def]
        return [
            {
                "filename": "src/app.py",
                "status": "modified",
                "additions": 1,
                "deletions": 1,
                "changes": 2,
                "patch": "@@ -1 +1 @@\n-old\n+new",
            }
        ]

    def search_changes(self, query_params, limit: int):  # type: ignore[no-untyped-def]
        return [{"number": 1, "owner": query_params.get("owner"), "repo": "owner/repo"}]

    def enrich_changes_with_lines(self, changes):  # type: ignore[no-untyped-def]
        enriched = []
        for change in changes:
            item = dict(change)
            item.update(
                {
                    "file_count": 1,
                    "insertions": 1,
                    "deletions": 1,
                    "lines": 2,
                    "is_large_change": False,
                }
            )
            enriched.append(item)
        return enriched

    def discover_users(self, query_params, limit: int):  # type: ignore[no-untyped-def]
        return ["alice", "dependabot[bot]"]


def _args(tmp_path, **overrides):  # type: ignore[no-untyped-def]
    values = {
        "repo": "owner/repo",
        "owner": None,
        "status": "merged",
        "month": None,
        "after": "2025-03-01",
        "before": "2025-04-01",
        "days": 30,
        "limit": 10,
        "output_dir": str(tmp_path),
        "all_users": False,
        "include_bots": False,
        "pr": None,
        "review": False,
        "openai_api_key": "sk-test",
        "review_model": "gpt-4o",
        "user_review_workers": 2,
        "pr_review_workers": 2,
        "max_review_retries": 0,
        "max_failed_review_tasks": 2,
        "review_retry_base_seconds": 0,
        "include_readme_context": True,
        "max_readme_chars": 4000,
        "max_patch_chars": 60_000,
        "max_chunk_chars": 12_000,
    }
    values.update(overrides)
    return Namespace(**values)


def test_graph_runs_single_pr_context(tmp_path) -> None:
    graph = GitHubAIReviewGraph(FakeService(), _args(tmp_path, pr=7))  # type: ignore[arg-type]

    result = graph.run()

    assert result.mode == "single_pr_context"
    assert len(result.outputs) == 1
    assert result.outputs[0].exists()
    assert "Fixes a bug." in result.outputs[0].read_text(encoding="utf-8")


def test_graph_runs_all_users_period_and_filters_bots(tmp_path) -> None:
    graph = GitHubAIReviewGraph(FakeService(), _args(tmp_path, all_users=True))  # type: ignore[arg-type]

    result = graph.run()

    assert result.mode == "period_contribution_analysis"
    assert len(result.summaries) == 1
    assert result.summaries[0]["owner"] == "alice"
    assert (tmp_path / "github_owner_repo_alice_2025-03-01_changes.csv").exists()
    assert (tmp_path / "github_owner_repo_summary.csv").exists()


def test_graph_month_helpers() -> None:
    assert parse_month_values(["2025-03,2025-04"]) == ["2025-03", "2025-04"]
    assert month_bounds("2025-12") == ("2025-12-01", "2026-01-01")
    assert safe_repo("owner/repo") == "owner_repo"
    assert is_bot_user("github-actions[bot]") is True


@pytest.mark.parametrize("all_users", [False, True])
def test_graph_forwards_provider_configuration_to_review_client(tmp_path, monkeypatch, all_users):
    captured = {}
    client = object()

    def make_client(**kwargs):
        captured.update(kwargs)
        return client

    class FakeReviewNode:
        def __init__(self, service, args, llm_client):
            assert llm_client is client

        def run(self):
            return {"outputs": [], "report": {}, "reports": []}

    monkeypatch.setattr("github_ai_review.graph.OpenAIReviewClient", make_client)
    monkeypatch.setattr("github_ai_review.graph.UserLLMReviewNode", FakeReviewNode)
    monkeypatch.setattr("github_ai_review.graph.UserLLMReviewBatchNode", FakeReviewNode)
    args = _args(
        tmp_path, review=True, all_users=all_users,
        llm_provider="nvidia", llm_api_key="nvidia-test-key",
        llm_base_url="https://integrate.api.nvidia.com/v1",
        review_model="moonshotai/kimi-k3", llm_reasoning_effort="max",
        llm_max_output_tokens=16384, llm_timeout_seconds=300,
        llm_max_concurrency=0, llm_requests_per_minute=40,
    )
    result = GitHubAIReviewGraph(FakeService(), args).run()
    assert result.mode == ("multi_user_llm_review" if all_users else "user_llm_review")
    assert captured == {
        "api_key": "nvidia-test-key", "model": "moonshotai/kimi-k3",
        "provider": "nvidia", "base_url": "https://integrate.api.nvidia.com/v1",
        "reasoning_effort": "max", "max_output_tokens": 16384,
        "timeout_seconds": 300, "input_cost_per_1m": 0.0, "output_cost_per_1m": 0.0,
        "max_concurrency": 0, "requests_per_minute": 40,
        "backoff_base_seconds": 2, "backoff_max_seconds": 60,
    }


@pytest.mark.parametrize(("provider", "expected_key"), [(None, "sk-test"), ("nvidia", None)])
def test_graph_legacy_namespaces_preserve_openai_without_cross_provider_key_fallback(
    tmp_path, monkeypatch, provider, expected_key
):
    captured = {}

    def make_client(**kwargs):
        captured.update(kwargs)
        return object()

    class FakeReviewNode:
        def __init__(self, *args):
            pass

        def run(self):
            return {"outputs": [], "report": {}}

    monkeypatch.setattr("github_ai_review.graph.OpenAIReviewClient", make_client)
    monkeypatch.setattr("github_ai_review.graph.UserLLMReviewNode", FakeReviewNode)
    args = _args(tmp_path, review=True)
    if provider is not None:
        args.llm_provider = provider
    GitHubAIReviewGraph(FakeService(), args).run()
    assert captured["api_key"] == expected_key
    assert captured["provider"] == (provider or "openai")
    assert captured["base_url"] is None
    assert captured["reasoning_effort"] is None
    assert captured["max_output_tokens"] is None
    assert captured["timeout_seconds"] == 300
