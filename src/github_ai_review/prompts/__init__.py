"""Load agent prompts from markdown package resources."""

from __future__ import annotations

from importlib.resources import files


def load_prompt(filename: str) -> str:
    """Load one markdown agent prompt from package resources."""
    return files(__package__).joinpath(filename).read_text(encoding="utf-8").strip()


TRIAGE_INSTRUCTIONS = load_prompt("metadata_triage_agent.md")
PR_LIGHTWEIGHT_REVIEW_INSTRUCTIONS = load_prompt("pr_lightweight_review_agent.md")
CHUNK_LIGHTWEIGHT_REVIEW_INSTRUCTIONS = load_prompt("chunk_lightweight_review_agent.md")
CHUNK_REVIEW_INSTRUCTIONS = load_prompt("chunk_review_agent.md")
PR_AGGREGATE_INSTRUCTIONS = load_prompt("pr_aggregation_agent.md")
AGGREGATE_INSTRUCTIONS = load_prompt("user_report_aggregation_agent.md")
