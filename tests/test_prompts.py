from github_ai_review.prompts import (
    AGGREGATE_INSTRUCTIONS,
    CHUNK_REVIEW_INSTRUCTIONS,
    PR_AGGREGATE_INSTRUCTIONS,
    load_prompt,
)


def test_agent_prompts_load_from_markdown_files() -> None:
    assert "Patch Chunk Review Agent Prompt" in CHUNK_REVIEW_INSTRUCTIONS
    assert "PR Aggregation Agent Prompt" in PR_AGGREGATE_INSTRUCTIONS
    assert "User Review Aggregation Agent Prompt" in AGGREGATE_INSTRUCTIONS
    assert load_prompt("chunk_review_agent.md").startswith("# Patch Chunk Review Agent Prompt")
