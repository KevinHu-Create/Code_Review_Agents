"""Repository context extraction for review triage."""

from __future__ import annotations

from collections import Counter
from typing import Any

from github_ai_review.github_service import GitHubChangeService


def build_repo_context(
    service: GitHubChangeService,
    include_readme: bool = True,
    max_readme_chars: int = 4000,
    max_tree_entries: int = 80,
) -> dict[str, Any]:
    """Fetch bounded README and tree context without loading repository source."""
    context: dict[str, Any] = {
        "readme_excerpt": "",
        "tree_summary": {},
        "tree_entries": [],
        "warnings": [],
    }
    if include_readme:
        try:
            context["readme_excerpt"] = service.get_readme(max_chars=max_readme_chars)
        except Exception as exc:  # noqa: BLE001 - optional context
            context["warnings"].append(f"README unavailable: {exc}")

    try:
        entries = service.get_repository_tree(max_entries=max_tree_entries)
        context["tree_entries"] = entries
        context["tree_summary"] = summarize_tree(entries)
    except Exception as exc:  # noqa: BLE001 - optional context
        context["warnings"].append(f"Repository tree unavailable: {exc}")

    return context


def summarize_tree(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize bounded repository tree metadata."""
    top_level = Counter()
    extensions = Counter()
    directories: list[str] = []
    for item in entries:
        path = str(item.get("path") or "")
        if not path:
            continue
        top_level[path.split("/", 1)[0]] += 1
        if item.get("type") == "tree":
            directories.append(path)
        elif "." in path.rsplit("/", 1)[-1]:
            extensions[path.rsplit(".", 1)[-1]] += 1

    return {
        "top_level_entries": top_level.most_common(20),
        "dominant_extensions": extensions.most_common(10),
        "sample_directories": directories[:30],
    }
