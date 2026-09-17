"""Honest denominators: full recoverable trials and negative trials are separate."""
from __future__ import annotations

import hashlib
import json
import math
import platform
import subprocess
from collections import defaultdict
from pathlib import Path


def fingerprint(root: Path):
    names = subprocess.check_output(["git", "ls-files", "-c", "-o", "--exclude-standard", "-z"], cwd=root).decode().split("\0")
    digest = hashlib.sha256()
    count = 0
    for name in sorted(set(names)):
        if not name or not (name.startswith(("src/", "tests/", "docs/")) or name in {"README.md", "pyproject.toml", ".gitignore"}):
            continue
        path = root/name
        digest.update(name.encode() + b"\0" + (path.read_bytes() if path.is_file() else b"<deleted>"))
        count += 1
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    return {"git_head": head, "workspace_sha256": digest.hexdigest(), "files_hashed": count,
            "python": platform.python_version(), "platform": platform.platform()}


def percentile(values, quantile):
    if not values:
        return None
    values = sorted(values)
    return values[max(0, math.ceil(len(values)*quantile)-1)]


def aggregate(records):
    recovery = [item for item in records if item["category"] == "recovery"]
    negative = [item for item in records if item["category"] == "rejection"]
    versioning = [item for item in records if item["category"] == "versioning"]
    drift = [item for item in negative if item["scenario"] == "input_drift_rejected"]
    corrupt = [item for item in negative if item["scenario"] in {"corrupt_metadata_rejected", "missing_blobs_rejected"}]
    latency = [item["recovery_seconds"] for item in recovery if "recovery_seconds" in item]
    success = sum(item["status"] == "passed" for item in recovery)
    return {"recovery_trials": len(recovery), "recovery_passed": success,
            "recovery_success_rate": success/len(recovery) if recovery else None,
            "business_equal_rate": sum(item.get("business_equal") is True for item in recovery)/len(recovery) if recovery else None,
            "negative_trials": len(negative), "correct_rejections": sum(item.get("correct_rejection") is True for item in negative),
            "drift_interception_rate": sum(item.get("correct_rejection") is True for item in drift)/len(drift) if drift else None,
            "corruption_detection_rate": sum(item.get("correct_rejection") is True for item in corrupt)/len(corrupt) if corrupt else None,
            "versioning_trials": len(versioning), "correct_version_updates": sum(item.get("correct_new_revision") is True for item in versioning),
            "committed_results_lost_observed": sum(item.get("committed_results_lost", 0) for item in recovery),
            "committed_worker_reruns_observed": sum(item.get("committed_worker_reruns", 0) for item in recovery),
            "unmeasured_recovery_trials": sum("committed_results_lost" not in item for item in recovery),
            "provider_extra_executions_observed": sum(item.get("provider_extra_executions", 0) for item in recovery),
            "recovery_seconds": {"p50": percentile(latency, .5), "p95": percentile(latency, .95), "max": max(latency) if latency else None},
            "first_progress_seconds": {label: percentile([item["first_progress_seconds"] for item in recovery if item.get("first_progress_seconds") is not None], q)
                                       for label, q in (("p50", .5), ("p95", .95), ("max", 1))},
            "conditional_iid_zero_failure_upper_95": 1-.05**(1/len(recovery)) if recovery and success == len(recovery) else None,
            "iid_bound_applicable": False}


def build_report(records, environment, selected, exitstatus):
    groups = defaultdict(list)
    for item in records:
        groups[(item["scenario"], item["provider"])].append(item)
    from tests.support.recovery.scenarios import SCENARIOS
    missing = sorted(set(item.name for item in SCENARIOS) - set(item["scenario"] for item in records))
    return {"format_version": 1, "pytest_exitstatus": int(exitstatus), "environment": environment,
            "selected_suite_passed": exitstatus == 0 and bool(records) and not environment.get("workspace_changed_during_run", False)
                                     and all(item["status"] == "passed" for item in records),
            "missing_scenarios": missing, "full_matrix_selected": not missing,
            "selected_trials": selected, "summary": aggregate(records),
            "by_scenario_provider": [{"scenario": scenario, "provider": provider, **aggregate(items)}
                                     for (scenario, provider), items in sorted(groups.items())],
            "trials": records,
            "limits": ["Finite, fixture-based evidence; not proof of production reliability or external exactly-once.",
                       "Fault barriers are deterministic; seeded workloads/concurrency are varied, not an IID production sample.",
                       "The conditional binomial upper bound is arithmetic only; iid_bound_applicable is false.",
                       "Latency includes process startup and test instrumentation; no production SLO is asserted.",
                       "Provider lookup/replay behavior is simulated; this does not establish any real provider's API contract.",
                       "Negative rejections are excluded from recovery-completion denominators; timeouts/setup failures are not dropped.",
                       "Database failure is an owned container/process crash, not host power-loss testing."]}


def save_report(path: Path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, sort_keys=True))
    summary = report["summary"]
    lines = ["# Recovery reliability evaluation", "",
             f"Workspace: `{report['environment'].get('workspace_sha256', 'unavailable')}`", "",
             f"Recovery trials: {summary['recovery_passed']}/{summary['recovery_trials']}; negative rejections: {summary['correct_rejections']}/{summary['negative_trials']}.", "",
             f"Explicit version updates: {summary['correct_version_updates']}/{summary['versioning_trials']}; all selected tests passed: {report['selected_suite_passed']}.", "",
             "| Scenario | Provider | Passed / trials | Extra provider executions | p95 recovery (s) |",
             "|---|---|---:|---:|---:|"]
    for row in report["by_scenario_provider"]:
        total = row["recovery_trials"] + row["negative_trials"] + row["versioning_trials"]
        passed = row["recovery_passed"] + row["correct_rejections"] + row["correct_version_updates"]
        lines.append(f"| {row['scenario']} | {row['provider']} | {passed}/{total} | {row['provider_extra_executions_observed']} | {row['recovery_seconds']['p95']} |")
    lines.extend(["", "## Limits", "", *["- " + item for item in report["limits"]]])
    path.with_suffix(".md").write_text("\n".join(lines) + "\n")
