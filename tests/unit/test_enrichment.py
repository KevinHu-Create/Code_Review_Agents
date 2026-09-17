from github_ai_review.github_service import GitHubChangeService


class MockService(GitHubChangeService):
    def __init__(self) -> None:
        super().__init__("owner/repo")

    def get_change_files(self, pr_number: int):  # type: ignore[no-untyped-def]
        if pr_number == 1:
            return [
                {"filename": "src/app.py", "additions": 20, "deletions": 5, "changes": 25},
                {"filename": "tests/test_app.py", "additions": 10, "deletions": 0, "changes": 10},
            ]
        return [{"filename": "large.py", "additions": 8000, "deletions": 2000, "changes": 10000}]


def test_enrich_changes_with_lines() -> None:
    service = MockService()

    enriched = service.enrich_changes_with_lines([{"number": 1, "owner": "alice", "repo": "owner/repo"}])

    assert enriched[0]["file_count"] == 2
    assert enriched[0]["insertions"] == 30
    assert enriched[0]["deletions"] == 5
    assert enriched[0]["lines"] == 35
    assert enriched[0]["is_large_change"] is False


def test_large_change_threshold_is_inclusive() -> None:
    service = MockService()

    enriched = service.enrich_changes_with_lines([{"number": 2}])

    assert enriched[0]["lines"] == 10000
    assert enriched[0]["is_large_change"] is True
