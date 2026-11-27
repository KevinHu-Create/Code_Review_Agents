#!/usr/bin/env python3
"""Inspect an existing sealed run under the finding protocol; never call a model.

Outputs go to a NEW directory, not the historical run being assessed.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys

PROJECT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(PROJECT), str(PROJECT / "src")]
from evals.business.end_to_end import (atomic_json, load_verified_result, safe_output, validate_reference)
from evals.business.execute import _read_sealed
from evals.business.inputs import load_prepared_window
from evals.business.coverage import measure_scope
from evals.business.scoring import (score_window, candidates, judgment_template, reference_findings,
                                    JUDGMENT_SCHEMA, JUDGE_INSTRUCTIONS, canonical_sha256)
from evals.trajectory.report import summarize
from github_ai_review.chunking import build_review_chunks


def scope_from_run(path, artifact):
    manifest = _read_sealed(path / "execution-manifest.json")
    current = hashlib.sha256((PROJECT / "src/github_ai_review/chunking.py").read_bytes()).hexdigest()
    recorded = manifest["config"]["implementation_sha256"]["src/github_ai_review/chunking.py"]
    if current != recorded:
        raise ValueError("Cannot reconstruct historical chunk plan with changed chunker")
    config = manifest["config"]["production_config"]
    artifacts = [_read_sealed(path / a["artifact"]) for a in artifact["events"]]
    with load_prepared_window(path) as prepared:
        plan = {}
        for i, event in enumerate(prepared.input_data["events"], 1):
            chunks, _ = build_review_chunks(prepared.files_by_event[event["id"]],
                pr_number=event["pr"]["number"] if event.get("pr") else -i,
                max_chunk_chars=config["max_chunk_chars"])
            plan[event["id"]] = chunks
        return measure_scope(prepared.input_data, artifacts, plan), artifacts


def assess(run, window, output, level="window", judgments=None, reference=None):
    run, output = safe_output(run), safe_output(output)
    if output == run or output.is_relative_to(run) or run.is_relative_to(output):
        raise ValueError("Assessment must not overwrite or nest inside a historical run")
    if output.exists():
        raise ValueError("Assessment output already exists; choose a new directory")
    path = run / window
    artifact = load_verified_result(path, window)
    coverage, children = scope_from_run(path, artifact)
    gold = validate_reference(reference)
    if level == "window":
        candidate_report = artifact
    else:
        records = []
        for child in children:
            if level == "pr":
                findings = ((child.get("result") or {}).get("pr_report") or {}).get("findings", [])
                records.extend({**f, "source_event_id": child["event"]["id"]} for f in findings)
            elif level == "chunk":
                # Latest successful output per logical chunk, not each retry.
                reviews = {c["response"]["chunk_id"]: c["response"] for c in child["calls"]
                           if c["status"] == "success" and c["request"]["name"] == "chunk_review"}
                records.extend({**f, "source_event_id": child["event"]["id"], "source_chunk_id": cid}
                               for cid, review in reviews.items() for f in review["findings"])
            else:
                raise ValueError("Unknown report level")
        candidate_report = {"run_id": artifact["run_id"], "status": artifact["status"],
            "window_id": window, "report_level": level, "report": {"findings": records}}
    score = score_window(gold, window, candidate_report, judgments)
    score.update(coverage)
    score["report_level"] = level
    trace = json.loads((path / "model-trace.json").read_text())
    packet = {"purpose": "independent_judgment_only_never_contestant_input",
        "report_level": level, "window_id": window, "report": candidate_report,
        "original_result_sha256": canonical_sha256(artifact),
        "reference_findings": reference_findings(gold, window),
        "candidates": candidates(candidate_report), "instructions": JUDGE_INSTRUCTIONS,
        "judgment_schema": JUDGMENT_SCHEMA,
        "judgment_template": judgment_template(gold, window, candidate_report),
        "source_bundle": str(path / "source.bundle"), "source_input": str(path / "input.json")}
    output.mkdir(parents=True, exist_ok=False)
    atomic_json(output / "business.json", score)
    atomic_json(output / "trajectory.json", summarize(trace))
    atomic_json(output / "judge-packet.json", packet)
    return score


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--window", default="dev-mar")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--level", choices=["window", "pr", "chunk"], default="window")
    parser.add_argument("--judgments", type=Path)
    parser.add_argument("--reference", type=Path)
    args = parser.parse_args(argv)
    decisions = json.loads(args.judgments.read_text()) if args.judgments else None
    result = assess(args.run_dir, args.window, args.output_dir, args.level, decisions, args.reference)
    print(json.dumps({"status": result["score_status"], "report_level": args.level,
                      "finding_quality": result["finding_quality"],
                      "pr_coverage": result["scope_coverage"]["pr_coverage"],
                      "file_coverage": result["scope_coverage"]["file_coverage"],
                      "chunk_completion": result["execution_coverage"]["chunk_completion"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
