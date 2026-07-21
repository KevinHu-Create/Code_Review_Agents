from github_ai_review.github_service import GitHubChangeService, _github_inclusive_range
from github_ai_review.workflows import _is_bot_user


def test_build_search_query_for_merged_user_month() -> None:
    service = GitHubChangeService("owner/repo")

    query = service.build_search_query(
        {
            "repo": "owner/repo",
            "owner": "alice",
            "status": "merged",
            "after": "2025-03-01",
            "before": "2025-04-01",
        }
    )

    assert "repo:owner/repo" in query
    assert "is:pr" in query
    assert "is:merged" in query
    assert "author:alice" in query
    assert "merged:2025-03-01..2025-03-31" in query


def test_github_inclusive_range_converts_exclusive_before() -> None:
    assert _github_inclusive_range("2025-03-01", "2025-04-01") == "2025-03-01..2025-03-31"


def test_normalize_pull_request_file() -> None:
    service = GitHubChangeService("owner/repo")

    normalized = service._normalize_file(
        {
            "filename": "src/app.py",
            "status": "modified",
            "additions": 10,
            "deletions": 2,
            "changes": 12,
            "patch": "@@ -1 +1 @@",
        }
    ).to_dict()

    assert normalized["filename"] == "src/app.py"
    assert normalized["additions"] == 10
    assert normalized["deletions"] == 2
    assert normalized["changes"] == 12
    assert normalized["patch"] == "@@ -1 +1 @@"


def test_search_changes_marks_status_from_query() -> None:
    class FakeService(GitHubChangeService):
        def _search_pull_requests(self, query: str, limit: int):  # type: ignore[no-untyped-def]
            return [
                {
                    "number": 7,
                    "title": "Fix bug",
                    "body": "Fixes a parsing edge case.",
                    "state": "closed",
                    "user": {"login": "alice"},
                    "html_url": "https://github.com/owner/repo/pull/7",
                    "pull_request": {},
                }
            ]

    service = FakeService("owner/repo")
    changes = service.search_changes({"repo": "owner/repo", "status": "merged"}, limit=1)

    assert changes[0]["status"] == "merged"
    assert changes[0]["description"] == "Fixes a parsing edge case."


def test_is_bot_user_detects_common_bot_logins() -> None:
    assert _is_bot_user("dependabot[bot]") is True
    assert _is_bot_user("github-actions[bot]") is True
    assert _is_bot_user("renovate-bot") is True
    assert _is_bot_user("alice") is False
