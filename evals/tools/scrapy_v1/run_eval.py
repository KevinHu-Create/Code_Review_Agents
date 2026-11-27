#!/usr/bin/env python3
"""Offline fixed-query retrieval evaluation; no reviewer, judge, or model calls."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parents[2]
REPO_ID = "https://github.com/scrapy/scrapy"
DEVELOPMENT_PINS = {
    "case_baeaab68493a": (
        "929d665a74333434c9cede7133ea4f0707dbf9a6",
        "bcef96570bae6f1cc4321b1da40e1fe87da75f0c",
    ),
    "case_f4c08161c960": (
        "b1b2c53f6eb0be8c5c96966c04e1e85acbf35be1",
        "af30cfea120a0b0853984bedc350e8dc114bba25",
    ),
}


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text())


def source_lines(text):
    """Git line numbers count LF only; retain CR and every original terminator."""
    parts = text.split("\n")
    return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def independent_git(arguments, *, timeout=30):
    # Ambient Git directories/config and replace refs must not alter the verifier.
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1",
                       GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return subprocess.run(
        ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null",
         "-c", "protocol.allow=never", "-c", "protocol.file.allow=always", *arguments],
        check=True, capture_output=True, timeout=timeout, env=environment,
    )


def git_blob(repository, sha, path):
    """Independent verifier: use Git directly, never tool search candidates."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("invalid source SHA")
    parts = PurePosixPath(path).parts
    if not path or path.startswith("/") or ".." in parts or ".git" in parts or "\\" in path or "\x00" in path:
        raise ValueError("invalid source path")
    return independent_git(["-C", str(repository), "show", f"{sha}:{path}"]).stdout


def audit_response(repository, snapshot, arguments, response):
    """Validate every delivered match against the independently read pinned blob."""
    audit = {"metadata_valid": False, "delivered_match_count": 0,
             "verified_match_count": 0, "verified_match_indexes": [], "errors": []}
    if response.get("status") != "ok":
        return audit
    result = response.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("matches"), list):
        audit["errors"].append("successful response lacks a matches array")
        return audit
    audit["delivered_match_count"] = len(result["matches"])
    revision = arguments.get("revision", "head")
    expected_sha = snapshot.get(f"{revision}_sha") if revision in ("head", "base") else None
    for field, expected in (("sha", expected_sha), ("revision", revision), ("repo", snapshot["repo_id"])):
        if expected is None or result.get(field) != expected:
            audit["errors"].append(f"response {field} does not match server-pinned request")
    if audit["errors"]:
        return audit
    for index, match in enumerate(result["matches"]):
        try:
            if not isinstance(match, dict):
                raise ValueError("match is not an object")
            path, start, end, code = (match[key] for key in ("path", "start_line", "end_line", "code"))
            if type(start) is not int or type(end) is not int or start < 1 or end < start or not isinstance(code, str):
                raise ValueError("invalid source range or code")
            if "sha" in match and match["sha"] != expected_sha:
                raise ValueError("match SHA differs from pinned revision")
            blob = git_blob(repository, expected_sha, path)
            blob_lines = source_lines(blob.decode("utf-8"))
            blob_object_sha = hashlib.sha1(f"blob {len(blob)}\0".encode() + blob).hexdigest()
            if match.get("blob_sha") != blob_object_sha or match.get("content_sha256") != digest(blob):
                raise ValueError("source blob identity or byte digest differs from independent Git source")
            if end > len(blob_lines) or code != "".join(blob_lines[start - 1:end]):
                raise ValueError("delivered source text differs from actual Git blob/range")
        except (KeyError, TypeError, ValueError, UnicodeError, subprocess.SubprocessError) as exc:
            audit["errors"].append(f"match {index}: {type(exc).__name__}: {exc}")
        else:
            audit["verified_match_indexes"].append(index)
    audit["verified_match_count"] = len(audit["verified_match_indexes"])
    audit["metadata_valid"] = not audit["errors"]
    return audit


def delivered_lines(calls):
    """Only source text actually delivered by successful, verified responses counts."""
    lines = {}
    for call in calls:
        response, audit = call["response"], call["audit"]
        if response.get("status") != "ok":
            continue
        result = response["result"]
        for index in audit["verified_match_indexes"]:
            match = result["matches"][index]
            for offset, text in enumerate(source_lines(match["code"])):
                lines[(result["sha"], match["path"], match["start_line"] + offset)] = text
    return lines


