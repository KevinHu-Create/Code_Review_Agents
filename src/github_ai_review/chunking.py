"""Patch chunking utilities for future LLM review calls."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

DEFAULT_MAX_CHUNK_CHARS = 12_000
DEFAULT_MAX_SUBCHUNKS_PER_HUNK = 4
DEFAULT_MAX_CHUNKS_PER_FILE = 20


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
    max_subchunks_per_hunk: int = DEFAULT_MAX_SUBCHUNKS_PER_HUNK,
    max_chunks_per_file: int = DEFAULT_MAX_CHUNKS_PER_FILE,
) -> tuple[list[dict[str, object]], list[str]]:
    """Build deterministic review chunks from GitHub PR file patches."""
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
            max_subchunks_per_hunk=max_subchunks_per_hunk,
            max_chunks_per_file=max_chunks_per_file,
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
    max_subchunks_per_hunk: int = DEFAULT_MAX_SUBCHUNKS_PER_HUNK,
    max_chunks_per_file: int = DEFAULT_MAX_CHUNKS_PER_FILE,
) -> tuple[list[PatchChunk], list[str]]:
    """Chunk one file patch by hunk, splitting oversized hunks by diff lines."""
    if max_chunk_chars <= 0:
        raise ValueError("max_chunk_chars must be positive")
    if max_subchunks_per_hunk <= 0:
        raise ValueError("max_subchunks_per_hunk must be positive")
    if max_chunks_per_file <= 0:
        raise ValueError("max_chunks_per_file must be positive")

    chunks: list[PatchChunk] = []
    warnings: list[str] = []
    hunks = split_patch_into_hunks(patch)

    for hunk_index, hunk in enumerate(hunks, start=1):
        if len(chunks) >= max_chunks_per_file:
            warnings.append(f"{filename} reached max chunks per file ({max_chunks_per_file}); remaining hunks omitted.")
            break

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

        available_slots = max_chunks_per_file - len(chunks)
        max_parts = min(max_subchunks_per_hunk, available_slots)
        subchunks, truncated = split_oversized_hunk(
            hunk,
            max_chunk_chars=max_chunk_chars,
            max_parts=max_parts,
        )
        warnings.append(f"{filename} hunk {hunk_index} exceeded {max_chunk_chars} chars and was split into {len(subchunks)} subchunks.")
        if truncated:
            warnings.append(f"{filename} hunk {hunk_index} exceeded subchunk limits; remaining diff lines omitted.")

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
    max_parts: int,
) -> tuple[list[str], bool]:
    """Split an oversized hunk by diff lines and repeat the hunk header."""
    lines = hunk.splitlines()
    if lines and lines[0].startswith("@@ "):
        header = lines[0]
        body_lines = lines[1:]
    else:
        header = ""
        body_lines = lines

    parts: list[str] = []
    current: list[str] = []
    truncated = False

    def render(candidate_lines: list[str]) -> str:
        return "\n".join([header, *candidate_lines] if header else candidate_lines)

    def flush() -> None:
        if current and len(parts) < max_parts:
            parts.append(render(current))
            current.clear()

    for line in body_lines:
        if len(parts) >= max_parts:
            truncated = True
            break

        candidate = [*current, line]
        if len(render(candidate)) <= max_chunk_chars:
            current.append(line)
            continue

        if current:
            flush()
            if len(parts) >= max_parts:
                truncated = True
                break

        if len(render([line])) <= max_chunk_chars:
            current.append(line)
            continue

        for line_part in _split_long_line(line, max_chunk_chars=max_chunk_chars, header=header):
            if len(parts) >= max_parts:
                truncated = True
                break
            parts.append(line_part)
        if truncated:
            break

    if current and len(parts) < max_parts:
        flush()
    elif current:
        truncated = True

    return parts, truncated


def _split_long_line(line: str, max_chunk_chars: int, header: str) -> list[str]:
    prefix = f"{header}\n" if header else ""
    budget = max(max_chunk_chars - len(prefix), 1)
    return [f"{prefix}{line[index:index + budget]}" for index in range(0, len(line), budget)]


def _chunk_id(pr_number: int | str | None, filename: str, hunk_index: int, subchunk_index: int | None = None) -> str:
    pr_part = f"pr-{pr_number}" if pr_number is not None else "pr-unknown"
    file_part = filename.replace("/", "_") or "unknown-file"
    if subchunk_index is None:
        return f"{pr_part}:{file_part}:hunk-{hunk_index}"
    return f"{pr_part}:{file_part}:hunk-{hunk_index}:part-{subchunk_index}"
