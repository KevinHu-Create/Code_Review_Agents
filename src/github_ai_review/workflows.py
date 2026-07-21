"""Compatibility wrappers around node-based workflow execution."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from github_ai_review.github_service import GitHubChangeService
from github_ai_review.nodes import ContributionAnalysisNode, SinglePRContextNode
from github_ai_review.workflow_utils import (
    build_query_params,
    detail_output_path,
    is_bot_user,
    month_bounds,
    parse_month_values,
    resolve_date_window,
    safe_repo,
    summarize_changes,
    summary_output_path,
)


def process_single_pull_request(service: GitHubChangeService, args: argparse.Namespace) -> Path:
    """Generate a dry-run context package for one PR."""
    return SinglePRContextNode(service, args).run()


def process_single_user(
    service: GitHubChangeService,
    args: argparse.Namespace,
    owner: str | None = None,
    period: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Process one GitHub PR author and one time window."""
    return ContributionAnalysisNode(service, args).process_single_user(owner=owner, period=period)


def process_user_for_months(service: GitHubChangeService, args: argparse.Namespace) -> list[dict[str, Any]]:
    """Process explicit month windows, or one resolved date window if no month is supplied."""
    return ContributionAnalysisNode(service, args).run()


def _build_query_params(
    args: argparse.Namespace,
    owner: str | None = None,
    period: dict[str, str] | None = None,
) -> dict[str, Any]:
    return build_query_params(args, owner=owner, period=period)


def _resolve_date_window(args: argparse.Namespace, period: dict[str, str] | None = None) -> tuple[str | None, str | None]:
    return resolve_date_window(args, period=period)


def _parse_month_values(values: list[str] | None) -> list[str]:
    return parse_month_values(values)


def _month_bounds(month: str) -> tuple[str, str]:
    return month_bounds(month)


def _summarize_changes(changes_with_lines: list[dict[str, Any]], query_params: dict[str, Any]) -> dict[str, Any]:
    return summarize_changes(changes_with_lines, query_params)


def _detail_output_path(
    output_dir: Path,
    repo: str,
    owner: object,
    period: dict[str, str] | None,
    summary: dict[str, Any],
) -> Path:
    return detail_output_path(output_dir, repo, owner, period, summary)


def _summary_output_path(output_dir: Path, repo: str, first_month: str | None, last_month: str | None = None) -> Path:
    return summary_output_path(output_dir, repo, first_month, last_month)


def _safe_repo(repo: str) -> str:
    return safe_repo(repo)


def _is_bot_user(login: str) -> bool:
    return is_bot_user(login)
