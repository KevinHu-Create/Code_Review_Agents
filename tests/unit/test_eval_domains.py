from types import SimpleNamespace
import pytest
from evals.catalog import DOMAINS, check_owners
from evals import run
from evals.trajectory.report import summarize


def test_exactly_four_domains_with_unique_owners():
    assert set(DOMAINS) == {"system", "tools", "trajectory", "business"}
    owners = check_owners()
    assert owners["tests/unit/test_review_tools.py"] == "tools"
    assert owners["tests/unit/test_tracing.py"] == "trajectory"
    assert owners["tests/unit/test_checkpoint_contracts.py"] == "system"
    assert owners["tests/unit/test_business_scoring.py"] == "business"


def test_old_scoring_and_label_entry_points_are_removed():
    from evals.catalog import PROJECT
    from evals.business import windowset, references
    assert not hasattr(windowset, "validate_gold")
    assert not hasattr(windowset, "validate_verification")
    assert not hasattr(references, "migrate_lifecycle_reference")
    for name in ("legacy_lifecycle_scoring.py", "golden.schema.json", "golden.development.json",
                 "verification.development.json", "legacy.ANNOTATE.en.md", "run.py", "catalog.py", "suites.json"):
        assert not (PROJECT / "evals/business" / name).exists()


@pytest.mark.parametrize("domain,tail", [
    ("tools", ["--output-dir", "reports/tools/x"]),
    ("trajectory", ["--trace", "some.json"]),
    ("business", ["assess", "--run-dir", "old", "--output-dir", "new"]),
])
def test_dispatch_has_no_implicit_model_calls(monkeypatch, domain, tail):
    calls = []
    monkeypatch.setattr(run.subprocess, "run", lambda command, **kw:
                        calls.append(command) or SimpleNamespace(returncode=0))
    assert run.main(["evaluate", domain, *tail]) == 0
    assert len(calls) == 1
    assert "end_to_end.py" not in " ".join(calls[0])


def test_no_combined_evaluation_score():
    with pytest.raises(SystemExit):
        run.main(["evaluate", "all"])


def test_trajectory_separates_reconciliation_and_unknown_cost():
    result = summarize({"events": [
        {"status": "error", "error": {"type": "side_effect_recovery", "message": "provider_result_unrecoverable"}},
        {"status": "error", "error": {"type": "RateLimitError", "message": "429"}},
        {"status": "success"}], "aggregate": {"total_tokens": 42}})
    assert result["recorded_attempt_count"] == 3
    assert result["local_recovery_check_count"] == 1
    assert result["remote_http_request_count"] is None
    assert result["reported_usage"]["estimated_cost_usd"] is None
