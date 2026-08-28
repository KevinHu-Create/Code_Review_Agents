"""GitHub REST retrieval and enrichment service."""

from __future__ import annotations

import base64
import logging
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from typing import Any, ContextManager

import requests

from github_ai_review.models import LineInfo, PullRequestFile
from github_ai_review.tracing import ReviewRunTrace

LOGGER = logging.getLogger(__name__)
GITHUB_API_URL = "https://api.github.com"
LARGE_CHANGE_THRESHOLD = 10_000


class GitHubChangeService:
    """Business service for GitHub PR search, normalization, and enrichment."""

    def __init__(
        self,
        repo: str,
        token: str | None = None,
        session: requests.Session | None = None,
        api_url: str = GITHUB_API_URL,
        large_change_threshold: int = LARGE_CHANGE_THRESHOLD,
        trace: ReviewRunTrace | None = None,
    ) -> None:
        self.repo = repo
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.session = session or requests.Session()
        self.large_change_threshold = large_change_threshold
        self.trace = trace
        self.session.headers.update(
            {
                "Accept": "application/vnd.github+json",
                "User-Agent": "github-ai-review-pipeline",
                "X-GitHub-Api-Version": "2022-11-28",
            }
        )
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"

    def clone(self) -> "GitHubChangeService":
        """Create an equivalent service with an independent HTTP session."""
        return GitHubChangeService(
            repo=self.repo,
            token=self.token,
            api_url=self.api_url,
            large_change_threshold=self.large_change_threshold,
            trace=self.trace,
        )

    def set_trace(self, trace: ReviewRunTrace | None) -> None:
        self.trace = trace

    def test_connection(self) -> bool:
        with self._github_span("test_connection", {"repo": self.repo}):
            response = self.session.get(f"{self.api_url}/repos/{self.repo}", timeout=30)
            response.raise_for_status()
        LOGGER.info("GitHub REST connection check succeeded for %s", self.repo)
        return True

    def build_search_query(self, query_params: dict[str, Any]) -> str:
        """Build a GitHub issue-search query for PR discovery."""
        parts = [f"repo:{query_params.get('repo', self.repo)}", "is:pr"]

        status = query_params.get("status")
        if status == "merged":
            parts.append("is:merged")
        elif status == "open":
            parts.append("is:open")
        elif status == "closed":
            parts.append("is:closed")

        owner = query_params.get("owner") or query_params.get("author")
        if owner:
            parts.append(f"author:{owner}")

        after = query_params.get("after")
        before = query_params.get("before")
        if after or before:
            qualifier = "merged" if status == "merged" else "created"
            parts.append(f"{qualifier}:{_github_inclusive_range(after, before)}")

        return " ".join(parts)

    def search_changes(self, query_params: dict[str, Any], limit: int) -> list[dict[str, Any]]:
        """Search pull requests and return normalized lightweight metadata only."""
        query = self.build_search_query(query_params)
        LOGGER.info("Searching GitHub PRs: %s", query)
        with self._github_span("search_changes", {"query": query, "limit": limit}):
            raw_items = self._search_pull_requests(query, limit)
            changes = [self._normalize_pr(item) for item in raw_items]
            if query_params.get("status") and query_params.get("status") != "all":
                for change in changes:
                    change["status"] = query_params["status"]
        LOGGER.info("Search returned %s normalized PRs", len(changes))
        return changes

    def _search_pull_requests(self, query: str, limit: int) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        remaining = max(limit, 0)
        while remaining > 0:
            per_page = min(100, remaining)
            response = self.session.get(
                f"{self.api_url}/search/issues",
                params={"q": query, "per_page": per_page, "page": page},
                timeout=60,
            )
            response.raise_for_status()
            payload = response.json()
            page_items = payload.get("items", [])
            items.extend(page_items)
            if len(page_items) < per_page:
                break
            remaining -= len(page_items)
            page += 1
        return items[:limit]

    def get_pull_request(self, pr_number: int) -> dict[str, Any]:
        """Fetch one pull request and normalize it to the common change schema."""
        with self._github_span("get_pull_request", {"pr_number": pr_number}):
            response = self.session.get(f"{self.api_url}/repos/{self.repo}/pulls/{pr_number}", timeout=60)
            response.raise_for_status()
            return self._normalize_pr(response.json())

    def get_change_files(self, pr_number: int) -> list[dict[str, Any]]:
        """Fetch normalized file-level data for one pull request."""
        with self._github_span("get_change_files", {"pr_number": pr_number}):
            files: list[dict[str, Any]] = []
            page = 1
            while True:
                response = self.session.get(
                    f"{self.api_url}/repos/{self.repo}/pulls/{pr_number}/files",
                    params={"per_page": 100, "page": page},
                    timeout=60,
                )
                response.raise_for_status()
                page_items = response.json()
                files.extend(self._normalize_file(item).to_dict() for item in page_items)
                if len(page_items) < 100:
                    break
                page += 1
            return files

    def get_change_lines(self, pr_number: int) -> dict[str, int]:
        files = self.get_change_files(pr_number)
        line_info = LineInfo(
            insertions=sum(int(item.get("additions") or 0) for item in files),
            deletions=sum(int(item.get("deletions") or 0) for item in files),
        )
        return line_info.to_dict()

    def enrich_changes_with_lines(self, changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Add file and line statistics to normalized PR metadata."""
        enriched: list[dict[str, Any]] = []
        total = len(changes)
        for index, change in enumerate(changes, start=1):
            pr_number = change.get("number")
            if pr_number in (None, ""):
                raise ValueError(f"Cannot enrich PR without number: {change}")

            LOGGER.info("Fetching file stats for PR #%s (%s/%s)", pr_number, index, total)
            files = self.get_change_files(int(pr_number))
            insertions = sum(int(item.get("additions") or 0) for item in files)
            deletions = sum(int(item.get("deletions") or 0) for item in files)
            lines = insertions + deletions
            item = dict(change)
            item.update(
                {
                    "file_count": len(files),
                    "insertions": insertions,
                    "deletions": deletions,
                    "lines": lines,
                    "is_large_change": lines >= self.large_change_threshold,
                }
            )
            enriched.append(item)
        return enriched

    def discover_users(self, query_params: dict[str, Any], limit: int) -> list[str]:
        """Discover PR authors for a repo and period."""
        params = dict(query_params)
        params.pop("owner", None)
        params.pop("author", None)
        changes = self.search_changes(params, limit=limit)
        users = sorted({str(change["owner"]) for change in changes if change.get("owner")})
        LOGGER.info("Discovered %s users", len(users))
        return users

    def get_readme(self, max_chars: int = 4000) -> str:
        """Fetch a bounded README excerpt through GitHub REST."""
        with self._github_span("get_readme", {"max_chars": max_chars}):
            response = self.session.get(f"{self.api_url}/repos/{self.repo}/readme", timeout=60)
            response.raise_for_status()
            payload = response.json()
            content = payload.get("content") or ""
            if payload.get("encoding") == "base64":
                text = base64.b64decode(content).decode("utf-8", errors="replace")
            else:
                text = str(content)
            return text[: max(max_chars, 0)]

    def get_repository_tree(self, max_entries: int = 80) -> list[dict[str, Any]]:
        """Fetch a bounded recursive repository tree from the default branch."""
        with self._github_span("get_repository_tree", {"max_entries": max_entries}):
            repo_response = self.session.get(f"{self.api_url}/repos/{self.repo}", timeout=60)
            repo_response.raise_for_status()
            default_branch = repo_response.json().get("default_branch", "master")

            branch_response = self.session.get(f"{self.api_url}/repos/{self.repo}/branches/{default_branch}", timeout=60)
            branch_response.raise_for_status()
            tree_sha = branch_response.json()["commit"]["commit"]["tree"]["sha"]

            tree_response = self.session.get(
                f"{self.api_url}/repos/{self.repo}/git/trees/{tree_sha}",
                params={"recursive": "1"},
                timeout=60,
            )
            tree_response.raise_for_status()
            tree = tree_response.json().get("tree", [])
            return [
                {
                    "path": item.get("path"),
                    "type": item.get("type"),
                    "size": item.get("size"),
                }
                for item in tree[:max_entries]
            ]

    def _github_span(self, name: str, metadata: dict[str, Any] | None = None) -> ContextManager[None]:
        if not self.trace:
            return nullcontext()
        return self.trace.span(category="github", name=name, metadata=metadata)

    def _normalize_pr(self, raw: dict[str, Any]) -> dict[str, Any]:
        user = raw.get("user") or {}
        pull_request = raw.get("pull_request") or {}
        number = raw.get("number")
        return {
            "repo": self.repo,
            "owner": user.get("login"),
            "number": number,
            "change_id": str(number) if number is not None else None,
            "title": raw.get("title"),
            "subject": raw.get("title"),
            "description": raw.get("body") or "",
            "state": raw.get("state"),
            "status": "merged" if raw.get("merged_at") or pull_request.get("merged_at") else raw.get("state"),
            "created_at": raw.get("created_at"),
            "updated_at": raw.get("updated_at"),
            "closed_at": raw.get("closed_at"),
            "merged_at": raw.get("merged_at") or pull_request.get("merged_at"),
            "url": raw.get("html_url"),
        }

    @staticmethod
    def _normalize_file(raw: dict[str, Any]) -> PullRequestFile:
        return PullRequestFile(
            filename=str(raw.get("filename") or ""),
            status=raw.get("status"),
            additions=int(raw.get("additions") or 0),
            deletions=int(raw.get("deletions") or 0),
            changes=int(raw.get("changes") or 0),
            patch=raw.get("patch"),
            previous_filename=raw.get("previous_filename"),
        )


def _github_inclusive_range(after: str | None, before: str | None) -> str:
    """Convert internal [after, before) dates to GitHub's inclusive date range."""
    start = after or "*"
    if before:
        end_date = datetime.strptime(before, "%Y-%m-%d").date() - timedelta(days=1)
        end = end_date.isoformat()
    else:
        end = "*"
    return f"{start}..{end}"


def resolve_recent_window(days: int) -> tuple[str, str]:
    today = date.today()
    return (today - timedelta(days=max(days, 1))).isoformat(), today.isoformat()
