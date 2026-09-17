"""Fresh application process: real graph, saver, executor and retry controller.

Only external services are replaced. Wrappers expose synchronous barriers at
existing boundaries; no recovery algorithm or business result is mocked.
"""
from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from github_ai_review import thread_pool
from github_ai_review.nodes import UserLLMReviewNode
from github_ai_review.persistence import CheckpointRun, CheckpointStore, SideEffectStore, canonical_json, request_digest
from github_ai_review.side_effects import ProviderCapabilities, ProviderOutcome, SideEffectExecutor
from github_ai_review.task_versions import CURRENT_INVOCATION
from tests.support.recovery.protocol import post
from tests.support.recovery.workload import Workload, business_projection
from tests.support.review_fakes import args_for

TX = ContextVar("test_transaction_boundary", default=None)
WORKER_SCOPE = {}


class HTTPAdapter:
    def __init__(self, endpoint, mode):
        self.endpoint = endpoint
        self.capabilities = ProviderCapabilities(
            idempotency_replay=mode != "status_only", reference_lookup=mode != "idempotency",
            business_lookup=mode == "business")

    def query(self, method, request):
        body = {name: getattr(request, name) for name in (
            "idempotency_key", "reference_key", "business_fields", "frozen_request", "request_digest")}
        # Local identity is not the request digest or a provider recovery key.
        body.update(operation_key=request.business_fields["invocation"], task_id=request.business_fields["task_id"], phase=os.environ["EVAL_PHASE"])
        return ProviderOutcome(**post(self.endpoint + "/" + method, body))

    def execute(self, request, diagnostic_id, accepted):
        return self.query("execute", request)
    def replay_idempotency(self, request, diagnostic_id, accepted):
        return self.query("idempotency", request)
    def lookup_reference(self, request):
        return self.query("reference", request)
    def lookup_business(self, request):
        return self.query("business", request)
    def retrieve(self, request):
        raise AssertionError("This provider exposes no resource retrieval API")


class DurableLLM:
    model = "deterministic-eval-model"

    def __init__(self, provider, mode):
        self.adapter = HTTPAdapter(provider, mode)
        self.trace = None

    def set_trace(self, trace):
        self.trace = trace

    def configure_persistence(self, side_effect_store, *, thread_id, run_id):
        self.store, self.thread_id, self.run_id = side_effect_store, thread_id, run_id
        with self.store.checkpoint_store._connect() as connection:
            row = connection.execute("SELECT generation, request_digest FROM review_workflows WHERE thread_id=%s", (thread_id,)).fetchone()
        WORKER_SCOPE.update(thread_id=thread_id, workflow_digest=row["request_digest"], input_version=row["generation"])

    def complete_json(self, **body):
        identity = CURRENT_INVOCATION.get()
        assert identity, "Graph provider call has no persisted controller identity"
        key = identity.operation_key(body["name"])
        fields = {"invocation": key, "task_id": identity.task_id, "input_revision": identity.revision}
        request = self.store.reserve(provider="evaluation", operation="review", operation_key=key,
            idempotency_key="eval-" + uuid.uuid4().hex, reference_key="ref-" + request_digest(key),
            business_key=canonical_json(fields), business_fields=fields, frozen_request=body,
            request_digest_value=request_digest(body), thread_id=self.thread_id, run_id=self.run_id, task_id=identity.task_id)
        result = SideEffectExecutor(self.store).run(self.adapter, request, run_id=self.run_id, task_id=identity.task_id)
        if self.trace:
            self.trace.record_event(category="llm", name=body["name"], status="success", latency_ms=0, metadata=result.metadata)
        return result.value


