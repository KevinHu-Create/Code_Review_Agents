from github_ai_review.prompts import (
    AGGREGATE_INSTRUCTIONS,
    CHUNK_LIGHTWEIGHT_REVIEW_INSTRUCTIONS,
    CHUNK_REVIEW_INSTRUCTIONS,
    PR_AGGREGATE_INSTRUCTIONS,
    PR_LIGHTWEIGHT_REVIEW_INSTRUCTIONS,
    TRIAGE_INSTRUCTIONS,
    load_prompt,
)


def test_agent_prompts_load_from_markdown_files() -> None:
    assert "Metadata Triage Agent Prompt" in TRIAGE_INSTRUCTIONS
    assert "PR Lightweight Review Agent Prompt" in PR_LIGHTWEIGHT_REVIEW_INSTRUCTIONS
    assert "Chunk Lightweight Review Agent Prompt" in CHUNK_LIGHTWEIGHT_REVIEW_INSTRUCTIONS
    assert "Patch Chunk Review Agent Prompt" in CHUNK_REVIEW_INSTRUCTIONS
    assert "PR Aggregation Agent Prompt" in PR_AGGREGATE_INSTRUCTIONS
    assert "User Review Aggregation Agent Prompt" in AGGREGATE_INSTRUCTIONS
    assert load_prompt("metadata_triage_agent.md").startswith("# Metadata Triage Agent Prompt")
