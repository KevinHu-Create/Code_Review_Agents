#!/usr/bin/env python3
"""Frozen-window production review, independent adjudication, and scoring.

Current chunking supports no-tools and DeepSeek source-tools development arms.
The contestant never receives golden labels or the adjudication packet.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time

PROJECT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(PROJECT), str(PROJECT / "src")]

from evals.business import windowset as ws
from github_ai_review.config import parse_args as review_args
from github_ai_review.chunking import CHUNKING_CONTRACT
from github_ai_review.nodes import REVIEW_INPUT_CONTRACT
from github_ai_review.openai_client import OpenAIReviewClient
from github_ai_review.persistence import CheckpointRun, CheckpointStore, SideEffectStore
from github_ai_review.tracing import ReviewRunTrace
from github_ai_review.tool_review import TOOL_POLICY
from openai import OpenAIError
from github_ai_review.admission import check_cancelled
from github_ai_review.provider_transport import shared_gate

GOLD = PROJECT / "evals/business/golden.findings.development.json"
RUN_CONTRACT = "repository-window-current-findings-v7"


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def safe_output(value):
    output = Path(value).resolve()
    for protected in (PROJECT / "evals", PROJECT / "reports/recovery", PROJECT / ".git"):
        if output.is_relative_to(protected) or protected.is_relative_to(output):
            raise ValueError("Output overlaps protected inputs, repository metadata or recovery reports")
    return output


def implementation_hashes():
    paths = list((PROJECT / "src/github_ai_review").rglob("*.py"))
    paths += list((PROJECT / "src/github_ai_review/prompts").glob("*.md"))
    paths += [Path(__file__), *(PROJECT / "evals/business" / name for name in (
        "execute.py", "inputs.py", "scoring.py", "coverage.py", "references.py", "windowset.py"))]
    return {str(path.relative_to(PROJECT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(set(paths))}


def selected_windows(names):
    config = ws.validate_config(ws.read_json(ws.ROOT / "windows.json"))
    development = [w["id"] for w in config["windows"] if w["split"] == "development"]
    chosen = development if names == ["development"] else names or ["dev-mar"]
    if len(set(chosen)) != len(chosen) or any(w not in development for w in chosen):
        raise ValueError("Select unique development windows only; holdout is not enabled")
    return chosen


def validate_reference(path=None):
    from evals.business.references import validate_reference as validate
    path = Path(path) if path is not None else GOLD
    if not path.is_file():
        raise ValueError("No finding reference is published. Annotate and freeze a new reference before scoring or model runs.")
    gold = validate(ws.read_json(path))
    corpus = ws.read_json(ws.ROOT / "corpus.json")
    if gold["corpus_sha256"] != corpus["corpus_sha256"] or gold["dataset_id"] != corpus["dataset_id"]:
        raise ValueError("Finding reference belongs to another corpus")
    expected = {w["id"]: (w["start"], w["end"]) for w in ws.read_json(ws.ROOT / "windows.json")["windows"]
                if w["split"] == "development"}
    actual = {w["window_id"]: (w["start"], w["end"]) for w in gold["windows"]}
    if gold["split"] != "development" or actual != expected:
        raise ValueError("Finding reference must cover the exact development windows")
    return gold


def selected_reference(cli):
    path = getattr(cli, "reference", None)
    return validate_reference(path) if path else validate_reference()


def model_configuration(args):
    return {
        "provider": args.llm_provider, "model": args.review_model,
        "base_url": args.llm_base_url, "reasoning_effort": args.llm_reasoning_effort,
        "max_output_tokens": args.llm_max_output_tokens,
        "timeout_seconds": args.llm_timeout_seconds,
        "admission": {"max_concurrency": args.llm_max_concurrency,
                      "requests_per_minute": args.llm_requests_per_minute,
                      "backoff_base_seconds": args.llm_backoff_base_seconds,
                      "backoff_max_seconds": args.llm_backoff_max_seconds},
        "pr_workers": getattr(args, "pr_review_workers", 0),
        "chunk_workers": args.chunk_review_workers, "max_review_retries": args.max_review_retries,
        "max_failed_review_tasks": args.max_failed_review_tasks,
        "retry_base_seconds": args.review_retry_base_seconds,
        "attempt_timeout_seconds": args.review_attempt_timeout_seconds,
        "max_chunk_chars": args.max_chunk_chars,
        "chunking_contract": CHUNKING_CONTRACT,
        "review_input_contract": REVIEW_INPUT_CONTRACT,
        **({"source_tool_policy": TOOL_POLICY}
           if getattr(args, "review_source_tools", False) else {}),
        "input_cost_per_1m": args.openai_input_cost_per_1m,
        "output_cost_per_1m": args.openai_output_cost_per_1m,
    }


class AttemptCounter:
    """Persist logical invocation counts for diagnostics, never limit execution."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.count = ws.read_json(path)["attempts"] if self.path.exists() else 0

    def record(self):
        with self.lock:
            count = self.count + 1
            atomic_json(self.path, {"attempts": count,
                                   "includes_local_replay_checks": True})
            self.count = count


