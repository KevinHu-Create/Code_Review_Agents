"""Offline findings protocol tests; fixtures are not measured model results."""
import pytest
from evals.business.scoring import (canonical_sha256, judgment_template, score_window,
                                    JUDGE_PROTOCOL_SHA256, reference_findings)
from evals.business.references import validate_reference
from evals.business.coverage import measure_scope


def freeze(value):
    value["release_sha256"] = canonical_sha256({k: v for k, v in value.items() if k != "release_sha256"})
    return value


def reference(count=2):
    return freeze({"schema_version": "finding-reference-1", "dataset_id": "fixture", "split": "development",
        "status": "frozen", "release_version": "fixture-1", "corpus_sha256": "fixture", "provenance": {},
        "windows": [{"window_id": "march", "start": "2024-03-01T00:00:00Z", "end": "2024-04-01T00:00:00Z",
            "findings": [{"finding_id": f"F{i}", "title": "Conditional compatibility concern",
                "concern": "Check API compatibility under a specific dependency version",
                "notes": ["Dependency behavior remains a conditional concern"], "event_ids": ["e1"], "paths": ["a.py"],
                "observations": [{"at": "2024-03-02T00:00:00Z", "commit": "abc", "note": "Source note"}],
                "annotation_source": "fixture"} for i in range(count)]}]})


def output(n=2):
    return {"run_id": "contestant", "status": "partial", "report": {"findings": [
        {"title": f"Concern {i}"} for i in range(n)]}}


def judge(g, report, decisions, complete=True):
    result = judgment_template(g, "march", report)
    result.update(evaluator={"run_id": "judge", "actual_model": "offline-fixture", "fresh_context": True,
        "independent_of_contestant": True, "protocol_sha256": JUDGE_PROTOCOL_SHA256},
        inventory_complete=complete, decisions=decisions)
    return result


def decision(cid, refs=(), status=None):
    return {"candidate_id": cid, "decision": status or ("matched" if refs else "unmatched"),
        "matches": [{"reference_id": r, "rationale": "Same concrete concern"} for r in refs],
        "rationale": "Independent semantic decision fixture"}


def test_uncertain_is_eligible_and_unknown_fix_does_not_gate_match():
    g, report = reference(), output()
    j = judge(g, report, [decision("C0001", ["F0"]), decision("C0002")])
    result = score_window(g, "march", report, j)["finding_quality"]
    assert result["reference_finding_coverage"] == {"numerator": 1, "denominator": 2, "value": .5, "pending_lower_bound": None}
    assert result["unmatched_reference_findings"] == ["F1"]
    assert result["unmatched_candidate_findings"] == ["C0002"]
    assert "precision" not in result


def test_no_certification_or_evidence_annotation_is_required():
    g = reference()
    finding = g["windows"][0]["findings"][0]
    assert set(finding) == {"finding_id", "title", "concern", "notes", "event_ids", "paths", "observations", "annotation_source"}
    assert set(finding["observations"][0]) == {"at", "commit", "note"}
    validate_reference(g)


def test_published_schema_matches_runtime_contract():
    import json
    from pathlib import Path
    from evals.business.references import REFERENCE_SCHEMA
    path = Path(__file__).resolve().parents[2] / "evals/business/finding.schema.json"
    assert json.loads(path.read_text()) == REFERENCE_SCHEMA


@pytest.mark.parametrize("field", ["certainty", "eligibility", "accepted_risk", "evidence"])
def test_retired_label_fields_cannot_reenter_reference(field):
    from jsonschema import ValidationError
    g = reference()
    g["windows"][0]["findings"][0][field] = "legacy"
    with pytest.raises(ValidationError):
        validate_reference(freeze(g))


def test_all_deprecated_business_metrics_are_absent():
    result = score_window(reference(), "march", output())
    retired = {"recall", "precision", "grounding_rate", "calibration_rate", "severity_accuracy",
               "recommendation_accuracy", "assertion_quality", "evidence_support", "state_accuracy"}
    assert not retired.intersection(result)
    assert not retired.intersection(result["finding_quality"])


