from github_ai_review.context_builder import build_pr_review_context


def test_build_pr_review_context_includes_metadata_and_patch() -> None:
    context = build_pr_review_context(
        {
            "repo": "owner/repo",
            "number": 7,
            "owner": "alice",
            "title": "Fix bug",
            "description": "This PR fixes a boundary condition in request handling.",
            "status": "merged",
            "url": "https://github.com/owner/repo/pull/7",
        },
        [
            {
                "filename": "src/app.py",
                "status": "modified",
                "additions": 2,
                "deletions": 1,
                "changes": 3,
                "patch": "@@ -1 +1 @@\n-old\n+new",
            }
        ],
    )

    assert "# Pull Request Review Context" in context
    assert "- Repository: owner/repo" in context
    assert "This PR fixes a boundary condition" in context
    assert "| src/app.py | modified | 2 | 1 | 3 |" in context
    assert "+new" in context


def test_build_pr_review_context_truncates_patch_budget() -> None:
    context = build_pr_review_context(
        {"repo": "owner/repo", "number": 7},
        [{"filename": "src/app.py", "status": "modified", "additions": 10, "deletions": 0, "changes": 10, "patch": "a" * 50}],
        max_patch_chars=10,
    )

    assert "Context truncated" in context


def test_build_pr_review_context_handles_missing_description() -> None:
    context = build_pr_review_context({"repo": "owner/repo", "number": 7}, [])

    assert "_No PR description provided._" in context