def score_evidence(units, lines):
    results = []
    for unit in units:
        expected = source_lines(unit["code"])
        retrieved = len(expected) == unit["end_line"] - unit["start_line"] + 1 and all(
            lines.get((unit["sha"], unit["path"], unit["start_line"] + offset)) == text
            for offset, text in enumerate(expected)
        )
        results.append({key: unit[key] for key in ("unit_id", "sha", "path", "start_line", "end_line")} | {"retrieved": retrieved})
    return results


def summarize(normal_scenarios):
    calls = [call for scenario in normal_scenarios for call in scenario["calls"]]
    units = [unit for scenario in normal_scenarios for unit in scenario["evidence_units"]]
    successful = sum(call["response"].get("status") == "ok" for call in calls)
    valid = sum(call["audit"]["metadata_valid"] for call in calls)
    delivered = sum(call["audit"]["delivered_match_count"] for call in calls)
    verified = sum(call["audit"]["verified_match_count"] for call in calls)
    retrieved = sum(unit["retrieved"] for unit in units)
    complete = sum(bool(scenario["evidence_units"]) and all(unit["retrieved"] for unit in scenario["evidence_units"])
                   for scenario in normal_scenarios)
    return {
        "scenario_count": len(normal_scenarios), "planned_call_count": len(calls),
        "successful_call_count": successful, "call_success_rate": ratio(successful, len(calls)),
        "valid_response_call_count": valid, "valid_response_rate": ratio(valid, len(calls)),
        "expected_evidence_units": len(units), "retrieved_evidence_units": retrieved,
        "expected_evidence_retrieval_rate": ratio(retrieved, len(units)),
        "complete_evidence_scenario_count": complete, "complete_evidence_rate": ratio(complete, len(normal_scenarios)),
        "delivered_source_matches": delivered, "verified_source_matches": verified,
        "source_integrity_rate": ratio(verified, delivered),
        "execution_status_counts": dict(Counter(call["response"].get("status", "invalid") for call in calls)),
    }


def verify_fixtures(repository, fixtures, expectations):
    for snapshot in fixtures["snapshots"].values():
        if snapshot["split"] != "development" or snapshot["repo_id"] != REPO_ID:
            raise ValueError("only the declared Scrapy development snapshots are allowed")
        if DEVELOPMENT_PINS.get(snapshot["case_id"]) != (snapshot["head_sha"], snapshot["base_sha"]):
            raise ValueError("snapshot does not match the development allowlist")
    ids = [scenario["scenario_id"] for scenario in fixtures["normal_scenarios"]]
    if len(ids) != len(set(ids)) or set(ids) != set(expectations["normal_scenarios"]):
        raise ValueError("normal scenario/expectation IDs differ or repeat")
    for scenario in fixtures["normal_scenarios"]:
        if not scenario["calls"]:
            raise ValueError("normal scenario must have planned tool calls")
        snapshot = fixtures["snapshots"][scenario["snapshot"]]
        units = expectations["normal_scenarios"][scenario["scenario_id"]]
        if not units or len({unit["unit_id"] for unit in units}) != len(units):
            raise ValueError("normal scenario needs unique evidence unit IDs")
        for unit in units:
            if unit["sha"] not in (snapshot["head_sha"], snapshot["base_sha"]):
                raise ValueError("expected evidence escapes the pinned snapshot")
            blob = git_blob(repository, unit["sha"], unit["path"])
            if type(unit["start_line"]) is not int or type(unit["end_line"]) is not int or unit["start_line"] < 1 or unit["end_line"] < unit["start_line"]:
                raise ValueError("invalid expected evidence line range")
            selected = source_lines(blob.decode("utf-8"))[unit["start_line"] - 1:unit["end_line"]]
            if digest(blob) != unit["blob_sha256"] or "".join(selected) != unit["code"] or len(selected) != unit["end_line"] - unit["start_line"] + 1:
                raise ValueError("expected evidence does not match independent Git source")


def boundary_passes(expected, calls):
    if len(calls) != 1:
        return False
    call = calls[0]
    response = call["response"]
    if expected["behavior"] == "error":
        return (response.get("status") == "error" and response.get("result") is None
                and isinstance(response.get("error"), dict)
                and response["error"].get("code") in expected["error_codes"])
    if response.get("status") != "ok" or not call["audit"]["metadata_valid"]:
        return False
    result = response["result"]
    if expected["behavior"] == "empty":
        return result["matches"] == [] and result.get("truncated") is False
    if expected["behavior"] == "truncated":
        return result.get("truncated") is True
    raise ValueError("unknown boundary expectation")


