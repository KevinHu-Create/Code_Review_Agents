import csv

from github_ai_review.exporters import CHANGE_FIELDS, SUMMARY_FIELDS, export_changes_to_csv, export_markdown, export_summary_to_csv


def test_export_changes_to_csv_writes_expected_fields(tmp_path) -> None:
    output_path = tmp_path / "changes.csv"

    export_changes_to_csv(
        [
            {
                "owner": "alice",
                "repo": "owner/repo",
                "number": 1,
                "title": "Fix bug",
                "description": "Fixes a bug in parsing.",
                "status": "merged",
                "file_count": 2,
                "insertions": 10,
                "deletions": 2,
                "lines": 12,
                "is_large_change": False,
                "extra": "ignored",
            }
        ],
        output_path,
    )

    with output_path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)

    assert reader.fieldnames == CHANGE_FIELDS
    assert rows[0]["owner"] == "alice"
    assert rows[0]["description"] == "Fixes a bug in parsing."
    assert rows[0]["lines"] == "12"
    assert "extra" not in rows[0]


def test_export_summary_to_csv_writes_expected_fields(tmp_path) -> None:
    output_path = tmp_path / "summary.csv"

    export_summary_to_csv(
        [
            {
                "owner": "alice",
                "repo": "owner/repo",
                "status": "merged",
                "after": "2025-03-01",
                "before": "2025-04-01",
                "total_changes": 1,
                "total_files": 2,
                "total_insertions": 10,
                "total_deletions": 2,
                "total_lines": 12,
                "large_change_count": 0,
            }
        ],
        output_path,
    )

    with output_path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)

    assert reader.fieldnames == SUMMARY_FIELDS
    assert rows[0]["total_files"] == "2"


def test_export_markdown_overwrites_atomically(tmp_path) -> None:
    output_path = tmp_path / "context.md"

    export_markdown("hello", output_path)

    assert output_path.read_text(encoding="utf-8") == "hello"
    assert not output_path.with_name("context.md.tmp").exists()