class EvaluationClient:
    """Count invocations and sanitize errors; delegate HTTP admission unchanged."""

    def __init__(self, client, counter):
        self.delegate, self.counter = client, counter

    def __getattr__(self, name):
        return getattr(self.delegate, name)

    def complete_json(self, **request):
        check_cancelled()
        self.counter.record()
        try:
            return self.delegate.complete_json(**request)
        except OpenAIError as exc:
            # Some providers echo an invalid credential in their error body.
            # Keep HTTP/retry semantics, not the raw body, in controller logs.
            status = getattr(exc, "status_code", None)
            name = type(exc).__name__
            if status is None and "timeout" in name.lower():
                status = 408
            elif status is None and "connection" in name.lower():
                status = 503
            raise ProviderCallError(name, status, getattr(exc, "provider_diagnostics", None)) from None

    def clone_with_trace(self, trace):
        return EvaluationClient(self.delegate.clone_with_trace(trace), self.counter)

    def with_source_tools(self, registry, versions):
        from github_ai_review.tool_review import ToolReviewClient
        return EvaluationClient(ToolReviewClient(self.delegate, registry, versions), self.counter)


class ProviderCallError(RuntimeError):
    def __init__(self, original_type, status_code, provider_diagnostics=None):
        self.status_code = status_code
        self.provider_diagnostics = provider_diagnostics
        super().__init__(f"Provider call failed: {original_type}, HTTP status {status_code}")


def redact(value, secrets):
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: redact(item, secrets) for key, item in value.items()}
    return value


def save_trace(path, trace, settings, status):
    payload = trace.to_dict() if status == "running" else trace.finish(status=status)
    if status == "running":
        payload.update(status="running", ended_at=None)
    known_prices = bool(settings.openai_input_cost_per_1m or settings.openai_output_cost_per_1m)
    payload["metadata"]["price_assumptions_configured"] = known_prices
    payload["metadata"]["cost_is_measured_billing"] = False
    if not known_prices:
        for key in payload.get("aggregate", {}):
            if "cost" in key:
                payload["aggregate"][key] = None
    atomic_json(path, redact(payload, [settings.llm_api_key, settings.checkpoint_database_url]))


class PersistentEvalTrace(ReviewRunTrace):
    """Persist each completed/error call, without confusing a resume with a fresh run."""

    def __init__(self, *, path, settings, **kwargs):
        super().__init__(**kwargs)
        self.path, self.settings = Path(path), settings
        self._persist_lock = threading.Lock()
        self._prior_latency_ms = 0
        if self.path.exists():
            prior = ws.read_json(self.path)
            if prior["run_id"] != self.run_id:
                raise ValueError("Trace belongs to another evaluation")
            self.events = prior["events"]
            self.started_at = prior["started_at"]
            self._prior_latency_ms = prior["total_latency_ms"]
            self.metadata["resumed"] = True
        self.metadata["wall_time_excludes_between_process_downtime"] = True

    def to_dict(self, **kwargs):
        payload = super().to_dict(**kwargs)
        payload["total_latency_ms"] += self._prior_latency_ms
        return payload

    def record_event(self, **kwargs):
        with self._persist_lock:
            super().record_event(**kwargs)
            save_trace(self.path, self, self.settings, "running")


