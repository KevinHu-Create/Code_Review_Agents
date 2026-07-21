"""Pure workflow helpers shared by graph, nodes, and compatibility wrappers."""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
from typing import Any

from github_ai_review.github_service import resolve_recent_window
from github_ai_review.models import Summary


def build_query_params(
    args: argparse.Namespace,
    owner: str | None = None,
    period: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Convert CLI args and an optional period into GitHub query parameters."""
    after, before = resolve_date_window(args, period=period)
    params = {
        "repo": args.repo,
        "owner": owner if owner is not None else args.owner,
        "status": args.status,
        "after": after,
        "before": before,
    }
    return {key: value for key, value in params.items() if value not in (None, "")}


def resolve_date_window(args: argparse.Namespace, period: dict[str, str] | None = None) -> tuple[str | None, str | None]:
    """Resolve explicit args, month periods, or recent-day windows."""
    if args.after or args.before:
        return args.after, args.before
    if period:
        return period["after"], period["before"]
    return resolve_recent_window(args.days)


def parse_month_values(values: list[str] | None) -> list[str]:
    """Parse repeated or comma-separated YYYY-MM values."""
    if not values:
        return []
    months: list[str] = []
    for value in values:
        for item in value.split(","):
            month = item.strip()
            if not month:
                continue
            datetime.strptime(month, "%Y-%m")
            months.append(month)
    return months


def month_bounds(month: str) -> tuple[str, str]:
    """Return first day and next-month first day for YYYY-MM."""
    start = datetime.strptime(month, "%Y-%m").date().replace(day=1)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start.isoformat(), end.isoformat()


def summarize_changes(changes_with_lines: list[dict[str, Any]], query_params: dict[str, Any]) -> dict[str, Any]:
    """Aggregate enriched changes into the summary schema."""
    summary = Summary(
        owner=query_params.get("owner"),
        repo=str(query_params["repo"]),
        status=query_params.get("status"),
        after=query_params.get("after"),
        before=query_params.get("before"),
        total_changes=len(changes_with_lines),
        total_files=sum(int(change.get("file_count") or 0) for change in changes_with_lines),
        total_insertions=sum(int(change.get("insertions") or 0) for change in changes_with_lines),
        total_deletions=sum(int(change.get("deletions") or 0) for change in changes_with_lines),
        total_lines=sum(int(change.get("lines") or 0) for change in changes_with_lines),
        large_change_count=sum(1 for change in changes_with_lines if change.get("is_large_change")),
    )
    return summary.to_dict()


def detail_output_path(
    output_dir: Path,
    repo: str,
    owner: object,
    period: dict[str, str] | None,
    summary: dict[str, Any],
) -> Path:
    """Build deterministic detailed CSV output path."""
    repo_part = safe_repo(repo)
    owner_part = str(owner or "all")
    if period and period.get("month"):
        return output_dir / f"github_{repo_part}_{owner_part}_{period['month']}_changes.csv"
    after = summary.get("after") or "latest"
    return output_dir / f"github_{repo_part}_{owner_part}_{after}_changes.csv"


def summary_output_path(
    output_dir: Path,
    repo: str,
    first_month: str | None,
    last_month: str | None = None,
) -> Path:
    """Build deterministic summary CSV output path."""
    repo_part = safe_repo(repo)
    if first_month and last_month:
        return output_dir / f"github_{repo_part}_summary_{first_month}_to_{last_month}.csv"
    if first_month:
        return output_dir / f"github_{repo_part}_summary_{first_month}.csv"
    return output_dir / f"github_{repo_part}_summary.csv"


def safe_repo(repo: str) -> str:
    """Convert OWNER/REPO into a filename-safe token."""
    return repo.replace("/", "_")


def is_bot_user(login: str) -> bool:
    """Detect common GitHub automation users."""
    lowered = login.lower()
    return lowered.endswith("[bot]") or lowered in {"dependabot", "renovate-bot"}
