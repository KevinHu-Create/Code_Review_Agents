"""CLI entry point for the GitHub AI review pipeline."""

from __future__ import annotations

import logging

from github_ai_review.config import parse_args, sanitized_args
from github_ai_review.graph import GitHubAIReviewGraph
from github_ai_review.github_service import GitHubChangeService
from github_ai_review.logging_config import configure_logging

LOGGER = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    configure_logging(args.log_level)
    LOGGER.info("Program start")
    LOGGER.info("Configuration: %s", sanitized_args(args))

    try:
        service = GitHubChangeService(repo=args.repo, token=args.github_token)
        graph = GitHubAIReviewGraph(service=service, args=args)
        graph.run()
        return 0
    except Exception:
        LOGGER.exception("Program failed")
        return 1
    finally:
        LOGGER.info("Program end")


if __name__ == "__main__":
    raise SystemExit(main())