def test_repeated_candidate_matches_count_reference_only_once():
    g, report = reference(), output()
    result = score_window(g, "march", report, judge(g, report, [
        decision("C0001", ["F0"]), decision("C0002", ["F0"])]))["finding_quality"]
    assert result["candidate_finding_count"] == 2
    assert result["reference_finding_coverage"]["numerator"] == 1


def test_one_multi_concern_record_can_match_two_refs_with_separate_rationales():
    g, report = reference(), output(1)
    result = score_window(g, "march", report, judge(g, report, [decision("C0001", ["F0", "F1"])]))
    assert result["finding_quality"]["reference_finding_coverage"]["value"] == 1


def test_pending_judgments_are_not_invented_misses():
    g, report = reference(), output()
    result = score_window(g, "march", report)["finding_quality"]
    assert result["reference_finding_coverage"]["value"] is None
    assert result["pending_reference_findings"] == ["F0", "F1"]
    assert result["unmatched_reference_findings"] == []
    assert result["unmatched_candidate_findings"] == []


def test_failed_run_keeps_reference_denominator():
    g, report = reference(), output(0)
    report.update(status="failed", report=None)
    result = score_window(g, "march", report, judge(g, report, []))["finding_quality"]
    assert result["reference_finding_coverage"]["value"] == 0
    assert result["reference_finding_count"] == 2


def test_empty_reference_is_not_100_percent():
    g, report = reference(0), output(0)
    result = score_window(g, "march", report, judge(g, report, []))
    assert result["finding_quality"]["reference_finding_coverage"]["value"] is None


@pytest.mark.parametrize("mutation", ["output", "gold", "duplicate", "foreign", "missing", "self"])
def test_judgment_identity_and_inventory_guards(mutation):
    g, report = reference(), output(1)
    j = judge(g, report, [decision("C0001", ["F0"])])
    if mutation == "output": j["output_sha256"] = "0" * 64
    if mutation == "gold": j["gold_release_sha256"] = "0" * 64
    if mutation == "duplicate": j["decisions"] *= 2
    if mutation == "foreign": j["decisions"][0]["matches"][0]["reference_id"] = "unknown"
    if mutation == "missing": j["decisions"] = []
    if mutation == "self": j["evaluator"]["run_id"] = "contestant"
    with pytest.raises(ValueError):
        score_window(g, "march", report, j)


def test_future_evidence_is_rejected_but_uncertainty_is_not():
    g = reference()
    validate_reference(g)
    g["windows"][0]["findings"][0]["observations"][0]["at"] = "2024-08-01T00:00:00Z"
    with pytest.raises(ValueError, match="cutoff"):
        validate_reference(freeze(g))



def test_scope_uses_integrations_not_unique_paths_and_counts_unattempted():
    events = [{"id": "e1", "pr": {"number": 1}, "changed_paths": ["a.py"]},
              {"id": "e2", "pr": {"number": 2}, "changed_paths": ["a.py"]},
              {"id": "e3", "pr": None, "changed_paths": ["binary.dat"]}]
    chunks = {"e1": [{"chunk_id": "c1", "file": "a.py"}, {"chunk_id": "c2", "file": "a.py"}],
              "e2": [{"chunk_id": "c3", "file": "a.py"}], "e3": []}
    call = lambda cid, status: {"request": {"name": "chunk_review", "payload": {"chunk": {"chunk_id": cid}}},
        "status": status, "response": {"chunk_id": cid} if status == "success" else None}
    artifacts = [{"event": events[0], "status": "partial", "result": {"pr_report": {}},
                  "calls": [call("c1", "failed"), call("c1", "success"), call("c2", "failed")]},
                 {"event": events[2], "status": "failed", "coverage": {"files_without_text_review": ["binary.dat"]}}]
    result = measure_scope({"events": events}, artifacts, chunks)
    assert result["scope_coverage"]["file_coverage"] == {"numerator": 0, "denominator": 3, "value": 0}
    assert result["scope_coverage"]["pr_report_presence"]["numerator"] == 1
    assert result["scope_coverage"]["pr_coverage"]["numerator"] == 0
    assert result["execution_coverage"]["chunk_completion"]["numerator"] == 1
    assert result["execution_coverage"]["failed_chunk_count"] == 1
    assert result["execution_coverage"]["omitted_chunk_count"] == 1


