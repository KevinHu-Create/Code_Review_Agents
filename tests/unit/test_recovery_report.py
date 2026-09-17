"""The evaluator's counters/oracle must fail honestly, too."""
from copy import deepcopy

import pytest

from tests.support.recovery.report import aggregate, build_report, percentile
from tests.support.recovery.workload import business_projection


def trial(status="passed", **extra):
    return {"scenario": "chunk_partial", "provider": "idempotency", "category": "recovery", "status": status,
            "business_equal": status == "passed", **extra}


def test_failures_and_unmeasured_timeouts_stay_in_denominator():
    report = aggregate([trial(), trial("failed", error={"type": "TimeoutError"})])
    assert report["recovery_success_rate"] == report["business_equal_rate"] == .5
    assert report["unmeasured_recovery_trials"] == 2
    assert report["conditional_iid_zero_failure_upper_95"] is None


def test_negative_and_versioning_trials_cannot_inflate_recovery_success():
    report = aggregate([trial(), {**trial(), "category": "rejection", "correct_rejection": True},
                        {**trial(), "category": "versioning", "correct_new_revision": True}])
    assert report["recovery_trials"] == report["negative_trials"] == report["versioning_trials"] == 1
    assert report["correct_rejections"] == report["correct_version_updates"] == 1


def test_conditional_bound_is_never_labelled_a_production_claim():
    report = aggregate([trial() for _ in range(300)])
    assert .0099 < report["conditional_iid_zero_failure_upper_95"] < .01
    assert report["iid_bound_applicable"] is False


@pytest.mark.parametrize("values,expected", [([], None), ([3], 3), ([1, 2, 3, 4, 5], 5)])
def test_percentile_handles_missing_and_small_samples(values, expected):
    assert percentile(values, .95) == expected


def test_partial_selection_and_environment_failure_cannot_look_like_full_pass():
    report = build_report([trial()], {}, 1, 1)
    assert report["selected_suite_passed"] is False
    assert report["full_matrix_selected"] is False and report["missing_scenarios"]


def test_business_oracle_ignores_only_declared_operational_fields():
    original = {"report": {"summary": "business", "timestamp": "business time"},
                "state": {"context": {"repository": "frozen"}, "_durability": {"input_generation": 0},
                          "artifacts": {"pr_reviews": []}, "execution": {"failed_pr_reviews": [], "run_id": "one"}}}
    resumed = deepcopy(original)
    resumed["state"]["execution"].update(run_id="two", retry_count=3)
    assert business_projection(original) == business_projection(resumed)
    resumed["report"]["timestamp"] = "changed business time"
    assert business_projection(original) != business_projection(resumed)
