"""Development-only targeted replay; never a complete-window quality score.

Replay exact recorded chunk payloads with current prompts and pinned tools.
Optional PR diagnostics replace only selected chunk outputs in the old complete
PR input. They explicitly mix old and new chunk reviews, never window results.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import time

from evals.business import end_to_end as runner
from evals.business import windowset as ws
from evals.business.execute import _read_sealed, _RecordingClient, _seal
from evals.business.inputs import load_prepared_window
from github_ai_review.persistence import CheckpointRun, CheckpointStore, SideEffectStore, request_digest
from github_ai_review.prompts import CHUNK_REVIEW_INSTRUCTIONS, PR_AGGREGATE_INSTRUCTIONS
from github_ai_review.review_schemas import CHUNK_REVIEW_SCHEMA, PR_REVIEW_SCHEMA
from github_ai_review.source_tools import SnapshotRepository
from github_ai_review.thread_pool import ThreadPoolTask, run_thread_pool_tasks
from github_ai_review.tool_review import BoundedSourceRegistry


CONTRACT = "targeted-development-replay-v1"


def select_requests(events, chunk_ids):
    if not chunk_ids or len(chunk_ids) != len(set(chunk_ids)):
        raise ValueError("Select nonempty unique chunk IDs")
    selected, parents = {}, {}
    for artifact, event in events:
        for index, call in enumerate(event["calls"]):
            request = call["request"]
            if request["name"] != "chunk_review":
                continue
            payload = request["payload"]
            chunk_id = payload["chunk"]["chunk_id"]
            if chunk_id not in chunk_ids:
                continue
            if set(payload) != {"pull_request", "repository_context", "file_summary", "chunk"}:
                raise ValueError("Unexpected fields in recorded chunk payload")
            item = {"task_id": chunk_id, "event": event["event"],
                    "baseline_artifact": artifact, "baseline_call_index": index,
                    "request": deepcopy(request)}
            if chunk_id in selected:
                prior = selected[chunk_id]
                if (prior["event"]["id"] != item["event"]["id"] or
                        prior["request"] != item["request"]):
                    raise ValueError("Conflicting recorded chunk requests")
                continue  # Retries of the same frozen request are not extra cases.
            selected[chunk_id] = item
            parents[event["event"]["id"]] = (artifact, event)
    if set(selected) != set(chunk_ids):
        raise ValueError("Some selected chunks were not found in the baseline")
    return [selected[key] for key in chunk_ids], parents


def current_request(request):
    result = deepcopy(request)
    name = result["name"]
    if name == "chunk_review":
        result.update(instructions=CHUNK_REVIEW_INSTRUCTIONS, schema=deepcopy(CHUNK_REVIEW_SCHEMA))
    elif name == "pr_review_report":
        result.update(instructions=PR_AGGREGATE_INSTRUCTIONS, schema=deepcopy(PR_REVIEW_SCHEMA))
    else:
        raise ValueError("Targeted replay never runs a window aggregation")
    return result


def replace_chunk_reviews(request, replacements):
    result = current_request(request)
    reviews = result["payload"]["chunk_reviews"]
    ids = [r["chunk_id"] for r in reviews]
    if len(ids) != len(set(ids)) or not set(replacements).issubset(ids):
        raise ValueError("PR chunk replacement identities do not match")
    for chunk_id, review in replacements.items():
        if review["chunk_id"] != chunk_id:
            raise ValueError("Replacement returned another chunk ID")
    result["payload"]["chunk_reviews"] = [deepcopy(replacements.get(r["chunk_id"], r)) for r in reviews]
    return result


def _phase(items, client, checkpoint, repo, repository, settings, output, phase, resume):
    tasks, recorders, files = [], {}, {}
    for index, item in enumerate(items, 1):
        event, task_id = item["event"], item["task_id"]
        registry = BoundedSourceRegistry(SnapshotRepository(repo, repo_id=repository,
            head_sha=event["commit"], base_sha=event["parent"]))
        destination = output / f"{phase}-{index:04d}.json"
        existing = _read_sealed(destination) if resume and destination.exists() else None
        request = item["request"]
        if existing and existing["request_sha256"] != request_digest(request):
            raise ValueError("Targeted request changed on resume")

        def save_calls(calls, item=item, destination=destination):
            runner.atomic_json(destination, _seal({**item, "status": "running",
                "request_sha256": request_digest(item["request"]), "calls": calls}, settings.llm_api_key))

        recording = _RecordingClient(client.with_source_tools(registry, checkpoint.versions),
            initial_calls=existing.get("calls", []) if existing else None, on_change=save_calls)
        recorders[task_id], files[task_id] = recording, (destination, item)

        def invoke(item=item, recording=recording):
            request = item["request"]
            value = checkpoint.versions.call(item["task_id"],
                {"request": request, "model": client.identity_config}, {}, None,
                lambda frozen: recording.complete_json(**frozen["request"]))
            if request["name"] == "chunk_review" and value["chunk_id"] != item["task_id"]:
                raise ValueError("Provider returned another chunk ID")
            return value

        tasks.append(ThreadPoolTask(task_id=task_id, fn=invoke))

    def accept(envelope):
        task_id = envelope["task_id"]
        destination, item = files[task_id]
        runner.atomic_json(destination, _seal({**item, "status": envelope["status"],
            "request_sha256": request_digest(item["request"]),
            "calls": recorders[task_id].finish(), "envelope": envelope}, settings.llm_api_key))
        print(json.dumps({"phase": phase, "task_id": task_id, "status": envelope["status"]}), flush=True)

    return run_thread_pool_tasks(tasks=tasks, task_group=f"targeted_{phase}", max_workers=0,
        max_retries=settings.max_review_retries, max_failed_tasks=len(tasks),
        retry_base_seconds=settings.review_retry_base_seconds,
        attempt_timeout_seconds=settings.review_attempt_timeout_seconds, envelope_sink=accept)


def run(cli):
    source, output = cli.source.resolve(), runner.safe_output(cli.output_dir)
    if source.is_relative_to(output) or output.is_relative_to(source):
        raise ValueError("Diagnostic output must be separate from the source run")
    input_data = ws.read_json(source / "input.json")
    window_id = input_data["window"]["id"]
    runner.selected_windows([window_id])  # Holdout is never a tuning input.
    baseline = runner.load_verified_result(source, window_id)
    if not runner.execution_gate(baseline)["passed"]:
        raise ValueError("Use a complete baseline for targeted comparisons")
    events = [(ref["artifact"], _read_sealed(source / ref["artifact"])) for ref in baseline["events"]]
    selected, parents = select_requests(events, cli.chunk_id)
    settings = runner._settings(argparse.Namespace(env_file=cli.env_file, pr_workers=0,
        chunk_workers=0, with_tools=True, llm_concurrency=cli.llm_concurrency,
        llm_requests_per_minute=None))
    if settings.llm_provider != "deepseek" or not settings.llm_api_key or not settings.checkpoint_database_url:
        raise ValueError("Targeted tools require configured DeepSeek and PostgreSQL")
    hashes = runner.implementation_hashes()
    hashes["evals/business/targeted.py"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    config = {"contract": CONTRACT, "source": str(source), "baseline_artifact_sha256": baseline["artifact_sha256"],
        "input_sha256": input_data["input_sha256"], "chunk_ids": cli.chunk_id,
        "aggregate_affected_prs": cli.aggregate, "model": runner.model_configuration(settings),
        "implementation_files": hashes, "scope": "selected development chunks; not a full-window eval",
        "pr_input_policy": "new selected chunk outputs plus unchanged baseline sibling outputs",
        "golden_or_baseline_answers_in_chunk_input": False, "window_aggregation": False}
    if cli.resume:
        if ws.read_json(output / "run.json")["configuration"] != config:
            raise ValueError("Resume inputs/configuration changed; start a fresh diagnostic")
    else:
        output.mkdir(parents=True, exist_ok=False)
        runner.atomic_json(output / "run.json", {"configuration": config,
            "created_at": datetime.now(timezone.utc).isoformat()})
    with (output / ".run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _execute(cli, source, output, selected, parents, settings, config)


def _execute(cli, source, output, selected, parents, settings, config):
    started = time.perf_counter()
    with load_prepared_window(source) as prepared, ExitStack() as stack:
        if prepared.input_data["input_sha256"] != config["input_sha256"]:
            raise ValueError("Prepared source changed")
        thread_id = "business-targeted:" + request_digest({"output": str(output), "config": config})
        trace = runner.PersistentEvalTrace(path=output / "model-trace.json", settings=settings,
            run_id=thread_id, metadata={"purpose": CONTRACT, "full_window_score": False})
        store = stack.enter_context(CheckpointStore(settings.checkpoint_database_url,
            schema="github_ai_review_business_eval", pool_size=settings.checkpoint_pool_size))
        checkpoint = CheckpointRun(store, thread_id, thread_id + ":" + str(time.time_ns()), config, resume=True)
        checkpoint.enable_input_versions()
        raw = runner.OpenAIReviewClient(settings.llm_api_key, settings.review_model,
            provider=settings.llm_provider, base_url=settings.llm_base_url,
            reasoning_effort=settings.llm_reasoning_effort, max_output_tokens=settings.llm_max_output_tokens,
            timeout_seconds=settings.llm_timeout_seconds, trace=trace,
            admission_gate=runner.shared_gate(settings.llm_provider, settings.llm_base_url, settings.llm_api_key,
                max_concurrency=settings.llm_max_concurrency, requests_per_minute=settings.llm_requests_per_minute,
                backoff_base_seconds=settings.llm_backoff_base_seconds, backoff_max_seconds=settings.llm_backoff_max_seconds),
            side_effect_store=SideEffectStore(store), thread_id=thread_id, run_id=checkpoint.run_id)
        stack.callback(raw.client.close)
        client = runner.EvaluationClient(raw, runner.AttemptCounter(output / "attempt-count.json"))
        try:
            items = [{**item, "request": current_request(item["request"])} for item in selected]
            chunks = _phase(items, client, checkpoint, prepared.repo, prepared.input_data["repository"],
                            settings, output, "chunk", cli.resume)
            replacements = {e["task_id"]: e["result"] for e in chunks["successes"]}
            pr_items, skipped = [], []
            if cli.aggregate:
                for event_id, (artifact, event) in parents.items():
                    ids = [s["task_id"] for s in selected if s["event"]["id"] == event_id]
                    if not set(ids).issubset(replacements):
                        skipped.append(event_id)  # Never substitute an old selected result for a failure.
                        continue
                    calls = [(i, c) for i, c in enumerate(event["calls"])
                             if c["request"]["name"] == "pr_review_report" and c["status"] == "success"]
                    i, call = calls[-1]
                    pr_items.append({"task_id": f"pr-{event['execution_pr_number']}:aggregate",
                        "event": event["event"], "baseline_artifact": artifact, "baseline_call_index": i,
                        "new_chunk_ids": ids, "diagnostic_mixed_prompt_versions": True,
                        "request": replace_chunk_reviews(call["request"], {k: replacements[k] for k in ids})})
            prs = _phase(pr_items, client, checkpoint, prepared.repo, prepared.input_data["repository"],
                         settings, output, "pr", cli.resume)
            complete = (len(replacements) == len(selected) and not skipped and
                        prs["success_count"] == len(pr_items))
            result = {"schema_version": CONTRACT, "status": "complete" if complete else "partial",
                "full_window_score": False, "window_aggregation": False,
                "wall_seconds_this_invocation": round(time.perf_counter() - started, 3),
                "selected_chunks": len(selected), "completed_chunks": len(replacements),
                "pr_diagnostics": len(pr_items), "completed_prs": prs["success_count"],
                "skipped_pr_events_due_to_chunk_failure": skipped,
                "chunk_controller": chunks, "pr_controller": prs,
                "semantic_score_status": "not_adjudicated", "configuration_sha256": request_digest(config)}
            runner.save_trace(output / "model-trace.json", trace, settings, result["status"])
            runner.atomic_json(output / "result.json", _seal(result, settings.llm_api_key))
            print(json.dumps({k: v for k, v in result.items() if not k.endswith("controller")}), flush=True)
            return 0 if complete else 1
        except Exception:
            runner.save_trace(output / "model-trace.json", trace, settings, "failed")
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="Complete baseline's dev-window directory")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--chunk-id", action="append", required=True)
    parser.add_argument("--aggregate", action="store_true", help="Re-aggregate affected PRs with mixed old/new chunks")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--env-file", type=Path, default=runner.PROJECT / ".env.deepseek")
    parser.add_argument("--llm-concurrency", type=int, default=10)
    cli = parser.parse_args(argv)
    if cli.llm_concurrency < 0:
        parser.error("Concurrency must be nonnegative")
    try:
        return run(cli)
    except Exception as exc:
        print(f"Targeted diagnostic stopped ({type(exc).__name__}); inspect saved artifacts.", flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
