"""Retrieval scoring against real local Git objects, without model calls."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from github_ai_review.review_tools import ReviewToolRegistry
from github_ai_review.source_tools import SnapshotRepository


EVAL_ROOT = Path(__file__).resolve().parents[2] / "evals/tools/scrapy_v1"
spec = importlib.util.spec_from_file_location("scrapy_retrieval_eval", EVAL_ROOT / "run_eval.py")
evaluation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluation)


@pytest.fixture
def source_repository(tmp_path):
    repository = tmp_path / "source"
    repository.mkdir()
    evaluation.independent_git(["init", "--quiet", str(repository)])
    (repository / "sample.py").write_bytes("".join(f"VALUE_{index} = {index}\n" for index in range(1, 501)).encode())
    (repository / "line_endings.py").write_bytes("FIRST = 'x'\r\nSECOND = '\u2028'\n".encode())
    evaluation.independent_git(["-C", str(repository), "add", "."])
    evaluation.independent_git(["-C", str(repository), "-c", "user.name=Retrieval Test", "-c",
                                "user.email=retrieval-test@example.invalid", "commit", "--quiet", "-m", "Synthetic test source"])
    sha = evaluation.independent_git(["-C", str(repository), "rev-parse", "HEAD"]).stdout.decode().strip()
    snapshot = {"repo_id": "synthetic/retrieval-test", "head_sha": sha, "base_sha": sha}
    backend = SnapshotRepository(repository, repo_id=snapshot["repo_id"], head_sha=sha, base_sha=sha)
    return repository, snapshot, backend


def evidence_unit(repository, snapshot, path="sample.py", start=1, end=1):
    blob = evaluation.git_blob(repository, snapshot["head_sha"], path)
    return {"unit_id": "synthetic-target", "sha": snapshot["head_sha"], "path": path,
            "start_line": start, "end_line": end,
            "code": "".join(evaluation.source_lines(blob.decode())[start - 1:end]),
            "blob_sha256": evaluation.digest(blob)}


def call_record(repository, snapshot, arguments, response):
    return {"request": {"name": "read_source", "arguments": arguments}, "response": response,
            "audit": evaluation.audit_response(repository, snapshot, arguments, response)}


def test_empty_run_rates_are_null_not_success():
    metrics = evaluation.summarize([])
    for key in ("call_success_rate", "valid_response_rate", "expected_evidence_retrieval_rate",
                "complete_evidence_rate", "source_integrity_rate"):
        assert metrics[key] is None
    assert metrics["planned_call_count"] == 0


@pytest.mark.parametrize("code", ["execution_error", "timeout", "absent_report"])
def test_failed_planned_call_retains_evidence_denominator(source_repository, code):
    repository, snapshot, _ = source_repository
    unit = evidence_unit(repository, snapshot)
    response = {"status": "error", "result": None, "error": {"code": code}}
    call = call_record(repository, snapshot, {"path": "sample.py"}, response)
    metrics = evaluation.summarize([{"calls": [call], "evidence_units": evaluation.score_evidence([unit], {})}])
    assert metrics["planned_call_count"] == metrics["expected_evidence_units"] == metrics["scenario_count"] == 1
    assert metrics["call_success_rate"] == metrics["expected_evidence_retrieval_rate"] == metrics["complete_evidence_rate"] == 0
    assert metrics["source_integrity_rate"] is None


def test_score_uses_delivered_source_not_unbounded_backend_candidates(source_repository):
    repository, snapshot, backend = source_repository
    arguments = {"path": "sample.py", "start_line": 1, "end_line": 500}
    raw = backend.read_source(**arguments)
    assert "VALUE_400 = 400" in raw["matches"][0]["code"]
    response = ReviewToolRegistry(backend, max_output_chars=2048).call("read_source", arguments)
    assert response["status"] == "ok" and response["result"]["delivery_truncated"]
    call = call_record(repository, snapshot, arguments, response)
    assert call["audit"]["metadata_valid"]
    units = evaluation.score_evidence([evidence_unit(repository, snapshot, start=400, end=400)], evaluation.delivered_lines([call]))
    metrics = evaluation.summarize([{"calls": [call], "evidence_units": units}])
    assert metrics["call_success_rate"] == metrics["source_integrity_rate"] == 1
    assert metrics["expected_evidence_retrieval_rate"] == metrics["complete_evidence_rate"] == 0


@pytest.mark.parametrize("field,value", [
    ("blob_sha", "0" * 40), ("content_sha256", "0" * 64),
    ("code", "wrong source\n"), ("end_line", 3), ("path", "../sample.py"),
])
def test_independent_source_audit_rejects_tampered_matches(source_repository, field, value):
    repository, snapshot, backend = source_repository
    arguments = {"path": "sample.py", "start_line": 1, "end_line": 2}
    response = ReviewToolRegistry(backend).call("read_source", arguments)
    response["result"]["matches"][0][field] = value
    call = call_record(repository, snapshot, arguments, response)
    assert call["audit"]["metadata_valid"] is False
    assert call["audit"]["verified_match_count"] == 0
    assert evaluation.delivered_lines([call]) == {}


@pytest.mark.parametrize("field,value", [("sha", "0" * 40), ("repo", "wrong/repository"), ("revision", "base")])
def test_metadata_must_match_server_pinned_request(source_repository, field, value):
    repository, snapshot, backend = source_repository
    arguments = {"path": "sample.py", "start_line": 1, "end_line": 2}
    response = ReviewToolRegistry(backend).call("read_source", arguments)
    response["result"][field] = value
    audit = evaluation.audit_response(repository, snapshot, arguments, response)
    assert audit["metadata_valid"] is False
    assert audit["verified_match_indexes"] == []


def test_independent_verifier_preserves_crlf_and_unicode_line_separators(source_repository):
    repository, snapshot, backend = source_repository
    arguments = {"path": "line_endings.py", "start_line": 1, "end_line": 2}
    response = ReviewToolRegistry(backend).call("read_source", arguments)
    call = call_record(repository, snapshot, arguments, response)
    assert call["audit"]["metadata_valid"]
    unit = evidence_unit(repository, snapshot, path="line_endings.py", start=1, end=2)
    assert evaluation.score_evidence([unit], evaluation.delivered_lines([call]))[0]["retrieved"]
    response["result"]["matches"][0]["code"] = response["result"]["matches"][0]["code"].replace("\r\n", "\n")
    assert not evaluation.audit_response(repository, snapshot, arguments, response)["metadata_valid"]


def test_independent_git_ignores_ambient_repository_and_config(source_repository, monkeypatch):
    repository, snapshot, _ = source_repository
    monkeypatch.setenv("GIT_DIR", "/no/such/repository")
    monkeypatch.setenv("GIT_WORK_TREE", "/no/such/worktree")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.worktree")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "/no/such/worktree")
    assert evaluation.git_blob(repository, snapshot["head_sha"], "sample.py").startswith(b"VALUE_1 = 1\n")


def test_complete_unit_can_be_delivered_across_multiple_verified_matches(source_repository):
    repository, snapshot, backend = source_repository
    registry = ReviewToolRegistry(backend)
    calls = []
    for line in (1, 2):
        arguments = {"path": "sample.py", "start_line": line, "end_line": line}
        calls.append(call_record(repository, snapshot, arguments, registry.call("read_source", arguments)))
    unit = evidence_unit(repository, snapshot, start=1, end=2)
    assert evaluation.score_evidence([unit], evaluation.delivered_lines(calls))[0]["retrieved"]
    assert not evaluation.score_evidence([unit], evaluation.delivered_lines(calls[:1]))[0]["retrieved"]


def test_boundary_errors_must_be_the_expected_validation_error():
    expected = {"behavior": "error", "error_codes": ["invalid_path"]}
    record = {"response": {"status": "error", "result": None, "error": {"code": "execution_error"}}}
    assert not evaluation.boundary_passes(expected, [record])
    record["response"]["error"]["code"] = "invalid_path"
    assert evaluation.boundary_passes(expected, [record])


def test_fixture_gate_rejects_non_development_scope_before_source_reads(source_repository):
    repository, _, _ = source_repository
    fixtures = evaluation.read_json(EVAL_ROOT / "fixtures/queries.json")
    expectations = evaluation.read_json(EVAL_ROOT / "grader_only/expectations.json")
    fixtures["snapshots"]["acl_introduction"]["split"] = "holdout"
    with pytest.raises(ValueError, match="development"):
        evaluation.verify_fixtures(repository, fixtures, expectations)


def test_real_development_bundle_retrieval_independent_of_business_cases():
    report = evaluation.run_evaluation()
    assert report["evaluation_domain"] == "tools"
    assert report["evaluation_layer"] == "tools"
    metrics = report["normal_metrics"]
    assert metrics["scenario_count"] == 12 and metrics["planned_call_count"] == 15
    assert metrics["retrieved_evidence_units"] == metrics["expected_evidence_units"] == 24
    assert metrics["complete_evidence_scenario_count"] == 12
    assert metrics["source_integrity_rate"] == metrics["valid_response_rate"] == 1
    assert report["boundary_summary"] == {"scenario_count": 6, "passed": 6, "excluded_from_normal_metrics": True}
    assert "acl_evidence_chain" not in report
    assert "business_recall" not in metrics and "agent_tool_invocation_rate" not in metrics
    for scenario in report["normal_scenarios"] + report["boundary_scenarios"]:
        for call in scenario["calls"]:
            payload = json.dumps(call["response"])
            assert "scrapy-source.bundle" not in payload and "grader_only" not in payload
    evaluation.validate_report(report)
    schema = evaluation.read_json(EVAL_ROOT / "schema/report.schema.json")
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(report)
    altered = deepcopy(report)
    altered["normal_metrics"]["expected_evidence_retrieval_rate"] = .5
    with pytest.raises(ValueError, match="metrics"):
        evaluation.validate_report(altered)
    for field, value in (("evaluation_domain", "reliability"), ("evaluation_layer", "end_to_end")):
        altered = deepcopy(report)
        altered[field] = value
        with pytest.raises(ValueError, match="identity"):
            evaluation.validate_report(altered)