def test_success_without_findings_still_covers_file_but_truncation_does_not():
    event = {"id": "e", "pr": {"number": 1}, "changed_paths": ["a"]}
    chunk = {"chunk_id": "c", "file": "a"}
    artifact = {"event": event, "status": "complete", "result": {"pr_report": {"findings": []}},
        "calls": [{"request": {"name": "chunk_review", "payload": {"chunk": chunk}},
                   "status": "success", "response": {"chunk_id": "c", "findings": []}}]}
    scope = lambda: measure_scope({"events": [event]}, [artifact], {"e": [chunk]})
    assert scope()["scope_coverage"]["pr_coverage"]["value"] == 1
    artifact["coverage"] = {"truncated_paths": ["a"]}
    assert scope()["scope_coverage"]["pr_coverage"]["value"] == 0
    assert scope()["execution_coverage"]["chunk_completion"]["value"] == 1


@pytest.mark.parametrize("mutation", ["duplicate_event", "duplicate_path", "wrong_response"])
def test_scope_rejects_ambiguous_input_or_success_identity(mutation):
    event = {"id": "e", "pr": {"number": 1}, "changed_paths": ["a"]}
    chunk = {"chunk_id": "c", "file": "a"}
    artifact = {"event": event, "calls": [{
        "request": {"name": "chunk_review", "payload": {"chunk": chunk}},
        "status": "success", "response": {"chunk_id": "c"}}]}
    inputs = {"events": [event]}
    if mutation == "duplicate_event":
        inputs["events"] *= 2
    elif mutation == "duplicate_path":
        event["changed_paths"] *= 2
    else:
        artifact["calls"][0]["response"]["chunk_id"] = "other"
    with pytest.raises(ValueError):
        measure_scope(inputs, [artifact], {"e": [chunk]})


def test_chunk_plan_partition_keeps_active_attempts_separate():
    event = {"id": "e", "pr": None, "changed_paths": ["a"]}
    chunks = [{"chunk_id": str(i), "file": "a"} for i in range(4)]
    calls = [{"request": {"name": "chunk_review", "payload": {"chunk": chunk}},
              "status": status, "response": {"chunk_id": chunk["chunk_id"]} if status == "success" else None}
             for chunk, status in zip(chunks, ["success", "failed", "running"])]
    artifact = {"event": event, "status": "running", "calls": calls}
    result = measure_scope({"events": [event]}, [artifact], {"e": chunks})["execution_coverage"]
    assert result["chunk_completion"] == {"numerator": 1, "denominator": 4, "value": .25}
    assert [result[k] for k in ("failed_chunk_count", "omitted_chunk_count", "unfinished_chunk_count")] == [1, 1, 1]
    artifact["status"] = "failed"
    terminal = measure_scope({"events": [event]}, [artifact], {"e": chunks})["execution_coverage"]
    assert terminal["failed_chunk_count"] == 2
    assert terminal["unfinished_chunk_count"] == 0


def test_empty_scope_has_no_invented_perfect_scores():
    result = measure_scope({"events": []}, [], {})
    assert result["scope_coverage"]["pr_coverage"]["value"] is None
    assert result["scope_coverage"]["file_coverage"]["value"] is None
    assert result["execution_coverage"]["chunk_completion"]["value"] is None
