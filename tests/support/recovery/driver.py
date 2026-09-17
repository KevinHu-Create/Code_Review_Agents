"""Supervise real process deaths, retain independent evidence, assert contracts."""
from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import time
import uuid
from collections import Counter
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from github_ai_review.persistence import CheckpointStore
from tests.support.recovery.control import Control
from tests.support.recovery.protocol import read_events
from tests.support.recovery.proxy import CommitProxy
from tests.support.recovery.workload import Workload


class Trial:
    def __init__(self, database, directory: Path, scenario, seed: int):
        self.database, self.directory, self.scenario, self.seed = database, directory, scenario, seed
        directory.mkdir(parents=True, exist_ok=False)
        self.control = Control(directory / "events.jsonl")
        self.children, self.handles, self.schemas = [], [], []
        self.provider = None
        self.proxy = None
        self.committed_snapshots = []
        self.faults = []
        self.chunk_ids = Workload(seed).chunk_ids()
        assert len(set(self.chunk_ids)) == 12
        self.current_phase = "baseline"
        self.record = {"scenario": scenario.name, "provider": scenario.provider, "seed": seed,
                       "category": scenario.category, "status": "failed",
                       "workload": {"prs": 3, "chunks_per_pr": 4}, "artifact_dir": str(directory),
                       "crashes_requested": scenario.crashes, "faults": self.faults}

    def initialize(self, suffix):
        schema = "test_recovery_" + uuid.uuid4().hex
        self.schemas.append(schema)
        with CheckpointStore(self.database.url, schema=schema):
            pass
        return schema

    def start_provider(self):
        log = (self.directory / "provider.stderr").open("w")
        self.handles.append(log)
        self.provider = subprocess.Popen([sys.executable, "-m", "tests.support.recovery.provider",
            "--ledger", str(self.directory / "provider.jsonl"), "--mode", self.scenario.provider,
            "--control", self.control.url], stdout=subprocess.PIPE, stderr=log, text=True, env=self.environment())
        self.children.append(self.provider)
        with selectors.DefaultSelector() as selector:
            selector.register(self.provider.stdout, selectors.EVENT_READ)
            if not selector.select(10):
                raise TimeoutError("Independent provider failed to start")
            port = json.loads(self.provider.stdout.readline())["port"]
        return f"http://127.0.0.1:{port}"

    def environment(self):
        return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": os.pathsep.join([str(Path.cwd()), str(Path.cwd()/"src")]),
                "EVAL_DATABASE_URL": self.proxy.url if self.proxy else self.database.url}

    def start_app(self, schema, phase, thread, probe=None):
        self.current_phase = phase
        output = self.directory / phase
        log = (self.directory / (phase + ".stderr")).open("w")
        self.handles.append(log)
        process = subprocess.Popen([sys.executable, "-m", "tests.support.recovery.actor", "--schema", schema,
            "--provider", self.provider_url, "--mode", self.scenario.provider, "--control", self.control.url,
            "--output", str(output), "--phase", phase, "--seed", str(self.seed), "--thread", thread,
            *(["--probe", probe] if probe else [])],
            stdout=log, stderr=log, env={**self.environment(), "EVAL_PHASE": phase})
        self.children.append(process)
        return process, output

    def finish_app(self, process, output, *, error=False):
        try:
            code = process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
            raise TimeoutError("Recovery deadline exceeded")
        result_path = output / "result.json"
        assert result_path.exists(), f"Application produced no result ({code}); see {output.name}.stderr"
        result = json.loads(result_path.read_text())
        assert (code != 0) == error, f"Unexpected application exit {code}: {result.get('error')}"
        return result

    def connect(self, schema):
        return psycopg.connect(self.database.url, row_factory=dict_row, options=f"-csearch_path={schema},pg_catalog")

    def snapshot(self, schema):
        with self.connect(schema) as connection:
            writes = connection.execute("SELECT channel, task_id, blob_digest, blob FROM checkpoint_writes WHERE status='success'").fetchall()
            generation = connection.execute("SELECT generation FROM review_workflows").fetchone()["generation"]
        # Aggregate repeated checkpoint copies by logical worker + input version,
        # never by digest. Digest only checks that its committed value survives.
        return {f"{row['channel']}|{row['task_id']}|{generation}":
                {"digest": row["blob_digest"], "result": json.loads(bytes(row["blob"]))["result"]} for row in writes}

    def kill(self, process):
        os.kill(process.pid, signal.SIGKILL)
        assert process.wait(timeout=5) == -signal.SIGKILL

    def gate_for(self, phase, *, allowed=5):
        scenario = self.scenario
        # Keep seven chunks from sending any provider request at the partial-5 barrier.
        allow = set(self.chunk_ids[:allowed])
        target = self.chunk_ids[0]
        def gate(event):
            if event.get("phase", phase) != phase:
                return False
            if event["point"] == "worker.ready":
                if scenario.name == "pr_partial":
                    return event.get("channel") == "pr_review" and event["task_id"] != target.split(":")[0] + ":review"
                if not scenario.name.startswith("checkpoint_"):
                    permitted = allow if scenario.name in {"chunk_partial", "recovery_crashes_again", "database_crash_restart"} else {target}
                    if event.get("channel") == "chunk_review" and event["task_id"] not in permitted:
                        return True
            if event["point"] != scenario.point:
                return False
            if scenario.name.startswith("checkpoint_"):
                return event.get("step_key") == "pr_review"
            if scenario.name == "pr_partial":
                return event.get("channel") == "pr_review"
            if scenario.name in {"chunk_partial", "recovery_crashes_again", "database_crash_restart"}:
                hits = sum(item["point"] == scenario.point and item.get("phase") == phase
                           and item.get("channel") == "chunk_review" for item in self.control.events)
                return event.get("channel") == "chunk_review" and hits >= (5 if allowed == 5 else 3)
            return event.get("task_id") == target and event.get("channel", "chunk_review") == "chunk_review"
        self.control.gate(gate)

    def barrier(self, process, phase, count=1):
        scenario = self.scenario
        def matches(events):
            hits = [item for item in events if item["point"] == scenario.point and item.get("phase", phase) == phase]
            if scenario.name.startswith("checkpoint_"):
                hits = [item for item in hits if item.get("step_key") == "pr_review"]
            elif scenario.name == "pr_partial":
                hits = [item for item in hits if item.get("channel") == "pr_review"]
            elif scenario.name in {"chunk_partial", "recovery_crashes_again", "database_crash_restart"}:
                hits = [item for item in hits if item.get("channel") == "chunk_review"]
            else:
                hits = [item for item in hits if item.get("task_id") == self.chunk_ids[0]]
            return hits[-1] if len(hits) >= count else None
        return self.control.wait(matches, process)

    def inject(self, process, schema, phase, count):
        event = self.barrier(process, phase, count)
        witness = {"barrier": event, "phase": phase}
        name = self.scenario.name
        if name == "commit_ack_lost":
            self.proxy.arm(event["backend_pid"])
            # Release only the armed SQL boundary. Other workers remain gated.
            old_gate = self.control.block
            self.control.gate(lambda item: False if item is event else old_gate(item))
            assert self.proxy.dropped.wait(10), "Proxy did not intercept COMMIT acknowledgement"
            witness["network"] = self.proxy.evidence
        if name == "database_connection_lost":
            with self.connect(schema) as connection:
                assert connection.execute("SELECT pg_terminate_backend(%s) AS stopped", (event["backend_pid"],)).fetchone()["stopped"]
            witness["terminated_backend"] = event["backend_pid"]
        snapshot = self.snapshot(schema)  # Independent connection, while app is held.
        if name in {"chunk_partial", "recovery_crashes_again", "database_crash_restart"}:
            assert sum(key.startswith("chunk_review|") for key in snapshot) == (5 if phase == "crash-1" else 8)
            allowed = set(self.chunk_ids[:5 if phase == "crash-1" else 8])
            sent = {item["task_id"] for item in read_events(self.directory/"provider.jsonl")
                    if item["kind"] == "execution" and '"trial"' in item.get("operation_key", "")
                    and item["frozen_request"]["name"] == "chunk_review"}
            assert sent == allowed, "A gated chunk dispatched a provider request before the crash"
            witness["provider_chunk_executions_before_crash"] = len(sent)
        if name == "commit_ack_lost":
            assert f"chunk_review|{event['task_id']}|0" in snapshot
        if name in {"write_before_commit", "database_connection_lost"}:
            assert f"chunk_review|{event['task_id']}|0" not in snapshot
        if name.startswith("checkpoint_"):
            with self.connect(schema) as connection:
                status = connection.execute("SELECT status FROM checkpoints WHERE checkpoint_id=%s", (event["checkpoint_id"],)).fetchone()["status"]
            assert status == ("completed" if name == "checkpoint_after_commit" else "in_progress")
            witness["observed_checkpoint_status"] = status
        witness["committed_workers"] = sorted(snapshot)
        snapshot_file = self.directory / (phase + ".committed.json")
        snapshot_file.write_text(json.dumps(snapshot, indent=2, sort_keys=True))
        witness["committed_snapshot_file"] = snapshot_file.name
        self.kill(process)
        witness["application_exit"] = -signal.SIGKILL
        if name == "database_crash_restart":
            self.database.crash_restart()
            assert self.snapshot(schema) == snapshot
            witness["database_restarted"] = True
        witness["events_before_resume"] = len(self.control.events)
        self.committed_snapshots.append((snapshot, len(self.control.events)))
        self.faults.append(witness)
        self.control.gate(lambda _: False)

    def run(self):
        try:
            self.provider_url = self.start_provider()
            baseline_schema = self.initialize("baseline")
            baseline, output = self.start_app(baseline_schema, "baseline", "baseline")
            expected = self.finish_app(baseline, output)["business"]
            assert len(expected["prs"]) == 3 and sum(len(item["chunk_reviews"]) for item in expected["prs"]) == 12
            assert not expected["failures"]
            (self.directory / "baseline.json").write_text(json.dumps(expected, indent=2, sort_keys=True))
            if self.scenario.point == "invocation_probe":
                self.probe()
            elif self.scenario.negative:
                self.negative(baseline_schema)
            else:
                schema = self.initialize("trial")
                if self.scenario.name == "commit_ack_lost":
                    self.proxy = CommitProxy(self.database.url)
                for crash in range(self.scenario.crashes):
                    phase = f"crash-{crash+1}"
                    self.gate_for(phase, allowed=5 if crash == 0 else 8)
                    process, _ = self.start_app(schema, phase, "trial")
                    count = (5 if crash == 0 else 3) if self.scenario.name in {"chunk_partial", "recovery_crashes_again", "database_crash_restart"} else 1
                    self.inject(process, schema, phase, count)
                start_index, started = len(self.control.events), time.monotonic()
                resumed, output = self.start_app(schema, "resume", "trial")
                actual = self.finish_app(resumed, output)["business"]
                self.record["recovery_seconds"] = time.monotonic()-started
                progress = [item["observed_at"] for item in self.control.events[start_index:]
                            if item["point"] in {"write.committed", "checkpoint.committed", "ledger.committed"}]
                self.record["first_progress_seconds"] = min(progress)-started if progress else None
                self.record["business_equal"] = actual == expected
                assert actual == expected, "Business result differs from no-fault baseline"
                self.verify(schema)
            self.record["status"] = "passed"
        except Exception as exc:
            self.record["error"] = {"type": type(exc).__name__, "message": str(exc)}
            raise
        finally:
            self.record["provider_alive_at_end"] = self.provider is not None and self.provider.poll() is None
            try:
                self.close()
            except Exception as exc:
                self.record.update(status="failed", cleanup_error={"type": type(exc).__name__, "message": str(exc)})
                raise
            finally:
                (self.directory / "trial.json").write_text(json.dumps(self.record, indent=2, sort_keys=True))
        return self.record

    def probe(self):
        schema = self.initialize("probe")
        drift = self.scenario.negative
        process, output = self.start_app(schema, "probe", "probe", probe="drift" if drift else "version")
        result = self.finish_app(process, output, error=drift)
        ledger = [item for item in read_events(self.directory / "provider.jsonl") if '"probe"' in item.get("operation_key", "")]
        executions = [item for item in ledger if item["kind"] == "execution"]
        sends = [item for item in ledger if item["kind"] == "http"]
        self.record["execution_path"] = "controller_invocation_probe_not_full_graph_recovery"
        if drift:
            assert result["error_type"] == "FrozenRequestMismatch"
            assert len(executions) == len(sends) == 1
            self.record.update(correct_rejection=True, additional_provider_requests_after_mutation=0)
        else:
            assert len(executions) == len(sends) == 2
            assert executions[0]["operation_key"] != executions[1]["operation_key"]
            assert [item["business_fields"]["input_revision"] for item in executions] == [1, 2]
            self.record["correct_new_revision"] = True

    def negative(self, schema):
        count_before = len(read_events(self.directory / "provider.jsonl"))
        with self.connect(schema) as connection:
            if self.scenario.point == "corrupt_metadata":
                connection.execute("UPDATE checkpoints SET metadata='{}' WHERE checkpoint_id=(SELECT checkpoint_id FROM checkpoints ORDER BY superstep DESC LIMIT 1)")
            else:
                connection.execute("DELETE FROM checkpoint_blobs WHERE channel='artifacts'")
        process, output = self.start_app(schema, "rejected", "baseline")
        result = self.finish_app(process, output, error=True)
        assert result["error_type"] in {"CheckpointRecoveryError", "CheckpointIntegrityError", "UnsafeCheckpointReplay"}
        assert len(read_events(self.directory / "provider.jsonl")) == count_before
        self.record.update(correct_rejection=True, additional_provider_requests=0)

    def verify(self, schema):
        final = self.snapshot(schema)
        (self.directory / "recovered-writes.json").write_text(json.dumps(final, indent=2, sort_keys=True))
        lost, reruns = set(), {}
        for snapshot, event_index in self.committed_snapshots:
            for key, value in snapshot.items():
                # A new envelope copy can change attempt metadata, not its result.
                if key not in final or value["result"] != final[key]["result"]:
                    lost.add(key)
            for event in self.control.events[event_index:]:
                key = f"{event.get('channel')}|{event.get('task_id')}|{event.get('input_version')}"
                if event["point"] == "worker.enter" and key in snapshot:
                    reruns[event["sequence"]] = key
        self.record.update(committed_results_lost=len(lost), committed_worker_reruns=len(reruns))
        assert not lost, f"Committed results lost: {lost}"
        assert not reruns, f"Committed workers re-entered: {reruns}"
        ledger = [item for item in read_events(self.directory / "provider.jsonl") if '"trial"' in item.get("operation_key", "")]
        executions = Counter(item["operation_key"] for item in ledger if item["kind"] == "execution")
        additional = sum(max(0, count-1) for count in executions.values())
        queries = Counter(item["method"] for item in ledger if item["kind"] == "http")
        self.record.update(provider_business_executions=sum(executions.values()), provider_extra_executions=additional,
                           provider_http_requests=dict(queries), logical_calls=len(executions))
        assert len(executions) == 16, "Incomplete logical-call coverage"
        assert additional == (1 if self.scenario.provider == "status_only" else 0)
        if self.scenario.point == "provider.executed":
            target = next(item["operation_key"] for item in ledger if item["kind"] == "execution" and item["task_id"] == self.chunk_ids[0])
            path = [item["method"] for item in ledger if item["kind"] == "http" and item["operation_key"] == target]
            expected = {"idempotency": ["execute", "idempotency"], "reference": ["execute", "idempotency", "reference"],
                        "business": ["execute", "idempotency", "reference", "business"], "status_only": ["execute", "reference", "execute"]}[self.scenario.provider]
            assert path == expected, f"Incorrect provider fallback sequence: {path}"
            self.record["fallback_sequence"] = path
        with self.connect(schema) as connection:
            attempts = connection.execute("SELECT status, recovery_path, possible_duplicate FROM side_effect_attempts").fetchall()
        self.record["duplicate_risk_marked"] = any(row["possible_duplicate"] for row in attempts)
        if self.scenario.provider == "status_only":
            assert self.record["duplicate_risk_marked"]
            assert any(row["status"] == "retryable_failed" for row in attempts), "Resubmission bypassed controller retry"
        (self.directory / "attempts.json").write_text(json.dumps(attempts, indent=2))

    def close(self):
        self.control.gate(lambda _: False)
        for process in reversed(self.children):
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
        if self.proxy:
            self.proxy.close()
        self.control.close()
        for handle in self.handles:
            handle.close()
        with psycopg.connect(self.database.url) as connection:
            for schema in self.schemas:
                assert schema.startswith("test_recovery_") and len(schema) == 46
                connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
