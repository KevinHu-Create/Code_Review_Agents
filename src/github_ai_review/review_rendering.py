"""Render structured LLM review output to markdown."""

from __future__ import annotations

from typing import Any


def render_user_review_markdown(report: dict[str, Any], metadata: dict[str, Any]) -> str:
    findings = report.get("findings") or []
    key_changes = report.get("key_changes") or []
    module_impact = report.get("module_impact") or []
    reviewed_evidence = report.get("reviewed_evidence") or []
    open_questions = report.get("open_questions") or []
    reviewed_prs = report.get("reviewed_prs") or []
    coverage = report.get("review_coverage_details") or {}
    failures = report.get("review_failures") or []

    lines = [
        "# AI Code Change Review Report",
        "",
        "## Review Metadata",
        "",
        f"- Repository: {metadata.get('repo', '')}",
        f"- Owner: {metadata.get('owner', '')}",
        f"- Window: {metadata.get('after', '')} to {metadata.get('before', '')}",
        f"- Reviewed PRs: {', '.join(str(item) for item in reviewed_prs)}",
        f"- Risk level: {report.get('risk_level', '')}",
        f"- Recommendation: {report.get('recommendation', '')}",
        "",
    ]
    if coverage or failures:
        lines.extend(
            [
                "## Review Coverage",
                "",
                f"- Coverage status: {coverage.get('status', 'unknown')}",
                f"- Successful tasks: {coverage.get('successful_tasks', 0)} / {coverage.get('total_tasks', 0)}",
                f"- Failed tasks: {coverage.get('failed_tasks', 0)}",
                f"- Failure threshold exceeded: {coverage.get('threshold_exceeded', False)}",
            ]
        )
        if failures:
            lines.append("- Failed task details:")
            for item in failures:
                error = item.get("error") or {}
                metadata_item = item.get("metadata") or {}
                label = metadata_item.get("pr_number") or metadata_item.get("owner") or item.get("task_id")
                lines.append(f"  - {label}: {error.get('type', 'unknown')} after {item.get('attempts', 0)} attempts")
        lines.append("")

    lines.extend(
        [
        "## Executive Summary",
        "",
        str(report.get("overall_summary") or ""),
        "",
        "## Project Context",
        "",
        str(report.get("project_context") or ""),
        "",
        "## Change Intent",
        "",
        str(report.get("change_intent") or ""),
        "",
        "## Key Changes",
        "",
        ]
    )
    lines.extend(f"- {item}" for item in key_changes)
    if not key_changes:
        lines.append("- No key changes reported.")

    lines.extend(["", "## Module Impact", ""])
    if module_impact:
        lines.extend(["| Module | Risk | Impact |", "| --- | --- | --- |"])
        for item in module_impact:
            lines.append(f"| {item.get('module', '')} | {item.get('risk', '')} | {item.get('impact', '')} |")
    else:
        lines.append("No module impact reported.")

    lines.extend(["", "## Risk Analysis", "", str(report.get("risk_rationale") or "")])

    lines.extend(["", "## Findings", ""])
    if findings:
        for finding in findings:
            lines.extend(
                [
                    f"### {finding.get('severity', '').upper()} - {finding.get('file', '')}",
                    "",
                    f"- Concern: {finding.get('concern', '')}",
                    f"- Recommendation: {finding.get('recommendation', '')}",
                    "",
                ]
            )
    else:
        lines.append("No findings reported by the review model.")

    lines.extend(["", "## Reviewed Evidence", ""])
    if reviewed_evidence:
        lines.extend(f"- {item}" for item in reviewed_evidence)
    else:
        lines.append("- No reviewed evidence listed.")

    lines.extend(["", "## Test Assessment", "", str(report.get("test_assessment") or "")])

    lines.extend(["", "## Open Questions", ""])
    if open_questions:
        lines.extend(f"- {item}" for item in open_questions)
    else:
        lines.append("- No open questions reported.")

    lines.extend(
        [
            "",
            "## Contribution Summary",
            "",
            str(report.get("contribution_summary") or ""),
            "",
        ]
    )
    return "\n".join(lines)