def instrument(control: str, phase: str):
    def event(point: str, **data):
        return post(control + "/event", {"point": point, "phase": phase, **data})

    connect = CheckpointStore._connect
    @contextmanager
    def observed_connect(self):
        label = TX.get()
        with connect(self) as connection:
            yield connection
            if label:
                event(label["kind"] + ".sql", **label, backend_pid=connection.info.backend_pid)
        if label:
            event(label["kind"] + ".committed", **label)
    CheckpointStore._connect = observed_connect

    put = CheckpointStore.put_write
    def put_write(self, **kwargs):
        token = TX.set({"kind": "write", "task_id": kwargs["task_id"], "channel": kwargs["channel"],
                        "checkpoint_id": kwargs["checkpoint_id"], "status": kwargs["value"]["status"], **WORKER_SCOPE})
        try:
            return put(self, **kwargs)
        finally:
            TX.reset(token)
    CheckpointStore.put_write = put_write

    complete = CheckpointStore.complete_checkpoint
    def complete_checkpoint(self, **kwargs):
        with connect(self) as connection:
            row = connection.execute("SELECT metadata FROM checkpoints WHERE checkpoint_id = %s", (kwargs["checkpoint_id"],)).fetchone()
        token = TX.set({"kind": "checkpoint", "checkpoint_id": kwargs["checkpoint_id"], "step_key": row["metadata"]["step_key"]})
        try:
            return complete(self, **kwargs)
        finally:
            TX.reset(token)
    CheckpointStore.complete_checkpoint = complete_checkpoint

    succeeded = SideEffectStore.mark_succeeded
    def mark_succeeded(self, effect_id, *args, **kwargs):
        result = succeeded(self, effect_id, *args, **kwargs)
        request = self.load(effect_id)
        event("ledger.committed", effect_id=effect_id, task_id=request.business_fields["task_id"])
        return result
    SideEffectStore.mark_succeeded = mark_succeeded

    attempt = thread_pool._run_one_attempt
    def run_attempt(**kwargs):
        task, group = kwargs["task"], kwargs["task_group"]
        event("worker.ready", task_id=task.task_id, channel=group, **WORKER_SCOPE, attempt=kwargs["attempt"])
        event("worker.enter", task_id=task.task_id, channel=group, **WORKER_SCOPE, attempt=kwargs["attempt"])
        result = attempt(**kwargs)
        if result["status"] == "success":
            event("worker.produced", task_id=task.task_id, channel=group, **WORKER_SCOPE)
        return result
    thread_pool._run_one_attempt = run_attempt
    return event


def main():
    parser = argparse.ArgumentParser()
    for option in ("control", "provider", "mode", "schema", "output", "phase", "thread"):
        parser.add_argument("--" + option, required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--probe", choices=["drift", "version"])
    args = parser.parse_args()
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    event = instrument(args.control, args.phase)
    config = args_for(output, argparse.Namespace(schema=args.schema), os.environ["EVAL_DATABASE_URL"])
    config.thread_id = args.thread
    config.pr_review_workers = 3
    config.chunk_review_workers = 2 + args.seed % 3
    config.max_review_retries = 3
    config.max_failed_review_tasks = 0
    config.review_model = DurableLLM.model
    config.review_retry_base_seconds = 0.01
    config.review_attempt_timeout_seconds = None  # Driver owns a hard process deadline.
    started = time.monotonic()
    try:
        if args.probe:
            payload = invocation_probe(args)
        else:
            result = UserLLMReviewNode(Workload(args.seed), config, DurableLLM(args.provider, args.mode)).run()
            payload = {"status": "completed", "business": business_projection(result), "elapsed_seconds": time.monotonic()-started}
    except Exception as exc:
        payload = {"status": "error", "error_type": type(exc).__name__, "error": str(exc)}
        (output / "result.json").write_text(json.dumps(payload, indent=2))
        raise
    (output / "result.json").write_text(json.dumps(payload, indent=2, sort_keys=True))
    event("application.completed")


def invocation_probe(args):
    """Negative/versioning contract probe; not counted as a crash recovery trial."""
    with CheckpointStore(os.environ["EVAL_DATABASE_URL"], schema=args.schema) as store:
        run = CheckpointRun(store, "probe", "probe-attempt", {"probe": "invocation"})
        run.enable_input_versions()
        client = DurableLLM(args.provider, args.mode)
        client.configure_persistence(SideEffectStore(store), thread_id=run.thread_id, run_id=run.run_id)
        request = {"name": "chunk_review", "schema": {"type": "object"}, "instructions": "fixed probe",
                   "payload": {"chunk": {"chunk_id": "probe-chunk", "patch": "+original"}}, "max_output_tokens": 100}
        run.versions.call("probe-chunk", request, {}, {"upstream_version": 1}, lambda frozen: client.complete_json(**frozen))
        request["payload"]["chunk"]["patch"] = "+changed"
        result = run.versions.call("probe-chunk", request, {}, {"upstream_version": 2 if args.probe == "version" else 1},
                                   lambda frozen: client.complete_json(**frozen))
        return {"status": "completed", "result": result}


if __name__ == "__main__":
    main()