def _settings(cli):
    flags = ["--env-file", str(cli.env_file), "--review",
             "--pr-review-workers", str(cli.pr_workers),
             "--chunk-review-workers", str(cli.chunk_workers),
             "--max-failed-review-tasks", "1000000"]
    if getattr(cli, "llm_concurrency", None) is not None:
        flags += ["--llm-max-concurrency", str(cli.llm_concurrency)]
    if getattr(cli, "llm_requests_per_minute", None) is not None:
        flags += ["--llm-requests-per-minute", str(cli.llm_requests_per_minute)]
    settings = review_args(flags)
    settings.review_source_tools = bool(getattr(cli, "with_tools", False))
    return settings


def _prepared(path, window_id):
    from evals.business.inputs import load_prepared_window, prepare_window
    if not path.exists():
        prepare_window(window_id, path)
    return load_prepared_window(path)


def run_review(cli):
    output = safe_output(cli.output_dir)
    selected_windows(cli.window)
    if output.exists() and not cli.resume:
        raise ValueError("Output already exists; choose a new directory or explicitly --resume")
    if cli.resume and not (output / "run.json").is_file():
        raise ValueError("Cannot resume without a valid run manifest")
    gold = selected_reference(cli)
    if not cli.resume:
        output.mkdir(parents=True, exist_ok=False)
    with (output / ".run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("This evaluation run is already active") from None
        try:
            return _run_review_locked(cli, gold)
        except Exception as exc:
            progress_path = output / "progress.json"
            progress = ws.read_json(progress_path) if progress_path.exists() else {"windows": []}
            progress.update(status="stopped_on_error", error_type=type(exc).__name__)
            atomic_json(progress_path, progress)
            raise


def _run_review_locked(cli, gold):
    from evals.business.execute import execute_window
    from evals.business.scoring import score_window
    output, windows = safe_output(cli.output_dir), selected_windows(cli.window)
    settings = _settings(cli)
    settings.review_source_tools = bool(getattr(settings, "review_source_tools", False))
    if not settings.llm_api_key:
        raise ValueError("Selected provider key is empty")
    if not settings.checkpoint_database_url:
        raise ValueError("Persistent evaluation requires CHECKPOINT_DATABASE_URL")
    if settings.review_source_tools and settings.llm_provider != "deepseek":
        raise ValueError("The durable source-tool arm currently supports DeepSeek only")
    config = {"contract": RUN_CONTRACT, "arm": "current", "tools": settings.review_source_tools,
              "windows": windows, "model": model_configuration(settings),
              "gold_release_sha256": gold["release_sha256"],
              "implementation_sha256": ws.object_digest(implementation_hashes()),
              "attempt_policy": "no_per_window_total_limit",
              "gate_first_window": bool(getattr(cli, "gate_first_window", False)),
              "max_llm_concurrency": settings.llm_max_concurrency,
              "judgment_mode": "independent_session_not_contestant_self_grading"}
    manifest_path = output / "run.json"
    if cli.resume:
        manifest = ws.read_json(manifest_path)
        if manifest["configuration"] != config:
            raise ValueError("Resume configuration/code/reference changed; use a new run directory")
    else:
        manifest = {"schema_version": "1.0", "run_id": output.name,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "configuration": config, "implementation_files": implementation_hashes()}
        atomic_json(manifest_path, manifest)
    state_path = output / "progress.json"
    progress = {"status": "running", "selected_windows": windows, "windows": []}
    atomic_json(state_path, progress)
    for window_id in windows:
        started = time.perf_counter()
        window_path = output / window_id
        print(json.dumps({"event": "window_start", "window": window_id}), flush=True)
        with _prepared(window_path, window_id) as prepared, ExitStack() as stack:
            input_data = prepared.input_data
            if input_data["window"]["id"] != window_id:
                raise ValueError("Prepared input belongs to a different requested window")
            thread_id = "business:" + ws.object_digest({"run": str(output), "window": window_id,
                                                        "config": config, "input": input_data["input_sha256"]})
            trace = PersistentEvalTrace(path=window_path / "model-trace.json", settings=settings,
                run_id=thread_id, metadata={"window_id": window_id,
                "provider": settings.llm_provider, "model": settings.review_model},
                input_cost_per_1m=settings.openai_input_cost_per_1m,
                output_cost_per_1m=settings.openai_output_cost_per_1m)
            store = stack.enter_context(CheckpointStore(settings.checkpoint_database_url,
                schema="github_ai_review_business_eval", pool_size=settings.checkpoint_pool_size))
            checkpoint = CheckpointRun(store=store, thread_id=thread_id,
                run_id=thread_id + ":" + str(time.time_ns()),
                frozen_request={"config": config, "input_sha256": input_data["input_sha256"]}, resume=True)
            checkpoint.enable_input_versions()
            raw_client = OpenAIReviewClient(settings.llm_api_key, settings.review_model,
                provider=settings.llm_provider, base_url=settings.llm_base_url,
                reasoning_effort=settings.llm_reasoning_effort,
                max_output_tokens=settings.llm_max_output_tokens,
                timeout_seconds=settings.llm_timeout_seconds, trace=trace,
                admission_gate=shared_gate(settings.llm_provider, settings.llm_base_url, settings.llm_api_key,
                    max_concurrency=settings.llm_max_concurrency,
                    requests_per_minute=settings.llm_requests_per_minute,
                    backoff_base_seconds=settings.llm_backoff_base_seconds,
                    backoff_max_seconds=settings.llm_backoff_max_seconds),
                side_effect_store=SideEffectStore(store), thread_id=thread_id,
                run_id=checkpoint.run_id)
            stack.callback(raw_client.client.close)
            counter = AttemptCounter(window_path / "attempt-count.json")
            client = EvaluationClient(raw_client, counter)
            atomic_json(window_path / "input-policy.json", {
                "policy": prepared.input_policy, "warnings": prepared.warnings,
                "oracle_labels_supplied": False, "tool_access": settings.review_source_tools})
            try:
                artifact = execute_window(input_data, prepared.files_by_event,
                    prepared.repo_context, settings, client, window_path,
                    resume=cli.resume, checkpoint_run=checkpoint,
                    **({"source_repository": prepared.repo} if settings.review_source_tools else {}))
                atomic_json(window_path / "result.json", artifact)
                save_trace(window_path / "model-trace.json", trace, settings, artifact["status"])
                # Deterministic metrics remain provisional until independent judgments exist.
                score = score_window(gold, window_id, artifact, trace=artifact.get("trace"))
                atomic_json(window_path / "score.findings.pending.json", score)
                write_judge_packet(window_path, window_id, gold, artifact)
                progress["windows"].append({"window_id": window_id, "status": artifact["status"],
                    "model_attempts": counter.count, "wall_seconds": round(time.perf_counter() - started, 3),
                    "scoring": "awaiting_independent_adjudication"})
            except Exception as exc:
                # Provider exception text can contain request fragments; do not print secrets.
                save_trace(window_path / "model-trace.json", trace, settings, "failed")
                progress["status"] = "stopped_on_error"
                progress["windows"].append({"window_id": window_id, "status": "failed",
                    "error_type": type(exc).__name__, "model_attempts": counter.count})
                atomic_json(state_path, progress)
                raise
        atomic_json(state_path, progress)
        print(json.dumps(progress["windows"][-1]), flush=True)
        if getattr(cli, "gate_first_window", False) and window_id == windows[0]:
            gate = execution_gate(artifact)
            progress["first_window_gate"] = {"window_id": window_id, **gate}
            if not gate["passed"]:
                progress["status"] = "stopped_on_incomplete_gate"
            atomic_json(state_path, progress)
            print(json.dumps({"event": "first_window_gate", **progress["first_window_gate"]}), flush=True)
            if not gate["passed"]:
                return 1
    complete = all(w["status"] in {"completed", "complete", "success"} for w in progress["windows"])
    progress["status"] = ("review_complete_awaiting_adjudication" if complete
                          else "review_incomplete_awaiting_adjudication")
    atomic_json(state_path, progress)
    return 0 if complete else 1


def execution_gate(artifact):
    """Gate continuation on complete execution, never on unjudged quality."""
    coverage = artifact.get("coverage", {})
    measured = artifact.get("evaluation_coverage", {})
    scope, execution = measured.get("scope_coverage", {}), measured.get("execution_coverage", {})
    def full(fraction):
        return (isinstance(fraction.get("denominator"), int)
                and fraction.get("numerator") == fraction["denominator"])
    checks = {
        "complete_artifact": artifact.get("status") == "complete" and artifact.get("execution_completed") is True,
        "window_report_present": artifact.get("report") is not None,
        "all_integrations_complete": (coverage.get("total_integrations") is not None
            and coverage.get("complete_integrations") == coverage["total_integrations"]
            and coverage.get("failed_integrations") == coverage.get("partial_integrations") == 0),
        "source_coverage_complete": coverage.get("source_coverage_complete") is True,
        "all_prs_covered": full(scope.get("pr_coverage", {})),
        "all_files_covered": full(scope.get("file_coverage", {})),
        "all_chunks_complete": full(execution.get("chunk_completion", {})),
        "no_failed_omitted_unfinished_chunks": all(execution.get(key) == 0 for key in (
            "failed_chunk_count", "omitted_chunk_count", "unfinished_chunk_count")),
    }
    return {"passed": all(checks.values()), "checks": checks,
            "meaning": "execution_completeness_only_not_semantic_quality"}


def plan(cli):
    from evals.business.inputs import prepare_window, load_prepared_window
    from github_ai_review.chunking import build_review_chunks
    output = safe_output(cli.output_dir)
    if output.exists() and not cli.resume:
        raise ValueError("Plan directory exists; pass --resume to revalidate its prepared inputs")
    output.mkdir(parents=True, exist_ok=True)
    result = []
    for window_id in selected_windows(cli.window):
        path = output / window_id
        if not path.exists():
            prepare_window(window_id, path)
        with load_prepared_window(path) as prepared:
            if prepared.input_data["window"]["id"] != window_id:
                raise ValueError("Prepared input belongs to a different requested window")
            chunk_count, warnings = 0, []
            for index, event in enumerate(prepared.input_data["events"]):
                chunks, notes = build_review_chunks(prepared.files_by_event[event["id"]],
                    pr_number=event["pr"]["number"] if event.get("pr") else -(index + 1),
                    max_chunk_chars=12000)
                chunk_count += len(chunks)
                warnings.extend(notes)
            result.append({"window_id": window_id, "events": len(prepared.input_data["events"]),
                           "chunks": chunk_count, "minimum_model_calls": chunk_count + len(prepared.input_data["events"]) + 1,
                           "warnings": warnings, "provider_calls": 0})
    atomic_json(output / "plan.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def load_verified_result(path, window_id):
    from evals.business.execute import _read_sealed
    artifact = _read_sealed(path / "result.json")
    if artifact != _read_sealed(path / "execution.json"):
        raise ValueError("Scoring result differs from the sealed execution")
    manifest = _read_sealed(path / "execution-manifest.json")
    if artifact.get("binding_sha256") != manifest.get("binding_sha256"):
        raise ValueError("Scoring result does not match its execution manifest")
    if artifact.get("window_id") != window_id:
        raise ValueError("Review artifact belongs to a different requested window")
    for item in artifact["events"]:
        child_path = (path / item["artifact"]).resolve()
        if child_path.parent != path.resolve():
            raise ValueError("Event artifact must belong to the selected window directory")
        child = _read_sealed(child_path)
        if child["artifact_sha256"] != item["artifact_sha256"]:
            raise ValueError("Scoring event digest does not match the window result")
    return artifact


def write_judge_packet(path, window_id, gold, artifact):
    from evals.business.scoring import (JUDGE_INSTRUCTIONS, JUDGMENT_SCHEMA,
                                       judgment_template, reference_findings, candidates)
    packet = {"purpose": "independent_judgment_only_never_contestant_input",
        "window_id": window_id, "gold_release_sha256": gold["release_sha256"],
        "output_sha256": ws.object_digest(artifact),
        "trace_sha256": ws.object_digest(artifact.get("trace")),
        "instructions": JUDGE_INSTRUCTIONS, "judgment_schema": JUDGMENT_SCHEMA,
        "report": artifact, "report_level": "window", "candidates": candidates(artifact),
        "reference_findings": reference_findings(gold, window_id),
        "judgment_template": judgment_template(gold, window_id, artifact, artifact.get("trace")),
        "source_bundle": str(path / "source.bundle"),
        "source_input": str(path / "input.json"),
        "output_judgments": str(path / "judgments.findings.json")}
    target = path / "judge-packet.findings.json"
    if target.exists():
        if ws.read_json(target) != packet:
            raise ValueError("Existing adjudication packet differs; preserve earlier evidence")
    else:
        atomic_json(target, packet)


def adjudication(cli):
    from evals.business.scoring import score_window
    run_path = safe_output(cli.output_dir)
    gold = selected_reference(cli)
    for window_id in selected_windows(cli.window):
        path = run_path / window_id
        artifact = load_verified_result(path, window_id)
        if cli.action == "judge-packet":
            write_judge_packet(path, window_id, gold, artifact)
        else:
            judgments = ws.read_json(path / "judgments.findings.json")
            score = score_window(gold, window_id, artifact, judgments, artifact.get("trace"))
            target = path / "score.findings.json"
            if target.exists() and ws.read_json(target) != score:
                raise ValueError("Existing final score differs; write a separately versioned adjudication")
            atomic_json(target, score)
            print(json.dumps(score, ensure_ascii=False, indent=2))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "run", "judge-packet", "score", "status"))
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--window", action="append", help="Development window ID; repeat, or use development for all seven")
    parser.add_argument("--env-file", type=Path, default=PROJECT / ".env.deepseek")
    parser.add_argument("--reference", type=Path, help="New frozen finding reference; no legacy-label fallback")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--with-tools", action="store_true", help="Enable durable, pinned source tools for chunk and PR review (DeepSeek only)")
    parser.add_argument("--gate-first-window", action="store_true",
                        help="Run the first window alone; continue remaining windows only after full deterministic execution coverage.")
    parser.add_argument("--pr-workers", type=int, default=0, help="Optional PR cap; 0 admits all ready tasks")
    parser.add_argument("--chunk-workers", type=int, default=0, help="Optional chunk cap; 0 admits all ready tasks")
    parser.add_argument("--llm-concurrency", type=int, default=None,
                        help="Override shared HTTP concurrency; 0 adds no cap (default: environment or 0)")
    parser.add_argument("--llm-requests-per-minute", type=float, default=None,
                        help="Actual account request quota; defaults to environment or 0 (unset)")
    cli = parser.parse_args(argv)
    if min(cli.pr_workers, cli.chunk_workers, cli.llm_concurrency or 0) < 0:
        parser.error("Worker and concurrency limits must be nonnegative; 0 adds no cap")
    try:
        if cli.action == "run":
            return run_review(cli)
        if cli.action == "plan":
            return plan(cli)
        if cli.action == "status":
            print(json.dumps(ws.read_json(safe_output(cli.output_dir) / "progress.json"), indent=2))
            return 0
        return adjudication(cli)
    except Exception as exc:
        print(f"End-to-end evaluation stopped ({type(exc).__name__}); inspect saved artifacts and configuration.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
