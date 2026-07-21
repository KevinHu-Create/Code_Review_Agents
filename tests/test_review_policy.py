from github_ai_review.review_policy import (
    minimum_recommendation_from_findings,
    normalize_review_recommendation,
    stricter_recommendation,
)


def test_high_risk_cannot_be_approved() -> None:
    original = {"risk_level": "high", "findings": [], "recommendation": "approve"}

    normalized = normalize_review_recommendation(original)

    assert normalized["recommendation"] == "needs_human_review"
    assert original["recommendation"] == "approve"


def test_high_finding_requires_changes() -> None:
    normalized = normalize_review_recommendation(
        {
            "risk_level": "medium",
            "findings": [{"severity": "high"}],
            "recommendation": "approve",
        }
    )

    assert normalized["recommendation"] == "request_changes"


def test_medium_finding_requires_human_review() -> None:
    assert minimum_recommendation_from_findings([{"severity": "medium"}]) == "needs_human_review"


def test_stricter_recommendation_keeps_stronger_value() -> None:
    assert stricter_recommendation("approve", "needs_human_review") == "needs_human_review"
    assert stricter_recommendation("request_changes", "needs_human_review") == "request_changes"
