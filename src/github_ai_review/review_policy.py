"""Deterministic consistency policy for LLM review recommendations."""

from __future__ import annotations

from typing import Any

RECOMMENDATION_RANK = {
    "approve": 0,
    "needs_human_review": 1,
    "request_changes": 2,
}


def normalize_review_recommendation(
    report: dict[str, Any],
    minimum_recommendation: str | None = None,
) -> dict[str, Any]:
    """Return a copy with recommendation aligned to risk and findings.

    Structured JSON schemas validate field shape, but not cross-field semantics.
    This policy prevents outputs such as "high risk" plus "approve".
    """
    normalized = dict(report)
    required = _required_recommendation(report)
    if minimum_recommendation:
        required = stricter_recommendation(required, minimum_recommendation)

    current = str(normalized.get("recommendation") or "")
    if _recommendation_rank(current) < _recommendation_rank(required):
        normalized["recommendation"] = required
    return normalized


def minimum_recommendation_from_findings(findings: list[dict[str, Any]]) -> str | None:
    """Infer the minimum recommendation required by finding severity."""
    severities = {str(item.get("severity") or "").lower() for item in findings}
    if "high" in severities:
        return "request_changes"
    if "medium" in severities:
        return "needs_human_review"
    return None


def stricter_recommendation(left: str | None, right: str | None) -> str:
    """Return the stricter recommendation according to review-policy rank."""
    left_value = left if left in RECOMMENDATION_RANK else "approve"
    right_value = right if right in RECOMMENDATION_RANK else "approve"
    return left_value if RECOMMENDATION_RANK[left_value] >= RECOMMENDATION_RANK[right_value] else right_value


def _required_recommendation(report: dict[str, Any]) -> str:
    required = "approve"
    if str(report.get("risk_level") or "").lower() == "high":
        required = "needs_human_review"

    finding_requirement = minimum_recommendation_from_findings(report.get("findings") or [])
    if finding_requirement:
        required = stricter_recommendation(required, finding_requirement)
    return required


def _recommendation_rank(value: str) -> int:
    return RECOMMENDATION_RANK.get(value, -1)
