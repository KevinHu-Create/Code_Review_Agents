from github_ai_review.repo_context import build_repo_context, summarize_tree


class FakeService:
    def get_readme(self, max_chars: int = 4000) -> str:
        return "README content"[:max_chars]

    def get_repository_tree(self, max_entries: int = 80):  # type: ignore[no-untyped-def]
        return [
            {"path": "scrapy", "type": "tree"},
            {"path": "scrapy/http/request.py", "type": "blob", "size": 100},
            {"path": "tests/test_request.py", "type": "blob", "size": 50},
        ][:max_entries]


def test_build_repo_context_includes_readme_and_tree_summary() -> None:
    context = build_repo_context(FakeService(), include_readme=True, max_readme_chars=6)

    assert context["readme_excerpt"] == "README"
    assert context["warnings"] == []
    assert context["tree_summary"]["top_level_entries"][0][0] == "scrapy"


def test_summarize_tree_counts_extensions_and_directories() -> None:
    summary = summarize_tree(
        [
            {"path": "src", "type": "tree"},
            {"path": "src/app.py", "type": "blob"},
            {"path": "README.md", "type": "blob"},
        ]
    )

    assert ("src", 2) in summary["top_level_entries"]
    assert ("py", 1) in summary["dominant_extensions"]
    assert "src" in summary["sample_directories"]
