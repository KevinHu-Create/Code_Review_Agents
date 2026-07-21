"""Data models for GitHub change analytics and review context generation."""

from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class LineInfo:
    """Line-level modification statistics for a pull request."""

    insertions: int = 0
    deletions: int = 0

    @property
    def lines(self) -> int:
        return self.insertions + self.deletions

    def to_dict(self) -> dict[str, int]:
        data = asdict(self)
        data["lines"] = self.lines
        return data


@dataclass(frozen=True)
class PullRequestFile:
    """Normalized file-level change data from GitHub REST."""

    filename: str
    status: str | None
    additions: int
    deletions: int
    changes: int
    patch: str | None = None
    previous_filename: str | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class Summary:
    """Aggregated contribution summary for one user and time window."""

    owner: str | None
    repo: str
    status: str | None
    after: str | None
    before: str | None
    total_changes: int
    total_files: int
    total_insertions: int
    total_deletions: int
    total_lines: int
    large_change_count: int

    def to_dict(self) -> dict[str, object]:
        return asdict(self)
