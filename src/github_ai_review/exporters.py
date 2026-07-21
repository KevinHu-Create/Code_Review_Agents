"""Report exporters with atomic overwrite semantics."""

from __future__ import annotations

import csv
import json
import logging
import os
from pathlib import Path
from typing import Any, Iterable

LOGGER = logging.getLogger(__name__)

CHANGE_FIELDS = [
    "owner",
    "repo",
    "number",
    "title",
    "description",
    "state",
    "status",
    "created_at",
    "updated_at",
    "closed_at",
    "merged_at",
    "url",
    "file_count",
    "insertions",
    "deletions",
    "lines",
    "is_large_change",
]

SUMMARY_FIELDS = [
    "owner",
    "repo",
    "status",
    "after",
    "before",
    "total_changes",
    "total_files",
    "total_insertions",
    "total_deletions",
    "total_lines",
    "large_change_count",
]


def export_changes_to_csv(changes_with_lines: list[dict[str, Any]], output_path: str | Path) -> Path:
    path = Path(output_path)
    _write_csv_atomic(path, CHANGE_FIELDS, changes_with_lines)
    LOGGER.info("Wrote change CSV: %s", path)
    return path


def export_summary_to_csv(summaries: Iterable[dict[str, Any]], output_path: str | Path) -> Path:
    path = Path(output_path)
    _write_csv_atomic(path, SUMMARY_FIELDS, list(summaries))
    LOGGER.info("Wrote summary CSV: %s", path)
    return path


def export_markdown(content: str, output_path: str | Path) -> Path:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)
    LOGGER.info("Wrote markdown: %s", path)
    return path


def export_json(payload: dict[str, Any], output_path: str | Path) -> Path:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)
    LOGGER.info("Wrote JSON: %s", path)
    return path


def _write_csv_atomic(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    with tmp_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fieldnames})
    os.replace(tmp_path, path)
