"""Controller-owned input revisions, invocation scopes and conservative GC.

Source repair is NOT provider retry. Only a validated source digest can
authorize an input revision. A revision switch and its recovery checkpoint
commit together. Provider reconciliation keeps its independent ledger.
"""
from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable, Iterator

import psycopg
from psycopg.types.json import Jsonb

from github_ai_review.persistence import (
    CHECKPOINT_NAMESPACE, CheckpointIntegrityError, FrozenRequestMismatch,
    ReplayPolicy, _checkpoint_header, _lock_key, canonical_json, request_digest,
)


class WorkflowRevisionChanged(RuntimeError):
    """The controller must reload its durable generation, not retry old work."""


@dataclass(frozen=True)
class Invocation:
    thread_id: str
    workflow_digest: str
    task_id: str
    revision: int

    def operation_key(self, call_site: str, operation_version: int = 1) -> str:
        # Canonical encoding of controller identity; no request body enters it.
        return "invocation:v1:" + canonical_json([
            self.thread_id, self.workflow_digest, self.task_id, self.revision,
            call_site, operation_version,
        ])


CURRENT_INVOCATION: ContextVar[Invocation | None] = ContextVar("review_invocation", default=None)
MISSING = object()


class TaskVersions:
    def __init__(self, run: Any) -> None:
        self.run = run
        self.store = run.store
        self.scope = (run.thread_id, run.request_digest)
        with self.store._connect() as connection:
            self.store._lock(connection, ["workflow-revision", *self.scope])
            connection.execute(
                "INSERT INTO review_workflows (thread_id, request_digest) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                self.scope,
            )
            self.generation = connection.execute(
                "SELECT generation FROM review_workflows WHERE thread_id = %s AND request_digest = %s",
                self.scope,
            ).fetchone()["generation"]

    def validate_restore(self, checkpoint: dict[str, Any]) -> None:
        if checkpoint["metadata"].get("input_generation", 0) != self.generation:
            raise WorkflowRevisionChanged("Checkpoint belongs to an obsolete input generation")
        self.check_current()

    def check_current(self) -> None:
        with self.store._connect() as connection:
            self._guard(connection)

    def _guard(self, connection: Any) -> None:
        self.store.assert_generation(connection, *self.scope, self.generation)

    def _head(self, connection: Any, task_id: str) -> dict[str, Any] | None:
        row = connection.execute(
            "SELECT * FROM review_task_heads WHERE thread_id = %s AND request_digest = %s AND task_id = %s",
            (*self.scope, task_id),
        ).fetchone()
        if row and request_digest(self._descriptor(row)) != row["descriptor_digest"]:
            raise CheckpointIntegrityError(task_id, "Task/input descriptor digest mismatch; original digest is untrusted")
        return row

    @staticmethod
    def _descriptor(row: dict[str, Any]) -> dict[str, Any]:
        return {key: row[key] for key in (
            "thread_id", "request_digest", "task_id", "kind", "revision", "input_digest", "dependencies",
        )}

    def _version(self, connection: Any, head: dict[str, Any]) -> dict[str, Any] | None:
        return connection.execute(
            "SELECT * FROM review_task_versions WHERE thread_id = %s AND request_digest = %s AND task_id = %s AND revision = %s",
            (*self.scope, head["task_id"], head["revision"]),
        ).fetchone()

    @staticmethod
    def _decode(blob: Any, digest: str | None) -> Any:
        if blob is None or not digest:
            return MISSING
        try:
            value = json.loads(bytes(blob))
            return value if request_digest(value) == digest else MISSING
        except (ValueError, UnicodeError, TypeError):
            return MISSING

    def _save(self, connection: Any, task_id: str, kind: str, revision: int,
              value: Any, dependencies: dict[str, Any], *, result: Any = MISSING) -> dict[str, Any]:
        head = dict(thread_id=self.scope[0], request_digest=self.scope[1],
                    task_id=task_id, kind=kind, revision=revision,
                    input_digest=request_digest(value), dependencies=dependencies)
        connection.execute(
            """INSERT INTO review_task_heads
               (thread_id, request_digest, task_id, kind, revision, input_digest, dependencies, descriptor_digest)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (thread_id, request_digest, task_id) DO UPDATE SET
               revision = excluded.revision, input_digest = excluded.input_digest,
               dependencies = excluded.dependencies, descriptor_digest = excluded.descriptor_digest""",
            (*self.scope, task_id, kind, revision, head["input_digest"], Jsonb(dependencies), request_digest(head)),
        )
        connection.execute(
            """INSERT INTO review_task_versions
               (thread_id, request_digest, task_id, revision, generation, input_blob, result_blob, result_digest, status)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (*self.scope, task_id, revision, self.generation, canonical_json(value).encode(),
             None if result is MISSING else canonical_json(result).encode(),
             None if result is MISSING else request_digest(result),
             "succeeded" if kind == "source" or result is not MISSING else "pending"),
        )
        return head

    def source(self, task_id: str, loader: Callable[[], Any], *,
               seed: Any = MISSING, allow_refetch: bool = True) -> Any:
        """Use committed data first. Seed must come from a validated checkpoint.

        Remote I/O happens outside the transaction. Generation + revision CAS
        prevent two recoverers from publishing incompatible refresh results.
        Empty lists/dicts are valid frozen inputs, never a missing-data signal.
        """
        with self.store._connect() as connection:
            self._guard(connection)
            head = self._head(connection, task_id)
            if head is None and connection.execute(
                "SELECT 1 FROM review_task_heads WHERE thread_id = %s AND request_digest = %s AND dependencies->'sources' ? %s LIMIT 1",
                (*self.scope, task_id),
            ).fetchone():
                raise CheckpointIntegrityError(task_id, "Required original source descriptor is missing; cannot trust a new digest")
            if head and head["kind"] != "source":
                raise FrozenRequestMismatch("Task kind changed")
            version = self._version(connection, head) if head else None
            value = self._decode(version["input_blob"], head["input_digest"]) if version else MISSING
            if value is not MISSING:
                return value
            if head and seed is not MISSING and request_digest(seed) != head["input_digest"]:
                seed = MISSING  # Only an exact, trusted local replica can repair.
        if seed is MISSING and not allow_refetch:
            raise CheckpointIntegrityError(task_id, "Input missing and source refetch is forbidden")
        value = loader() if seed is MISSING else seed
        digest = request_digest(value)
        changed = False
        with self.store._connect() as connection:
            self._guard(connection)
            current = self._head(connection, task_id)
            if (current and current["revision"]) != (head and head["revision"]):
                raise WorkflowRevisionChanged("Concurrent input initialization/repair; restore before continuing")
            if current:
                repaired = self._version(connection, current)
                already = self._decode(repaired["input_blob"], current["input_digest"]) if repaired else MISSING
                if already is not MISSING:
                    return already  # Another recoverer repaired this exact revision.
            if head is None:
                self._save(connection, task_id, "source", 1, value, {})
            elif digest == head["input_digest"]:
                # Recheck a concurrent same-version repair; always restore the
                # original digest. No new invocation identity is allocated.
                connection.execute(
                    """INSERT INTO review_task_versions
                       (thread_id, request_digest, task_id, revision, generation, input_blob, status)
                       VALUES (%s, %s, %s, %s, %s, %s, 'succeeded')
                       ON CONFLICT (thread_id, request_digest, task_id, revision)
                       DO UPDATE SET input_blob = excluded.input_blob""",
                    (*self.scope, task_id, head["revision"], self.generation, canonical_json(value).encode()),
                )
            else:
                self._switch_source(connection, head, value)
                changed = True
        if changed:
            raise WorkflowRevisionChanged(f"Source {task_id} changed; committed a new input generation")
        return value

    def _switch_source(self, connection: Any, old: dict[str, Any], value: Any) -> None:
        """Input + invalidations + durable pending manifest + checkpoint: one commit."""
        new_generation = self.generation + 1
        connection.execute(
            "UPDATE review_workflows SET generation = %s WHERE thread_id = %s AND request_digest = %s",
            (new_generation, *self.scope),
        )
        affected = [old["task_id"]]
        for row in connection.execute(
            "SELECT * FROM review_task_heads WHERE thread_id = %s AND request_digest = %s AND kind = 'call'",
            self.scope,
        ).fetchall():
            self._head(connection, row["task_id"])
            if old["task_id"] in row["dependencies"].get("sources", {}):
                affected.append(row["task_id"])
        connection.execute(
            "UPDATE review_task_versions SET status = 'superseded' WHERE thread_id = %s AND request_digest = %s AND task_id = ANY(%s)",
            (*self.scope, affected),
        )
        self._save(connection, old["task_id"], "source", old["revision"] + 1, value, {})
        connection.execute(
            "UPDATE review_task_versions SET generation = %s WHERE thread_id = %s AND request_digest = %s AND task_id = %s AND revision = %s",
            (new_generation, *self.scope, old["task_id"], old["revision"] + 1),
        )
        self.store._lock(connection, ["checkpoint", self.scope[0], CHECKPOINT_NAMESPACE, self.scope[1]])
        latest = connection.execute(
            "SELECT * FROM checkpoints WHERE thread_id = %s AND request_digest = %s AND checkpoint_ns = %s ORDER BY superstep DESC LIMIT 1",
            (*self.scope, CHECKPOINT_NAMESPACE),
        ).fetchone()
        if latest:
            _checkpoint_header(latest)
        self.store._write_checkpoint(
            connection, thread_id=self.scope[0], request_digest_value=self.scope[1],
            run_id=self.run.run_id, checkpoint_id=uuid.uuid4().hex,
            parent_checkpoint_id=latest["checkpoint_id"] if latest else None,
            superstep=latest["superstep"] + 1 if latest else 0, status="completed",
            state={"_durability": {"input_generation": new_generation, "pending_tasks": affected[1:]}},
            next_nodes=["build_repo_context", "review_plan"], task_ids=affected[1:],
            metadata={"step_key": "input_version_update", "input_generation": new_generation,
                      "frozen_request": dict(self.run.frozen_request),
                      "source_update": {"task_id": old["task_id"], "from_revision": old["revision"],
                                        "to_revision": old["revision"] + 1, "old_digest": old["input_digest"],
                                        "new_digest": request_digest(value)},
                      "replay_policy": ReplayPolicy(reason="Business revision boundary; never restore superseded inputs").as_metadata()},
        )

    def sources(self, task_ids: list[str]) -> dict[str, int]:
        with self.store._connect() as connection:
            self._guard(connection)
            result = {}
            for task_id in task_ids:
                head = self._head(connection, task_id)
                version = self._version(connection, head) if head else None
                if not head or head["kind"] != "source" or not version or self._decode(version["input_blob"], head["input_digest"]) is MISSING:
                    raise CheckpointIntegrityError(task_id, "Required source input is not durably available")
                result[task_id] = head["revision"]
            return result

    def call(self, task_id: str, inputs: dict[str, Any], sources: dict[str, int],
             evidence: Any, fn: Callable[[dict[str, Any]], Any]) -> Any:
        """Prepare a logical call before dispatch, bind it without shared mutation.

        Source revisions and controller-provided upstream completion evidence
        authorize new revisions. Within unchanged dependencies, drift is an
        error, NOT another content-addressed side-effect record.
        """
        dependencies = {"sources": sources, "evidence_digest": request_digest(evidence)}
        with self.lease():
            with self.store._connect() as connection:
                self._guard(connection)
                for source, revision in sources.items():
                    head = self._head(connection, source)
                    if not head or head["revision"] != revision:
                        raise WorkflowRevisionChanged("Call depends on an obsolete source revision")
                head = self._head(connection, task_id)
                if head and head["kind"] != "call":
                    raise FrozenRequestMismatch("Task kind changed")
                old = self._version(connection, head) if head else None
                result = self._decode(old["result_blob"], old["result_digest"]) if old else MISSING
                if old and old["result_blob"] is not None and result is MISSING:
                    raise CheckpointIntegrityError(task_id, "Persisted task result digest mismatch")
                if head and head["dependencies"] == dependencies:
                    if head["input_digest"] != request_digest(inputs):
                        raise FrozenRequestMismatch(f"Unversioned input drift in {task_id}")
                    frozen = self._decode(old["input_blob"], head["input_digest"]) if old else MISSING
                    if frozen is MISSING:
                        raise CheckpointIntegrityError(task_id, "Frozen call input is missing/corrupt; do not reconstruct a provider request")
                else:
                    # Copy a verified success only if the COMPLETE actual call
                    # input matches; a matching patch alone is insufficient.
                    if not head or head["input_digest"] != request_digest(inputs):
                        result = MISSING
                    if head:
                        connection.execute(
                            "UPDATE review_task_versions SET status = 'superseded' WHERE thread_id = %s AND request_digest = %s AND task_id = %s",
                            (*self.scope, task_id),
                        )
                    head = self._save(connection, task_id, "call", head["revision"] + 1 if head else 1,
                                      inputs, dependencies, result=result)
                    frozen = json.loads(canonical_json(inputs))
                if result is not MISSING:
                    return result
            invocation = Invocation(*self.scope, task_id, head["revision"])
            token = CURRENT_INVOCATION.set(invocation)
            try:
                result = fn(frozen)
            finally:
                CURRENT_INVOCATION.reset(token)
            with self.store._connect() as connection:
                self._guard(connection)
                current = self._head(connection, task_id)
                if current is None or current["revision"] != head["revision"]:
                    raise WorkflowRevisionChanged("Discarding a superseded task's late result")
                connection.execute(
                    """UPDATE review_task_versions SET result_blob = %s, result_digest = %s, status = 'succeeded'
                       WHERE thread_id = %s AND request_digest = %s AND task_id = %s AND revision = %s AND status = 'pending'""",
                    (canonical_json(result).encode(), request_digest(result), *self.scope, task_id, head["revision"]),
                )
            return result

    @property
    def _lease_key(self) -> int:
        return _lock_key([self.store.schema, "workflow-readers", *self.scope])

    def rebind_recovered(self, task_id: str, *, whole_pr: bool = False) -> None:
        """Copy nested call records behind a validated successful worker write.

        ONLY the controller may call this after load_successful_writes proved
        the worker's complete input digest matches (and rejected partial PRs).
        Otherwise skipped workers would leave their call results in superseded
        rows, which GC could erase even though the new graph reused them.
        """
        prefix = task_id.removesuffix("review") if whole_pr else task_id
        with self.store._connect() as connection:
            self._guard(connection)
            rows = connection.execute(
                """SELECT * FROM review_task_heads WHERE thread_id = %s AND request_digest = %s AND kind = 'call'
                   AND (task_id = %s OR (%s AND left(task_id, length(%s)) = %s))""",
                (*self.scope, task_id, whole_pr, prefix, prefix),
            ).fetchall()
            for row in rows:
                head = self._head(connection, row["task_id"])
                old = self._version(connection, head)
                frozen = self._decode(old["input_blob"], head["input_digest"]) if old else MISSING
                result = self._decode(old["result_blob"], old["result_digest"]) if old else MISSING
                if frozen is MISSING or result is MISSING:
                    raise CheckpointIntegrityError(head["task_id"], "Reused worker call is not independently recoverable")
                sources = {}
                for source_id in head["dependencies"]["sources"]:
                    source = self._head(connection, source_id)
                    if not source:
                        raise CheckpointIntegrityError(source_id, "Reused worker source descriptor is missing")
                    sources[source_id] = source["revision"]
                dependencies = {**head["dependencies"], "sources": sources}
                if dependencies == head["dependencies"] and old["status"] == "succeeded":
                    continue
                connection.execute(
                    "UPDATE review_task_versions SET status = 'superseded' WHERE thread_id = %s AND request_digest = %s AND task_id = %s",
                    (*self.scope, head["task_id"]),
                )
                self._save(connection, head["task_id"], "call", head["revision"] + 1, frozen, dependencies, result=result)

    @contextmanager
    def lease(self) -> Iterator[None]:
        # Session lock: not a transaction or a pooled connection held over I/O.
        # Process death closes the session; GC uses a non-blocking exclusive lock.
        with psycopg.connect(self.store._pool.conninfo, autocommit=True, connect_timeout=5) as connection:
            connection.execute("SELECT pg_advisory_lock_shared(%s)", (self._lease_key,))
            try:
                self.check_current()
                yield
            finally:
                connection.execute("SELECT pg_advisory_unlock_shared(%s)", (self._lease_key,))

    @contextmanager
    def publication_guard(self) -> Iterator[None]:
        """Serialize brief local file publication with an input-version switch."""
        with self.store._connect() as connection:
            self._guard(connection)
            yield

    def collect(self, state: dict[str, Any]) -> dict[str, Any]:
        """Full-coverage anchor, no live readers, then exact scoped physical GC.

        Conservatively wait for ALL current branches to succeed. A higher
        superstep number alone proves neither branch coverage nor independence.
        The side-effect journal is deliberately never deleted here.
        """
        if not self.generation:
            return {"collected": False, "reason": "no_source_revision"}
        execution = state.get("execution", {})
        if (execution.get("failed_pr_reviews") or execution.get("failed_pr_planning")
                or any(item.get("failed_chunk_reviews") for item in state.get("artifacts", {}).get("pr_reviews", []))):
            return {"collected": False, "reason": "incomplete_coverage"}
        with self.store._connect() as connection:
            self._guard(connection)
            locked = connection.execute("SELECT pg_try_advisory_xact_lock(%s) AS acquired", (self._lease_key,)).fetchone()
            if not locked["acquired"]:
                return {"collected": False, "reason": "active_readers"}
            self.store._lock(connection, ["checkpoint", self.scope[0], CHECKPOINT_NAMESPACE, self.scope[1]])
            row = connection.execute(
                "SELECT * FROM checkpoints WHERE thread_id = %s AND request_digest = %s AND checkpoint_ns = %s ORDER BY superstep DESC LIMIT 1",
                (*self.scope, CHECKPOINT_NAMESPACE),
            ).fetchone()
            if not row:
                return {"collected": False, "reason": "no_anchor"}
            header = _checkpoint_header(row)
            committed = self.store._checkpoint_state(connection, row, header)
            if (row["status"] != "completed" or header["next_nodes"] or header["metadata"].get("step_key") != "export"
                    or header["metadata"].get("input_generation") != self.generation or committed != state):
                return {"collected": False, "reason": "no_complete_current_anchor"}
            # Check every active input/result before removing any fallback data.
            for head in connection.execute("SELECT * FROM review_task_heads WHERE thread_id = %s AND request_digest = %s", self.scope).fetchall():
                self._head(connection, head["task_id"])
                version = self._version(connection, head)
                if not version or version["status"] == "superseded":
                    continue  # Removed branch: keep only its monotonic head.
                if (version["status"] != "succeeded" or self._decode(version["input_blob"], head["input_digest"]) is MISSING
                        or (head["kind"] == "call" and self._decode(version["result_blob"], version["result_digest"]) is MISSING)):
                    return {"collected": False, "reason": "active_task_incomplete"}
            anchor = uuid.uuid4().hex
            anchor_state = json.loads(canonical_json(state))
            anchor_state.get("_runtime", {}).get("review_plan", {}).pop("_checkpoint_id", None)
            self.store._write_checkpoint(
                connection, thread_id=self.scope[0], request_digest_value=self.scope[1], run_id=self.run.run_id,
                checkpoint_id=anchor, parent_checkpoint_id=None, superstep=row["superstep"] + 1,
                status="completed", state=anchor_state, next_nodes=[], task_ids=[],
                metadata={"step_key": "export", "input_generation": self.generation, "gc_anchor": True,
                          "frozen_request": dict(self.run.frozen_request),
                          "replay_policy": ReplayPolicy(reason="Independent compacted recovery anchor").as_metadata()},
            )
            writes = connection.execute(
                "DELETE FROM checkpoint_writes WHERE thread_id = %s AND request_digest = %s AND checkpoint_ns = %s",
                (*self.scope, CHECKPOINT_NAMESPACE),
            ).rowcount
            checkpoints = connection.execute(
                "DELETE FROM checkpoints WHERE thread_id = %s AND request_digest = %s AND checkpoint_ns = %s AND checkpoint_id <> %s",
                (*self.scope, CHECKPOINT_NAMESPACE, anchor),
            ).rowcount
            blobs = connection.execute(
                """DELETE FROM checkpoint_blobs b WHERE b.thread_id = %s AND b.request_digest = %s AND b.checkpoint_ns = %s
                   AND NOT EXISTS (SELECT 1 FROM checkpoints c WHERE c.thread_id = b.thread_id AND c.checkpoint_ns = b.checkpoint_ns
                                   AND c.channel_versions ->> b.channel = b.version)""",
                (*self.scope, CHECKPOINT_NAMESPACE),
            ).rowcount
            versions = connection.execute(
                "DELETE FROM review_task_versions WHERE thread_id = %s AND request_digest = %s AND status = 'superseded'",
                self.scope,
            ).rowcount
        self.run._checkpoint_id = self.run._expected_head_id = anchor
        self.run._write_sources = []
        state.clear()
        state.update(anchor_state)
        return {"collected": True, "checkpoints": checkpoints, "blobs": blobs, "writes": writes, "task_versions": versions}
