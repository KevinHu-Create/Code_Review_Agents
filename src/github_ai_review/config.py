"""Command-line configuration parsing."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

DEFAULT_REPO = "scrapy/scrapy"
DEFAULT_REVIEW_MODEL = "gpt-4o"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    load_env_file()
    parser = argparse.ArgumentParser(
        prog="github-ai-review",
        description="Analyze GitHub pull request changes and generate dry-run AI review context.",
    )
    parser.add_argument(
        "--repo",
        default=os.getenv("GITHUB_REPO", DEFAULT_REPO),
        help=f"GitHub repository in OWNER/REPO form. Defaults to GITHUB_REPO or {DEFAULT_REPO}.",
    )
    parser.add_argument("--owner", help="GitHub PR author login. Mirrors TD Tech owner semantics.")
    parser.add_argument("--status", default="merged", choices=["merged", "open", "closed", "all"], help="PR status filter")
    parser.add_argument("--month", action="append", help="Month to process in YYYY-MM form. Can repeat or be comma-separated.")
    parser.add_argument("--after", help="Inclusive start date, YYYY-MM-DD")
    parser.add_argument("--before", help="Exclusive end date, YYYY-MM-DD")
    parser.add_argument("--days", type=int, default=30, help="Recent natural-day window when no explicit dates/month are provided")
    parser.add_argument("--limit", type=int, default=100, help="Maximum PRs to fetch per query")
    parser.add_argument("--output-dir", default="reports", help="Directory for CSV and markdown outputs")
    parser.add_argument("--github-token", default=os.getenv("GITHUB_TOKEN"), help="GitHub token. Defaults to GITHUB_TOKEN.")
    parser.add_argument("--openai-api-key", default=os.getenv("OPENAI_API_KEY"), help="OpenAI API key. Defaults to OPENAI_API_KEY.")
    parser.add_argument("--review", action="store_true", help="Run the LLM review path for one user and time window")
    parser.add_argument(
        "--review-model",
        default=os.getenv("OPENAI_MODEL", DEFAULT_REVIEW_MODEL),
        help=f"OpenAI model for review nodes. Defaults to OPENAI_MODEL or {DEFAULT_REVIEW_MODEL}.",
    )
    parser.add_argument("--max-review-prs", type=int, default=2, help="Deprecated. Use --limit to bound fetched PR candidates.")
    parser.add_argument("--max-review-chunks", type=int, default=10, help="Deprecated. Normal generated chunks are fully reviewed; use chunk-size limits for hard budget caps.")
    parser.add_argument("--min-pr-review-score", type=float, default=0.55, help="Deprecated priority-score reference only. PRs are not filtered by this value.")
    parser.add_argument("--min-review-score", type=float, default=0.55, help="Deprecated priority-score reference only. Chunks are not filtered by this value.")
    parser.add_argument("--user-review-workers", type=int, default=2, help="Maximum concurrent user review tasks when --review --all-users is enabled")
    parser.add_argument("--pr-review-workers", type=int, default=2, help="Maximum concurrent PR review tasks inside one user review")
    parser.add_argument("--chunk-score-workers", type=int, default=4, help="Maximum concurrent chunk lightweight scoring tasks inside one PR")
    parser.add_argument("--max-review-retries", type=int, default=2, help="Maximum retry count for one threaded review task after the initial attempt")
    parser.add_argument("--max-failed-review-tasks", type=int, default=2, help="Maximum failed threaded tasks tolerated before marking coverage threshold exceeded")
    parser.add_argument("--review-retry-base-seconds", type=float, default=2.0, help="Base seconds for exponential retry backoff in threaded review tasks")
    parser.add_argument("--review-attempt-timeout-seconds", type=float, default=120.0, help="Controller deadline for one submitted review attempt. Use 0 to disable.")
    parser.add_argument("--include-readme-context", action="store_true", default=True, help="Include bounded README and repo tree context in review triage")
    parser.add_argument("--no-readme-context", action="store_false", dest="include_readme_context", help="Disable README/repo-tree context")
    parser.add_argument("--max-readme-chars", type=int, default=4000, help="Maximum README characters included in repo context")
    parser.add_argument("--all-users", action="store_true", help="Discover PR authors in the period and process each author")
    parser.add_argument("--include-bots", action="store_true", help="Include bot accounts when discovering users")
    parser.add_argument("--pr", type=int, help="Generate review context for a single pull request number")
    parser.add_argument("--dry-run", action="store_true", help="Generate context and reports without calling an LLM")
    parser.add_argument("--max-patch-chars", type=int, default=60_000, help="Maximum patch characters per generated context")
    parser.add_argument("--max-chunk-chars", type=int, default=12_000, help="Maximum characters per patch review chunk")
    parser.add_argument("--max-subchunks-per-hunk", type=int, default=4, help="Maximum subchunks to keep for one oversized hunk")
    parser.add_argument("--max-file-chunks", type=int, default=20, help="Maximum chunks to keep for one changed file")
    parser.add_argument("--log-level", default="INFO", help="Python logging level")
    return parser.parse_args(argv)


def sanitized_args(args: argparse.Namespace) -> dict[str, object]:
    hidden = {"github_token", "openai_api_key"}
    return {key: ("***" if key in hidden and value else value) for key, value in vars(args).items()}


def load_env_file(path: str | Path = ".env") -> None:
    """Load simple KEY=VALUE pairs from a local .env file if present.

    Existing environment variables win, so shell-provided values override .env.
    """
    env_path = Path(path)
    if not env_path.exists():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or key in os.environ:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ[key] = value