def run_evaluation(*, fixture_root=ROOT, source_bundle=None, max_output_chars=None):
    """The trusted runner sees grader data; each tool sees only its pinned repository."""
    fixture_root = Path(fixture_root)
    source_bundle = Path(source_bundle) if source_bundle else PROJECT_ROOT / "evals/data/scrapy.bundle"
    fixture_bytes = (fixture_root / "fixtures/queries.json").read_bytes()
    expectation_bytes = (fixture_root / "grader_only/expectations.json").read_bytes()
    fixtures, expectations = json.loads(fixture_bytes), json.loads(expectation_bytes)
    sys.path.insert(0, str(PROJECT_ROOT / "src"))
    from github_ai_review.source_tools import SnapshotRepository
    from github_ai_review.review_tools import ReviewToolRegistry

    normal, boundary = [], []
    with tempfile.TemporaryDirectory(prefix="scrapy-retrieval-eval-") as directory:
        repository = Path(directory) / "source.git"
        independent_git(["clone", "--bare", "--quiet",
                         str(source_bundle), str(repository)], timeout=120)
        verify_fixtures(repository, fixtures, expectations)
        for group, destination in (("normal_scenarios", normal), ("boundary_scenarios", boundary)):
            for scenario in fixtures[group]:
                snapshot = fixtures["snapshots"][scenario["snapshot"]]
                backend = SnapshotRepository(repository, repo_id=snapshot["repo_id"],
                                             head_sha=snapshot["head_sha"], base_sha=snapshot["base_sha"])
                budget = max_output_chars if max_output_chars is not None and group == "normal_scenarios" else scenario["max_output_chars"]
                registry = ReviewToolRegistry(backend, max_output_chars=budget)
                calls = []
                for index, planned in enumerate(scenario["calls"]):
                    call_id = f"{scenario['scenario_id']}:{index + 1}"
                    try:
                        response = registry.call(planned["name"], planned["arguments"], call_id=call_id)
                    except Exception as exc:
                        # Keep every planned attempt in the denominator, including an unexpected failure.
                        response = {"status": "error", "name": planned["name"], "call_id": call_id,
                                    "result": None, "error": {"code": "runner_exception", "type": type(exc).__name__}, "elapsed_ms": None}
                    calls.append({"request": planned, "response": response,
                                  "audit": audit_response(repository, snapshot, planned["arguments"], response)})
                record = {"scenario_id": scenario["scenario_id"], "snapshot": scenario["snapshot"],
                          "max_output_chars": budget, "calls": calls}
                if group == "normal_scenarios":
                    record["purpose"] = scenario["purpose"]
                    record["evidence_units"] = score_evidence(expectations[group][scenario["scenario_id"]], delivered_lines(calls))
                    record["complete_evidence"] = all(unit["retrieved"] for unit in record["evidence_units"])
                else:
                    record["expected_behavior"] = expectations["boundary_expectations"][scenario["scenario_id"]]
                    record["passed"] = boundary_passes(record["expected_behavior"], calls)
                destination.append(record)
    report = {
        "schema_version": "1.3", "runner_version": "1.3.0", "evaluation_kind": "fixed_query_tool_retrieval",
        "evaluation_domain": "tools", "evaluation_layer": "tools",
        "created_at": datetime.now(timezone.utc).isoformat(), "dataset_id": fixtures["dataset_id"],
        "fixtures_sha256": digest(fixture_bytes), "expectations_sha256": digest(expectation_bytes),
        "implementation_sha256": {name: digest((PROJECT_ROOT / name).read_bytes()) for name in (
            "src/github_ai_review/source_tools.py", "src/github_ai_review/review_tools.py", "evals/tools/scrapy_v1/run_eval.py")},
        "snapshots": fixtures["snapshots"], "normal_metrics": summarize(normal), "normal_scenarios": normal,
        "boundary_summary": {"scenario_count": len(boundary), "passed": sum(item["passed"] for item in boundary),
                             "excluded_from_normal_metrics": True},
        "boundary_scenarios": boundary,
        "limitations": [
            "Fixed public queries measure tool retrieval, not model query selection or business review.",
            "Only two development snapshots of one known ACL family; no holdout labels or examples are inspected.",
            "Evidence units are task opportunities and repeat across scenarios; they are not independent defects.",
            "Source metadata integrity and evidence coverage do not establish semantic review correctness.",
            "The trusted runner clones a historical bundle; model-facing tools expose only server-pinned base/head revisions.",
            "No reviewer, aggregator, semantic judge, cloud service or paid model was called.",
            "Rates with zero denominators are null; failed and timed-out calls remain in planned-call denominators.",
        ],
    }
    validate_report(report)
    return report


