"""Dry-run context generation for future LLM review."""

from __future__ import annotations

from typing import Any

from github_ai_review.chunking import build_review_chunks


def build_pr_review_context(
    change: dict[str, Any],
    files: list[dict[str, Any]],
    max_patch_chars: int = 60_000,
    max_chunk_chars: int = 12_000,
    max_subchunks_per_hunk: int = 4,
    max_file_chunks: int = 20,
) -> str:
    """Build a markdown context package for a future AI review call."""
    lines = [
        "# Pull Request Review Context",
        "",
        "This is a dry-run context package. No AI review has been executed.",
        "",
        "## Pull Request",
        "",
        f"- Repository: {change.get('repo', '')}",
        f"- PR: #{change.get('number', '')}",
        f"- Author: {change.get('owner', '')}",
        f"- Title: {change.get('title') or change.get('subject') or ''}",
        f"- State: {change.get('state', '')}",
        f"- Status: {change.get('status', '')}",
        f"- Created: {change.get('created_at', '')}",
        f"- Merged: {change.get('merged_at', '')}",
        f"- URL: {change.get('url', '')}",
        "",
        "## Description",
        "",
        _normalize_description(str(change.get("description") or "")),
        "",
        "## File Summary",
        "",
        "| File | Status | + | - | Changes |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for item in files:
        lines.append(
            "| {filename} | {status} | {additions} | {deletions} | {changes} |".format(
                filename=_escape_table(str(item.get("filename") or "")),
                status=item.get("status") or "",
                additions=item.get("additions") or 0,
                deletions=item.get("deletions") or 0,
                changes=item.get("changes") or 0,
            )
        )

    chunks, chunk_warnings = build_review_chunks(
        files,
        pr_number=change.get("number"),
        max_chunk_chars=max_chunk_chars,
        max_subchunks_per_hunk=max_subchunks_per_hunk,
        max_chunks_per_file=max_file_chunks,
    )
    lines.extend(
        [
            "",
            "## Chunk Plan",
            "",
            f"- Total review chunks: {len(chunks)}",
            f"- Max patch chars in context: {max_patch_chars}",
            f"- Max chars per chunk: {max_chunk_chars}",
            f"- Max subchunks per oversized hunk: {max_subchunks_per_hunk}",
            f"- Max chunks per file: {max_file_chunks}",
            "",
        ]
    )
    if chunk_warnings:
        lines.extend(["### Chunk Warnings", ""])
        lines.extend(f"- {warning}" for warning in chunk_warnings)
        lines.append("")

    lines.extend(["## Patch Chunks", ""])
    remaining = max_patch_chars
    truncated = False
    for chunk in chunks:
        patch = str(chunk.get("patch") or "")
        if not patch:
            continue
        if remaining <= 0:
            truncated = True
            break
        patch_text = patch[:remaining]
        remaining -= len(patch_text)
        if len(patch_text) < len(patch):
            truncated = True
        lines.extend(
            [
                f"### {chunk.get('chunk_id', '')}",
                "",
                f"- File: {chunk.get('file', '')}",
                f"- Type: {chunk.get('chunk_type', '')}",
                f"- Hunk index: {chunk.get('hunk_index', '')}",
                f"- Subchunk index: {chunk.get('subchunk_index') or ''}",
                f"- Oversized source hunk: {'yes' if chunk.get('is_oversized') else 'no'}",
                "",
                "```diff",
                patch_text.rstrip(),
                "```",
                "",
            ]
        )
        if truncated:
            break

    if truncated:
        lines.extend(
            [
                "> Context truncated because the patch budget was reached.",
                "",
            ]
        )

    lines.extend(
        [
            "## Future Review Prompt Placeholder",
            "",
            "Review strategy is intentionally not implemented in this scaffold.",
            "The next design step is to decide finding schema, risk ranking, chunking, and aggregation rules.",
            "",
        ]
    )
    return "\n".join(lines)


def _escape_table(value: str) -> str:
    return value.replace("|", "\\|")


def _normalize_description(value: str) -> str:
    stripped = value.strip()
    return stripped if stripped else "_No PR description provided._"
