"""Patch chunking utilities for future LLM review calls."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote

CHUNK_ID_CONTRACT = "full-path-chunk-id-v2"
CHUNKING_CONTRACT = "lossless-size-bounded-v1"
DEFAULT_MAX_CHUNK_CHARS = 12_000


class DuplicateChunkIdError(ValueError):
    """Different work items must never silently share a task identity."""


def index_review_chunks(chunks: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Build the task index without silently overwriting duplicate identities."""
    indexed: dict[str, dict[str, Any]] = {}
    for chunk in chunks:
        chunk_id = chunk.get("chunk_id")
        if not isinstance(chunk_id, str) or not chunk_id:
            raise ValueError("Every review chunk must have a non-empty string chunk_id")
        if chunk_id in indexed:
            raise DuplicateChunkIdError(
                f"Duplicate chunk_id {chunk_id!r} for files "
                f"{indexed[chunk_id].get('file')!r} and {chunk.get('file')!r}"
            )
        indexed[chunk_id] = chunk
    return indexed


@dataclass(frozen=True)
class PatchChunk:
    """One reviewable patch unit."""

    chunk_id: str
    file: str
    status: str | None
    hunk_index: int
    subchunk_index: int | None
    chunk_type: str
    patch: str
    is_oversized: bool = False

    @property
    def chars(self) -> int:
        return len(self.patch)

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["chars"] = self.chars
        return data


def build_review_chunks(
    files: list[dict[str, Any]],
    pr_number: int | str | None = None,
    max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS,
) -> tuple[list[dict[str, object]], list[str]]:
    """Build all review chunks; bound each payload, never discard excess work."""
    if max_chunk_chars <= 0:
        raise ValueError("max_chunk_chars must be positive")
    chunks: list[dict[str, object]] = []
    warnings: list[str] = []

    for item in files:
        patch = str(item.get("patch") or "")
        if not patch:
            continue
        file_chunks, file_warnings = chunk_file_patch(
            filename=str(item.get("filename") or ""),
            status=item.get("status"),
            patch=patch,
            pr_number=pr_number,
            max_chunk_chars=max_chunk_chars,
        )
        chunks.extend(chunk.to_dict() for chunk in file_chunks)
        warnings.extend(file_warnings)

    return chunks, warnings


def chunk_file_patch(
    filename: str,
    status: str | None,
    patch: str,
    pr_number: int | str | None = None,
    max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS,
) -> tuple[list[PatchChunk], list[str]]:
    """Chunk one file patch by hunk, splitting oversized hunks by diff lines."""
    if max_chunk_chars <= 0:
        raise ValueError("max_chunk_chars must be positive")

    chunks: list[PatchChunk] = []
    warnings: list[str] = []
    hunks = split_patch_into_hunks(patch)

    for hunk_index, hunk in enumerate(hunks, start=1):
        if len(hunk) <= max_chunk_chars:
            chunks.append(
                PatchChunk(
                    chunk_id=_chunk_id(pr_number, filename, hunk_index),
                    file=filename,
                    status=status,
                    hunk_index=hunk_index,
                    subchunk_index=None,
                    chunk_type="hunk",
                    patch=hunk,
                )
            )
            continue

        subchunks = split_oversized_hunk(
            hunk,
            max_chunk_chars=max_chunk_chars,
        )
        warnings.append(f"{filename} hunk {hunk_index} exceeded {max_chunk_chars} chars and was split into {len(subchunks)} subchunks.")

        for subchunk_index, subchunk in enumerate(subchunks, start=1):
            chunks.append(
                PatchChunk(
                    chunk_id=_chunk_id(pr_number, filename, hunk_index, subchunk_index),
                    file=filename,
                    status=status,
                    hunk_index=hunk_index,
                    subchunk_index=subchunk_index,
                    chunk_type="subchunk",
                    patch=subchunk,
                    is_oversized=True,
                )
            )

    return chunks, warnings


def split_patch_into_hunks(patch: str) -> list[str]:
    """Split a unified diff patch into hunks using @@ hunk headers."""
    preamble: list[str] = []
    current: list[str] = []
    hunks: list[str] = []

    for line in patch.splitlines():
        if line.startswith("@@ "):
            if current:
                hunks.append("\n".join(current))
            current = [*preamble, line] if preamble else [line]
            preamble = []
        elif current:
            current.append(line)
        else:
            preamble.append(line)

    if current:
        hunks.append("\n".join(current))
    elif preamble:
        hunks.append("\n".join(preamble))

    return hunks


def split_oversized_hunk(
    hunk: str,
    max_chunk_chars: int,
) -> list[str]:
    """Split every diff line, repeating a header only when it fits the bound."""
    if max_chunk_chars <= 0:
        raise ValueError("max_chunk_chars must be positive")
    lines = hunk.splitlines()
    if lines and lines[0].startswith("@@ ") and len(lines[0]) + 1 < max_chunk_chars:
        header = lines[0]
        body_lines = lines[1:]
    else:
        header = ""
        body_lines = lines

    parts: list[str] = []
    current: list[str] = []

    def render(candidate_lines: list[str]) -> str:
        return "\n".join([header, *candidate_lines] if header else candidate_lines)

    def flush() -> None:
        if current:
            parts.append(render(current))
            current.clear()

    for line in body_lines:
        candidate = [*current, line]
        if len(render(candidate)) <= max_chunk_chars:
            current.append(line)
            continue

        if current:
            flush()

        if len(render([line])) <= max_chunk_chars:
            current.append(line)
            continue

        parts.extend(_split_long_line(line, max_chunk_chars=max_chunk_chars, header=header))

    flush()
    return parts


def _split_long_line(line: str, max_chunk_chars: int, header: str) -> list[str]:
    prefix = f"{header}\n" if header else ""
    budget = max(max_chunk_chars - len(prefix), 1)
    return [f"{prefix}{line[index:index + budget]}" for index in range(0, len(line), budget)]


def _chunk_id(pr_number: int | str | None, filename: str, hunk_index: int, subchunk_index: int | None = None) -> str:
    if not filename:
        raise ValueError("A reviewable patch must have a non-empty filename")
    pr_part = f"pr-{pr_number}" if pr_number is not None else "pr-unknown"
    # Preserve the entire path, including '/' and '_'. Escape ID delimiters
    # reversibly (including '%' itself); never normalize case or Unicode.
    file_part = quote(filename, safe="/")
    if subchunk_index is None:
        return f"{pr_part}:{file_part}:hunk-{hunk_index}"
    return f"{pr_part}:{file_part}:hunk-{hunk_index}:part-{subchunk_index}"