def validate_report(report):
    """Cross-field output checks complement the published JSON Schema."""
    if (report["evaluation_kind"] != "fixed_query_tool_retrieval" or report["schema_version"] != "1.3"
            or report.get("evaluation_domain") != "tools" or report.get("evaluation_layer") != "tools"):
        raise ValueError("invalid report identity")
    if report["normal_metrics"] != summarize(report["normal_scenarios"]):
        raise ValueError("metrics disagree with delivered call records")
    if report["boundary_summary"]["excluded_from_normal_metrics"] is not True:
        raise ValueError("boundary cases must remain separate")
    boundaries = report["boundary_scenarios"]
    if report["boundary_summary"]["scenario_count"] != len(boundaries) or report["boundary_summary"]["passed"] != sum(item["passed"] for item in boundaries):
        raise ValueError("boundary summary disagrees with records")


def markdown_report(report):
    metrics = report["normal_metrics"]
    def percent(value):
        return "null / not applicable" if value is None else f"{value:.1%}"
    lines = ["# Scrapy development tool retrieval evaluation", "", "Domain: business. Layer: tools. Fixed queries; no model or end-to-end review benchmark.", "",
             "| Measure | Result |", "| --- | --- |",
             f"| Planned normal calls | {metrics['planned_call_count']} |",
             f"| Call success | {metrics['successful_call_count']}/{metrics['planned_call_count']} ({percent(metrics['call_success_rate'])}) |",
             f"| Valid source responses | {metrics['valid_response_call_count']}/{metrics['planned_call_count']} ({percent(metrics['valid_response_rate'])}) |",
             f"| Expected evidence units retrieved | {metrics['retrieved_evidence_units']}/{metrics['expected_evidence_units']} ({percent(metrics['expected_evidence_retrieval_rate'])}) |",
             f"| Scenarios with complete evidence | {metrics['complete_evidence_scenario_count']}/{metrics['scenario_count']} ({percent(metrics['complete_evidence_rate'])}) |",
             f"| Delivered source match integrity | {metrics['verified_source_matches']}/{metrics['delivered_source_matches']} ({percent(metrics['source_integrity_rate'])}) |",
             "",
             "## Normal scenarios", "", "| Scenario | Retrieved / expected | Complete |", "| --- | --- | --- |"]
    for scenario in report["normal_scenarios"]:
        units = scenario["evidence_units"]
        lines.append(f"| {scenario['scenario_id']} | {sum(unit['retrieved'] for unit in units)}/{len(units)} | {scenario['complete_evidence']} |")
    lines.extend(["", "## Separate boundary checks", "", "| Scenario | Expected | Passed |", "| --- | --- | --- |"])
    for scenario in report["boundary_scenarios"]:
        lines.append(f"| {scenario['scenario_id']} | {scenario['expected_behavior']['behavior']} | {scenario['passed']} |")
    lines.extend(["", "## Scope and limitations", ""] + [f"- {item}" for item in report["limitations"]])
    lines.extend(["", "The adjacent JSON contains fixed revisions, input digests, complete delivered responses, independent source audits and evidence-level scores.", ""])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=PROJECT_ROOT / "reports/tools/latest")
    parser.add_argument("--max-output-chars", type=int, help="Override normal-case delivery budgets to measure truncation; boundaries retain their own budgets.")
    args = parser.parse_args()
    report = run_evaluation(max_output_chars=args.max_output_chars)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "latest.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    (args.output_dir / "latest.md").write_text(markdown_report(report))
    print(json.dumps({"normal_metrics": report["normal_metrics"], "boundary_summary": report["boundary_summary"],
                      "report": str(args.output_dir / "latest.md")}, indent=2))


if __name__ == "__main__":
    main()
