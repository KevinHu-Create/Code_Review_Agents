"""Command-line configuration parsing."""

from __future__ import annotations

import argparse
import math
import os
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_REPO = "scrapy/scrapy"
DEFAULT_REVIEW_MODEL = "gpt-4o"
NVIDIA_REVIEW_MODEL = "moonshotai/kimi-k3"
DEEPSEEK_REVIEW_MODEL = "deepseek-flash"  # Official alias for DeepSeek V4.1 Flash.
DEEPSEEK_MAX_OUTPUT_TOKENS = 393216  # Documented provider ceiling, not a local budget.
LLM_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "nvidia": "https://integrate.api.nvidia.com/v1",
    "deepseek": "https://api.deepseek.com",
}


def deepseek_output_contract(base_url: str) -> dict:
    """Explicit endpoint/format identity; never silently downgrade strict output."""
    if base_url.rstrip("/") not in {
        "https://api.deepseek.com", "https://api.deepseek.com/v1", "https://api.deepseek.com/beta"
    }:
        raise ValueError("DeepSeek strict review output requires the official DeepSeek endpoint")
    return {"version": "strict-submit-review-v1", "endpoint": "https://api.deepseek.com/beta"}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    env_parser = argparse.ArgumentParser(add_help=False)
    env_parser.add_argument("--env-file", help="Optional environment overlay; shell values win, followed by this file, then .env.")
    env_args, _ = env_parser.parse_known_args(argv)
    if env_args.env_file is not None:
        try:
            if not Path(env_args.env_file).is_file():
                env_parser.error("--env-file must name an existing regular file")
            load_env_file(env_args.env_file)
        except (OSError, UnicodeError):
            env_parser.error("--env-file could not be read")
    load_env_file()
    parser = argparse.ArgumentParser(
        prog="github-ai-review",
        description="Analyze GitHub pull request changes and generate dry-run AI review context.",
        parents=[env_parser],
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
    parser.add_argument("--limit", type=int, default=None, help="Optional positive PR safety limit: fail if exceeded; never truncate. Default: fetch all matching PRs.")
    parser.add_argument("--output-dir", default="reports", help="Directory for CSV and markdown outputs")
    parser.add_argument("--github-token", default=os.getenv("GITHUB_TOKEN"), help="GitHub token. Defaults to GITHUB_TOKEN.")
    parser.add_argument("--openai-api-key", default=os.getenv("OPENAI_API_KEY"), help="OpenAI API key. Defaults to OPENAI_API_KEY.")
    parser.add_argument("--llm-provider", choices=tuple(LLM_BASE_URLS), default=os.getenv("LLM_PROVIDER", "openai"), help="Review provider. Defaults to LLM_PROVIDER or openai.")
    parser.add_argument("--llm-base-url", default=os.getenv("LLM_BASE_URL"), help="Provider API endpoint. Defaults to LLM_BASE_URL or the selected provider's standard endpoint.")
    parser.add_argument("--llm-api-key", default=os.getenv("LLM_API_KEY"), help="Review API key. Defaults to LLM_API_KEY, then the selected provider's API key only.")
    parser.add_argument("--llm-reasoning-effort", default=os.getenv("LLM_REASONING_EFFORT"), help="Reasoning effort: NVIDIA defaults to max (low/high/max); DeepSeek defaults to high (none/low/high/max).")
    parser.add_argument("--llm-max-output-tokens", type=int, default=os.getenv("LLM_MAX_OUTPUT_TOKENS"), help="Optional output cap including reasoning; DeepSeek defaults to its provider maximum (393216), NVIDIA to 16384.")
    parser.add_argument("--llm-timeout-seconds", type=float, default=os.getenv("LLM_TIMEOUT_SECONDS", "300"), help="Positive provider request timeout. Defaults to LLM_TIMEOUT_SECONDS or 300.")
    parser.add_argument("--llm-max-concurrency", type=int, default=os.getenv("LLM_MAX_CONCURRENCY", "0"), help="Optional shared HTTP concurrency ceiling; 0 (default) adds no local cap.")
    parser.add_argument("--llm-requests-per-minute", type=float, default=os.getenv("LLM_REQUESTS_PER_MINUTE", "0"), help="Set to your actual account request quota for evenly paced starts; 0 (default) leaves the quota unset. Error backoff always applies.")
    parser.add_argument("--llm-backoff-base-seconds", type=float, default=os.getenv("LLM_BACKOFF_BASE_SECONDS", "2"))
    parser.add_argument("--llm-backoff-max-seconds", type=float, default=os.getenv("LLM_BACKOFF_MAX_SECONDS", "60"), help="Maximum fallback backoff; provider Retry-After is never shortened to this cap.")
    parser.add_argument("--review", action="store_true", help="Run the LLM review path for one user and time window")
    parser.add_argument(
        "--review-model",
        default=os.getenv("REVIEW_MODEL"),
        help=f"Review model. Defaults to REVIEW_MODEL; otherwise NVIDIA uses {NVIDIA_REVIEW_MODEL}, DeepSeek uses {DEEPSEEK_REVIEW_MODEL}, OpenAI uses OPENAI_MODEL or {DEFAULT_REVIEW_MODEL}.",
    )
    parser.add_argument(
        "--openai-input-cost-per-1m",
        type=float,
        default=float(os.getenv("OPENAI_INPUT_COST_PER_1M", "0")),
        help="Optional input-token price per 1M tokens for cost estimation. Defaults to OPENAI_INPUT_COST_PER_1M or 0.",
    )
    parser.add_argument(
        "--openai-output-cost-per-1m",
        type=float,
        default=float(os.getenv("OPENAI_OUTPUT_COST_PER_1M", "0")),
        help="Optional output-token price per 1M tokens for cost estimation. Defaults to OPENAI_OUTPUT_COST_PER_1M or 0.",
    )
    parser.add_argument("--user-review-workers", type=int, default=0, help="Optional user fan-out cap; 0 (default) admits all ready tasks")
    parser.add_argument("--pr-review-workers", type=int, default=0, help="Optional PR fan-out cap; 0 (default) admits all ready tasks")
    parser.add_argument("--chunk-review-workers", type=int, default=0, help="Optional chunk fan-out cap; 0 (default) admits all ready tasks")
    parser.add_argument("--max-review-retries", type=int, default=2, help="Maximum retry count for one threaded review task after the initial attempt")
    parser.add_argument("--max-failed-review-tasks", type=int, default=2, help="Maximum failed threaded tasks tolerated before marking coverage threshold exceeded")
    parser.add_argument("--review-retry-base-seconds", type=float, default=2.0, help="Base seconds for exponential retry backoff in threaded review tasks")
    parser.add_argument("--review-attempt-timeout-seconds", type=float, default=os.getenv("REVIEW_ATTEMPT_TIMEOUT_SECONDS", "120"), help="Controller deadline for one submitted review attempt. Defaults to REVIEW_ATTEMPT_TIMEOUT_SECONDS or 120. Use 0 to disable.")
    parser.add_argument(
        "--checkpoint-database-url",
        default=os.getenv("CHECKPOINT_DATABASE_URL"),
        help="PostgreSQL connection string. Defaults to CHECKPOINT_DATABASE_URL; required for persistent review.",
    )
    parser.add_argument("--checkpoint-schema", default=os.getenv("CHECKPOINT_SCHEMA", "github_ai_review"), help="PostgreSQL schema for checkpoint and side-effect tables")
    parser.add_argument("--checkpoint-pool-size", type=int, default=8, help="Maximum PostgreSQL connections per user review")
    parser.add_argument("--thread-id", help="Stable recovery thread id. Defaults to the repo/owner/window identity.")
    parser.add_argument("--no-checkpoint", action="store_false", dest="checkpoint_enabled", default=True, help="Disable checkpoint and side-effect persistence")
    parser.add_argument("--no-resume", action="store_false", dest="resume", default=True, help="Write checkpoints but ignore results from earlier runs")
    parser.add_argument("--include-readme-context", action="store_true", default=True, help="Include bounded README and repo tree context in review triage")
    parser.add_argument("--no-readme-context", action="store_false", dest="include_readme_context", help="Disable README/repo-tree context")
    parser.add_argument("--max-readme-chars", type=int, default=4000, help="Maximum README characters included in repo context")
    parser.add_argument("--all-users", action="store_true", help="Discover PR authors in the period and process each author")
    parser.add_argument("--include-bots", action="store_true", help="Include bot accounts when discovering users")
    parser.add_argument("--pr", type=int, help="Generate review context for a single pull request number")
    parser.add_argument("--dry-run", action="store_true", help="Generate context and reports without calling an LLM")
    parser.add_argument("--max-patch-chars", type=int, default=60_000, help="Maximum patch characters per generated context")
    parser.add_argument("--max-chunk-chars", type=int, default=12_000, help="Maximum characters per patch review chunk")
    parser.add_argument("--log-level", default="INFO", help="Python logging level")
    args = parser.parse_args(argv)
    if args.max_chunk_chars <= 0:
        parser.error("--max-chunk-chars must be positive")
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be positive; omit it to fetch all matching PRs")
    if args.llm_provider not in LLM_BASE_URLS:
        parser.error("--llm-provider must be openai, nvidia, or deepseek")
    nvidia = args.llm_provider == "nvidia"
    deepseek = args.llm_provider == "deepseek"
    provider_keys = {"openai": args.openai_api_key, "nvidia": os.getenv("NVIDIA_API_KEY"),
                     "deepseek": os.getenv("DEEPSEEK_API_KEY")}
    provider_models = {"openai": os.getenv("OPENAI_MODEL", DEFAULT_REVIEW_MODEL),
                       "nvidia": NVIDIA_REVIEW_MODEL, "deepseek": DEEPSEEK_REVIEW_MODEL}
    args.llm_api_key = args.llm_api_key or provider_keys[args.llm_provider]
    args.llm_base_url = args.llm_base_url or LLM_BASE_URLS[args.llm_provider]
    args.review_model = args.review_model or provider_models[args.llm_provider]
    if nvidia or deepseek:
        args.llm_reasoning_effort = args.llm_reasoning_effort or ("max" if nvidia else "high")
        if args.llm_max_output_tokens is None:
            args.llm_max_output_tokens = DEEPSEEK_MAX_OUTPUT_TOKENS if deepseek else 16384
    try:
        endpoint = urlsplit(args.llm_base_url)
        invalid_endpoint = (
            endpoint.scheme not in {"http", "https"}
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.password is not None
            or "?" in args.llm_base_url
            or "#" in args.llm_base_url
            or any(char.isspace() for char in args.llm_base_url)
        )
        endpoint.port  # Reject malformed ports without echoing the supplied URL.
    except ValueError:
        invalid_endpoint = True
    if invalid_endpoint:
        parser.error("--llm-base-url must be an HTTP(S) endpoint without credentials, query, fragment, or whitespace")
    if args.llm_max_output_tokens is not None and args.llm_max_output_tokens <= 0:
        parser.error("--llm-max-output-tokens must be positive")
    if not math.isfinite(args.llm_timeout_seconds) or args.llm_timeout_seconds <= 0:
        parser.error("--llm-timeout-seconds must be positive and finite")
    for name in ("llm_max_concurrency", "user_review_workers", "pr_review_workers", "chunk_review_workers"):
        if getattr(args, name) < 0:
            parser.error(name.replace("_", "-") + " must be nonnegative (0 = no extra cap)")
    if not math.isfinite(args.llm_requests_per_minute) or args.llm_requests_per_minute < 0:
        parser.error("--llm-requests-per-minute must be finite and nonnegative (0 = unset)")
    for name in ("llm_backoff_base_seconds", "llm_backoff_max_seconds"):
        if not math.isfinite(getattr(args, name)) or getattr(args, name) <= 0:
            parser.error(name.replace("_", "-") + " must be finite and positive")
    if args.llm_backoff_max_seconds < args.llm_backoff_base_seconds:
        parser.error("LLM backoff maximum must be >= base")
    if not math.isfinite(args.review_attempt_timeout_seconds) or args.review_attempt_timeout_seconds < 0:
        parser.error("--review-attempt-timeout-seconds must be nonnegative and finite")
    if nvidia and args.review_model == NVIDIA_REVIEW_MODEL:
        if args.llm_reasoning_effort not in {"low", "high", "max"}:
            parser.error("NVIDIA Kimi K3 --llm-reasoning-effort must be low, high, or max")
        if args.llm_max_output_tokens > 65536:
            parser.error("NVIDIA Kimi K3 --llm-max-output-tokens must not exceed 65536")
    if deepseek:
        if args.llm_reasoning_effort not in {"none", "low", "high", "max"}:
            parser.error("DeepSeek --llm-reasoning-effort must be none, low, high, or max")
        if args.llm_max_output_tokens > DEEPSEEK_MAX_OUTPUT_TOKENS:
            parser.error("DeepSeek --llm-max-output-tokens must not exceed 393216")
    return args


def sanitized_args(args: argparse.Namespace) -> dict[str, object]:
    hidden = {"github_token", "openai_api_key", "llm_api_key", "checkpoint_database_url"}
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
