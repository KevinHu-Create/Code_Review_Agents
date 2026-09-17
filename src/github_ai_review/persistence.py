"""Durable checkpoints and side-effect records for review execution.

The schema deliberately mirrors the three-part checkpoint layout used by
durable graph runtimes:

* ``checkpoints`` stores recovery metadata and channel-version pointers.
* ``checkpoint_blobs`` stores immutable channel values at superstep bounds.
* ``checkpoint_writes`` stores controller-accepted worker envelopes while a
  fan-out superstep is still in flight.

Provider calls use a separate side-effect ledger keyed by local invocation
identity. Provider recovery keys and frozen requests are data for the external
recovery strategies, not alternative local cache indexes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from contextlib import contextmanager
from importlib.resources import files
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool


CHECKPOINT_NAMESPACE = "github_ai_review"
LOGGER = logging.getLogger(__name__)


class CheckpointRecoveryError(RuntimeError):
    """Recovery cannot safely continue; never treat this as an empty/new run."""

    def __init__(self, checkpoint_id: str, reason: str) -> None:
        self.checkpoint_id = checkpoint_id
        self.reason = reason
        super().__init__(f"Checkpoint {checkpoint_id}: {reason}")


class CheckpointIntegrityError(CheckpointRecoveryError):
    """A checkpoint, referenced blob, or accepted write failed validation."""


class UnsafeCheckpointReplay(CheckpointRecoveryError):
    """An incomplete checkpoint cannot be bypassed under its replay contract."""


@dataclass(frozen=True)
class ReplayPolicy:
    """Controller declaration for replaying the transition into a checkpoint.

    Frozen channel digests bind replay to its original inputs, not wall-clock
    time or a fresh external read. This is an explicit contract, not an
    inference that an arbitrary node is deterministic or externally idempotent.
    """

    mode: str = "blocked"
    reason: str = "Replay safety was not declared"
    input_digests: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def safe(cls, reason: str, *, frozen_channels: Mapping[str, Any] | None = None) -> "ReplayPolicy":
        return cls("safe", reason, {
            channel: request_digest(value)
            for channel, value in (frozen_channels or {}).items()
        })

    def as_metadata(self) -> dict[str, Any]:
        if self.mode not in {"safe", "blocked"} or not self.reason:
            raise ValueError("Replay policy requires safe/blocked mode and a reason")
        return {"version": 1, "mode": self.mode, "reason": self.reason,
                "input_digests": dict(self.input_digests)}


class FrozenRequestMismatch(RuntimeError):
    """A stable operation key was reused with a different frozen request."""


def canonical_json(value: Any) -> str:
    """Return deterministic JSON suitable for persistence and hashing."""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=_json_default,
        allow_nan=False,
    )


def request_digest(value: Any) -> str:
    """Return the SHA-256 digest of a canonicalized request value."""
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def new_run_id(thread_id: str) -> str:
    """Create an execution-attempt id while retaining the stable thread id."""
    return f"{thread_id}:{uuid.uuid4().hex}"


class CheckpointStore:
    """PostgreSQL saver with independent transactions from a bounded pool.

    Each schema owns its migration history. Transaction-scoped advisory locks
    serialize only conflicting checkpoint identities or side-effect keys.
    """

    def __init__(
        self,
        database_url: str,
        *,
        schema: str = "github_ai_review",
        pool_size: int = 8,
    ) -> None:
        if not isinstance(database_url, str) or not database_url:
            raise ValueError(
                "CHECKPOINT_DATABASE_URL is required for PostgreSQL checkpoints"
            )
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError(
                "Checkpoint schema must be a lowercase PostgreSQL identifier"
            )
        if pool_size < 1:
            raise ValueError("Checkpoint pool size must be positive")
        try:
            info = conninfo_to_dict(database_url)
        except psycopg.ProgrammingError:
            raise ValueError(
                "Invalid PostgreSQL checkpoint connection string"
            ) from None
        self.schema = schema
        self.database = info.get("dbname", "")
        self.endpoint = {
            "host": info.get("host", "local socket"),
            "port": info.get("port", "5432"),
            "database": self.database,
            "schema": schema,
        }
        self._pool = ConnectionPool(
            conninfo=database_url,
            min_size=0,
            max_size=pool_size,
            timeout=10,
            open=False,
            kwargs={
                "row_factory": dict_row,
                "connect_timeout": 5,
                "application_name": "github_ai_review",
                "options": f"-csearch_path={schema},pg_catalog",
            },
        )
        self._pool.open()
        try:
            self._initialize()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self._pool.close()

    def __enter__(self) -> "CheckpointStore":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def start_checkpoint(
        self,
        *,
        thread_id: str,
        run_id: str,
        request_digest_value: str,
        state: Mapping[str, Any],
        step_key: str,
        next_nodes: list[str],
        task_ids: list[str],
        metadata: Mapping[str, Any] | None = None,
        replay_policy: ReplayPolicy | None = None,
        parent_checkpoint_id: str | None = None,
        expected_head_id: str | None = None,
        expected_generation: int | None = None,
    ) -> str:
        """Persist pre-step state and mark a new superstep in progress."""
        checkpoint_id = uuid.uuid4().hex
        with self._connect() as connection:
            self.assert_generation(connection, thread_id, request_digest_value, expected_generation)
            self._lock(
                connection,
                ["checkpoint", thread_id, CHECKPOINT_NAMESPACE, request_digest_value],
            )
            latest = connection.execute(
                """
                SELECT checkpoint_id, superstep
                FROM checkpoints
                WHERE thread_id = %s AND checkpoint_ns = %s AND request_digest = %s
                ORDER BY superstep DESC, created_at DESC
                LIMIT 1
                """,
                (thread_id, CHECKPOINT_NAMESPACE, request_digest_value),
            ).fetchone()
            parent_id = str(latest["checkpoint_id"]) if latest else None
            if expected_head_id is not None and parent_id != expected_head_id:
                raise CheckpointRecoveryError(expected_head_id, "Recovery head changed; restore again before advancing")
            if parent_checkpoint_id is not None:
                parent = connection.execute(
                    "SELECT * FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = %s AND checkpoint_id = %s AND request_digest = %s",
                    (thread_id, CHECKPOINT_NAMESPACE, parent_checkpoint_id, request_digest_value),
                ).fetchone()
                if parent is None:
                    raise CheckpointRecoveryError(parent_checkpoint_id, "Recovery parent is missing or belongs to another workflow")
                _checkpoint_header(parent)
                parent_id = parent_checkpoint_id
            superstep = int(latest["superstep"]) + 1 if latest else 0
            checkpoint_metadata = {
                **dict(metadata or {}), "step_key": step_key,
                "replay_policy": (replay_policy or ReplayPolicy()).as_metadata(),
            }
            self._write_checkpoint(
                connection,
                thread_id=thread_id,
                run_id=run_id,
                request_digest_value=request_digest_value,
                checkpoint_id=checkpoint_id,
                parent_checkpoint_id=parent_id,
                superstep=superstep,
                status="in_progress",
                state=state,
                next_nodes=next_nodes,
                task_ids=task_ids,
                metadata=checkpoint_metadata,
            )
        return checkpoint_id

    def complete_checkpoint(
        self,
        *,
        thread_id: str,
        run_id: str,
        checkpoint_id: str,
        request_digest_value: str,
        state: Mapping[str, Any],
        next_nodes: list[str],
        metadata: Mapping[str, Any] | None = None,
        expected_generation: int | None = None,
    ) -> None:
        """Atomically publish the global state at a completed superstep."""
        with self._connect() as connection:
            self.assert_generation(connection, thread_id, request_digest_value, expected_generation)
            row = connection.execute(
                """
                SELECT *
                FROM checkpoints
                WHERE thread_id = %s AND checkpoint_ns = %s AND checkpoint_id = %s
                FOR UPDATE
                """,
                (thread_id, CHECKPOINT_NAMESPACE, checkpoint_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown checkpoint: {checkpoint_id}")
            if row["run_id"] != run_id or row["request_digest"] != request_digest_value:
                raise FrozenRequestMismatch(
                    "Checkpoint owner or workflow digest changed"
                )
            header = _checkpoint_header(row)
            checkpoint_metadata = dict(header["metadata"])
            checkpoint_metadata.update(dict(metadata or {}))
            self._write_checkpoint(
                connection,
                thread_id=thread_id,
                run_id=run_id,
                request_digest_value=request_digest_value,
                checkpoint_id=checkpoint_id,
                parent_checkpoint_id=row["parent_checkpoint_id"],
                superstep=int(row["superstep"]),
                status="completed",
                state=state,
                next_nodes=next_nodes,
                task_ids=header["task_ids"],
                metadata=checkpoint_metadata,
            )

    def put_write(
        self,
        *,
        thread_id: str,
        run_id: str,
        checkpoint_id: str,
        request_digest_value: str,
        task_id: str,
        task_path: str,
        channel: str,
        value: Mapping[str, Any],
        index: int = 0,
        expected_generation: int | None = None,
    ) -> None:
        """Persist one controller-accepted intermediate worker envelope."""
        now = _utc_now()
        blob = canonical_json(value).encode("utf-8")
        with self._connect() as connection:
            self.assert_generation(connection, thread_id, request_digest_value, expected_generation)
            connection.execute(
                """
                INSERT INTO checkpoint_writes (
                    thread_id, checkpoint_ns, checkpoint_id, run_id,
                    request_digest, task_id, task_path, idx, channel,
                    type, blob, status, created_at, updated_at, blob_digest
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'json', %s, %s, %s, %s, %s)
                ON CONFLICT(thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
                DO UPDATE SET
                    run_id = excluded.run_id,
                    request_digest = excluded.request_digest,
                    task_path = excluded.task_path,
                    channel = excluded.channel,
                    type = excluded.type,
                    blob = excluded.blob,
                    blob_digest = excluded.blob_digest,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                WHERE checkpoint_writes.status <> 'success'
                """,
                (
                    thread_id,
                    CHECKPOINT_NAMESPACE,
                    checkpoint_id,
                    run_id,
                    request_digest_value,
                    task_id,
                    task_path,
                    index,
                    channel,
                    blob,
                    str(value.get("status") or "unknown"),
                    now,
                    now,
                    hashlib.sha256(blob).hexdigest(),
                ),
            )

    def load_latest(
        self, *, thread_id: str, request_digest_value: str
    ) -> dict[str, Any] | None:
        """Validate the head, or recover a complete, explicitly replay-safe parent.

        Never assemble a state from different checkpoints. Header corruption
        stops traversal: its parent pointer and replay contract are untrusted.
        Blob corruption permits traversal only through declared safe steps.
        """
        with self._connect() as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            row = connection.execute(
                """
                SELECT * FROM checkpoints
                WHERE thread_id = %s AND checkpoint_ns = %s AND request_digest = %s
                ORDER BY superstep DESC, created_at DESC
                LIMIT 1
                """,
                (thread_id, CHECKPOINT_NAMESPACE, request_digest_value),
            ).fetchone()
            if row is None:
                return None
            requested_id = str(row["checkpoint_id"])
            skipped: list[dict[str, Any]] = []
            replay_contracts: list[tuple[str, dict[str, Any]]] = []
            visited: set[str] = set()
            while True:
                checkpoint_id = str(row["checkpoint_id"])
                if checkpoint_id in visited:
                    raise CheckpointIntegrityError(checkpoint_id, "Cycle in checkpoint ancestry")
                visited.add(checkpoint_id)
                header = _checkpoint_header(row)
                try:
                    state = self._checkpoint_state(connection, row, header)
                except CheckpointIntegrityError as exc:
                    problem = exc.reason
                else:
                    if not skipped or row["status"] == "completed":
                        if skipped and not row["integrity_digest"]:
                            raise UnsafeCheckpointReplay(checkpoint_id, "Legacy ancestor has no descriptor digest; completeness cannot be verified for rollback")
                        for crossed_id, policy in replay_contracts:
                            for channel, digest in policy["input_digests"].items():
                                if channel not in state or request_digest(state[channel]) != digest:
                                    raise UnsafeCheckpointReplay(crossed_id, f"Frozen replay input {channel!r} is unavailable or changed at ancestor {checkpoint_id}")
                        recovery = {
                            "requested_checkpoint_id": requested_id,
                            "restored_checkpoint_id": checkpoint_id,
                            "fallback": bool(skipped),
                            "skipped_checkpoints": skipped,
                        }
                        if skipped:
                            LOGGER.warning("Checkpoint fallback: %s -> %s (%d skipped)", requested_id, checkpoint_id, len(skipped))
                        return {
                            **header, "state": state, "recovery": recovery,
                        }
                    problem = "Ancestor is still in progress, not a completed recovery boundary"
                policy = header["metadata"].get("replay_policy")
                if (not row["integrity_digest"] or not isinstance(policy, dict)
                        or policy.get("version") != 1 or policy.get("mode") != "safe"):
                    reason = policy.get("reason", "Unknown/legacy replay contract") if isinstance(policy, dict) else "Unknown/legacy replay contract"
                    raise UnsafeCheckpointReplay(checkpoint_id, f"{problem}; replay blocked: {reason}")
                replay_contracts.append((checkpoint_id, policy))
                skipped.append({"checkpoint_id": checkpoint_id, "step_key": header["metadata"].get("step_key"), "reason": problem})
                parent_id = row["parent_checkpoint_id"]
                if parent_id is None:
                    raise CheckpointRecoveryError(checkpoint_id, "No complete compatible ancestor remains; refusing to start a new run")
                parent = connection.execute(
                    "SELECT * FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = %s AND checkpoint_id = %s AND request_digest = %s",
                    (thread_id, CHECKPOINT_NAMESPACE, parent_id, request_digest_value),
                ).fetchone()
                if parent is None or int(parent["superstep"]) >= int(row["superstep"]):
                    raise CheckpointIntegrityError(checkpoint_id, "Broken, cyclic, or incompatible parent checkpoint")
                row = parent

    def _checkpoint_state(
        self, connection: psycopg.Connection, row: Mapping[str, Any], header: Mapping[str, Any]
    ) -> dict[str, Any]:
        checkpoint_id = str(row["checkpoint_id"])
        state: dict[str, Any] = {}
        for channel, version in header["channel_versions"].items():
            blob_row = connection.execute(
                """SELECT type, blob, request_digest, superstep, run_id FROM checkpoint_blobs
                   WHERE thread_id = %s AND checkpoint_ns = %s AND channel = %s AND version = %s""",
                (row["thread_id"], row["checkpoint_ns"], channel, version),
            ).fetchone()
            if blob_row is None:
                raise CheckpointIntegrityError(checkpoint_id, f"Missing blob for channel {channel!r}")
            if (blob_row["type"] != "json" or blob_row["request_digest"] != row["request_digest"]
                    or blob_row["run_id"] != row["run_id"]
                    or int(blob_row["superstep"]) != int(row["superstep"])):
                raise CheckpointIntegrityError(checkpoint_id, f"Incompatible blob for channel {channel!r}")
            blob = bytes(blob_row["blob"])
            expected_version = f"{row['request_digest']}:{int(row['superstep']):020d}:{hashlib.sha256(blob).hexdigest()}"
            if version != expected_version:
                raise CheckpointIntegrityError(checkpoint_id, f"SHA-256 mismatch for channel {channel!r}")
            state[channel] = _strict_checkpoint_json(blob, checkpoint_id, f"channel {channel!r}")
        return state

    def load_successful_writes(
        self,
        *,
        thread_id: str,
        request_digest_value: str,
        channel: str,
        tasks: list[Any],
        checkpoint_id: str | None = None,
        additional_checkpoint_ids: list[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return reusable success envelopes whose task input digest still matches."""
        current_tasks = {str(task.task_id): task for task in tasks}
        if not current_tasks:
            return {}
        placeholders = ",".join("%s" for _ in current_tasks)
        query = f"""
            SELECT task_id, blob, blob_digest, status, type, checkpoint_id
            FROM checkpoint_writes
            WHERE thread_id = %s AND checkpoint_ns = %s
              AND request_digest = %s AND channel = %s AND status = 'success'
              AND task_id IN ({placeholders})
            ORDER BY updated_at DESC
        """
        params = [
            thread_id,
            CHECKPOINT_NAMESPACE,
            request_digest_value,
            channel,
            *current_tasks,
        ]
        recovered: dict[str, dict[str, Any]] = {}
        with self._connect() as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            if checkpoint_id is None:
                head = connection.execute(
                    "SELECT checkpoint_id FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = %s AND request_digest = %s ORDER BY superstep DESC LIMIT 1",
                    (thread_id, CHECKPOINT_NAMESPACE, request_digest_value),
                ).fetchone()
                if head is None:
                    return {}
                checkpoint_id = head["checkpoint_id"]
            allowed = self._write_lineage(connection, thread_id, request_digest_value,
                                          [checkpoint_id, *(additional_checkpoint_ids or [])])
            query = query.replace("ORDER BY updated_at DESC", "AND checkpoint_id = ANY(%s) ORDER BY updated_at DESC")
            params.append(allowed)
            for row in connection.execute(query, params).fetchall():
                task_id = str(row["task_id"])
                if task_id in recovered:
                    continue
                blob = bytes(row["blob"])
                if row["type"] != "json" or (row["blob_digest"] is not None and hashlib.sha256(blob).hexdigest() != row["blob_digest"]):
                    raise CheckpointIntegrityError(row["checkpoint_id"], f"Corrupt accepted write for task {task_id!r}")
                envelope = _strict_checkpoint_json(blob, row["checkpoint_id"], "accepted write")
                if (not isinstance(envelope, dict) or envelope.get("task_id") != task_id
                        or envelope.get("status") != "success" or "result" not in envelope
                        or not isinstance(envelope.get("metadata", {}), dict)):
                    raise CheckpointIntegrityError(row["checkpoint_id"], f"Invalid accepted write for task {task_id!r}")
                if channel == "pr_review" and (envelope.get("result") or {}).get(
                    "failed_chunk_reviews"
                ):
                    # A PR envelope with failed child chunks is useful partial
                    # output, but it is not a recoverable terminal success.
                    continue
                stored_digest = str(
                    (envelope.get("metadata") or {}).get("input_digest") or ""
                )
                current_digest = str(
                    (current_tasks[task_id].metadata or {}).get("input_digest") or ""
                )
                if current_digest and stored_digest != current_digest:
                    continue
                envelope["recovered"] = True
                recovered[task_id] = envelope
        return recovered

    def _write_lineage(
        self, connection: psycopg.Connection, thread_id: str, digest: str, roots: list[str]
    ) -> list[str]:
        """Keep writes from ancestors and explicitly retained rollback branches only."""
        pending: list[tuple[str, int | None]] = [(root, None) for root in roots]
        visited: dict[str, int] = {}
        while pending:
            checkpoint_id, child_step = pending.pop()
            if checkpoint_id in visited:
                if child_step is not None and visited[checkpoint_id] >= child_step:
                    raise CheckpointIntegrityError(checkpoint_id, "Cyclic or non-ancestral write history")
                continue
            row = connection.execute(
                "SELECT * FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = %s AND request_digest = %s AND checkpoint_id = %s",
                (thread_id, CHECKPOINT_NAMESPACE, digest, checkpoint_id),
            ).fetchone()
            if row is None:
                raise CheckpointIntegrityError(checkpoint_id, "Missing or incompatible write-history checkpoint")
            step = int(row["superstep"])
            if child_step is not None and step >= child_step:
                raise CheckpointIntegrityError(checkpoint_id, "Cyclic or non-ancestral write history")
            header = _checkpoint_header(row)
            visited[checkpoint_id] = step
            if row["parent_checkpoint_id"]:
                pending.append((row["parent_checkpoint_id"], step))
            sources = header["metadata"].get("recovery_write_sources", [])
            if sources and not row["integrity_digest"]:
                raise CheckpointIntegrityError(checkpoint_id, "Unverified recovery write sources")
            pending.extend((source, step) for source in sources)
        return sorted(visited)

    def _write_checkpoint(
        self,
        connection: psycopg.Connection,
        *,
        thread_id: str,
        run_id: str,
        request_digest_value: str,
        checkpoint_id: str,
        parent_checkpoint_id: str | None,
        superstep: int,
        status: str,
        state: Mapping[str, Any],
        next_nodes: list[str],
        task_ids: list[str],
        metadata: Mapping[str, Any],
    ) -> None:
        now = _utc_now()
        metadata = {**metadata, "checkpoint_format": 3}
        versions: dict[str, str] = {}
        for channel, value in state.items():
            encoded = canonical_json(value).encode("utf-8")
            digest = hashlib.sha256(encoded).hexdigest()
            version = f"{request_digest_value}:{superstep:020d}:{digest}"
            versions[str(channel)] = version
            connection.execute(
                """
                INSERT INTO checkpoint_blobs (
                    thread_id, checkpoint_ns, channel, version, type, blob,
                    run_id, request_digest, superstep, created_at
                ) VALUES (%s, %s, %s, %s, 'json', %s, %s, %s, %s, %s)
                ON CONFLICT (thread_id, checkpoint_ns, channel, version) DO NOTHING
                """,
                (
                    thread_id,
                    CHECKPOINT_NAMESPACE,
                    str(channel),
                    version,
                    encoded,
                    run_id,
                    request_digest_value,
                    superstep,
                    now,
                ),
            )
        descriptor = {
            "thread_id": thread_id, "checkpoint_ns": CHECKPOINT_NAMESPACE,
            "checkpoint_id": checkpoint_id, "parent_checkpoint_id": parent_checkpoint_id,
            "run_id": run_id, "request_digest": request_digest_value,
            "superstep": superstep, "status": status, "next_nodes": next_nodes,
            "task_ids": task_ids, "metadata": dict(metadata), "channel_versions": versions,
        }
        connection.execute(
            """
            INSERT INTO checkpoints (
                thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id,
                run_id, request_digest, superstep, status, next_nodes,
                task_ids, metadata, channel_versions, created_at, updated_at, integrity_digest
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(thread_id, checkpoint_ns, checkpoint_id)
            DO UPDATE SET
                run_id = excluded.run_id,
                status = excluded.status,
                next_nodes = excluded.next_nodes,
                task_ids = excluded.task_ids,
                metadata = excluded.metadata,
                channel_versions = excluded.channel_versions,
                integrity_digest = excluded.integrity_digest,
                updated_at = excluded.updated_at
            """,
            (
                thread_id,
                CHECKPOINT_NAMESPACE,
                checkpoint_id,
                parent_checkpoint_id,
                run_id,
                request_digest_value,
                superstep,
                status,
                Jsonb(next_nodes, dumps=canonical_json),
                Jsonb(task_ids, dumps=canonical_json),
                Jsonb(metadata, dumps=canonical_json),
                Jsonb(versions, dumps=canonical_json),
                now,
                now,
                request_digest(descriptor),
            ),
        )

    @contextmanager
    def _connect(self) -> Iterator[psycopg.Connection]:
        """Commit on success, roll back on error, always return to the pool."""
        with self._pool.connection() as connection:
            with connection.transaction():
                yield connection

    def _lock(self, connection: psycopg.Connection, identity: Any) -> None:
        key = _lock_key([self.schema, identity])
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (key,))

    def assert_generation(self, connection: psycopg.Connection, thread_id: str,
                          digest: str, expected: int | None) -> None:
        if expected is None:
            return
        from github_ai_review.task_versions import WorkflowRevisionChanged
        self._lock(connection, ["workflow-revision", thread_id, digest])
        row = connection.execute(
            "SELECT generation FROM review_workflows WHERE thread_id = %s AND request_digest = %s",
            (thread_id, digest),
        ).fetchone()
        if row is None or row["generation"] != expected:
            raise WorkflowRevisionChanged("Workflow input revision changed; restore the controller")

    def _initialize(self) -> None:
        with self._connect() as connection:
            self._lock(connection, ["migrations"])
            connection.execute(
                sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(
                    sql.Identifier(self.schema)
                )
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS checkpoint_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """
            )
            versions = {
                row["version"]
                for row in connection.execute(
                    "SELECT version FROM checkpoint_migrations"
                )
            }
            migrations = {1: "001_postgres.sql", 2: "002_provider_recovery.sql", 3: "003_checkpoint_integrity.sql", 4: "004_input_versions.sql"}
            if versions - migrations.keys():
                raise RuntimeError(
                    "Checkpoint database schema is newer than this application"
                )
            for version, filename in migrations.items():
                if version in versions:
                    continue
                migration = (
                    files("github_ai_review")
                    .joinpath(f"migrations/{filename}")
                    .read_text(encoding="utf-8")
                )
                connection.execute(migration, prepare=False)
                if version == 2:
                    # V1 stored semantic input; freeze the identical wire body
                    # previously produced by its adapter, including metadata.
                    for row in connection.execute(
                        "SELECT * FROM side_effects WHERE provider = 'openai' AND operation = 'responses.create'"
                    ).fetchall():
                        body = dict(row["frozen_request"])
                        if isinstance(body.get("input"), dict):
                            if request_digest(body) != row["request_digest"]:
                                raise FrozenRequestMismatch(
                                    "Legacy frozen request failed SHA-256 validation"
                                )
                            body["input"] = canonical_json(body["input"])
                            body["metadata"] = {
                                "client_reference": request_digest(
                                    row["reference_key"]
                                )[:48],
                                "request_digest": row["request_digest"][:48],
                            }
                            connection.execute(
                                "UPDATE side_effects SET frozen_request = %s, request_digest = %s, reference_key = %s WHERE effect_id = %s",
                                (
                                    Jsonb(body, dumps=canonical_json),
                                    request_digest(body),
                                    body["metadata"]["client_reference"],
                                    row["effect_id"],
                                ),
                            )
                connection.execute(
                    "INSERT INTO checkpoint_migrations (version) VALUES (%s)",
                    (version,),
                )


@dataclass(frozen=True)
class SideEffectReservation:
    effect_id: str
    status: str
    response: dict[str, Any] | None
    provider_response_id: str | None
    matched_by: str
    frozen_request: dict[str, Any]
    request_digest: str
    idempotency_key: str
    reference_key: str
    business_key: str
    business_fields: dict[str, Any]
    dispatch_count: int
    retry_action: str
    provider_request_id: str | None


class SideEffectStore:
    """Local invocation journal plus inputs/evidence for provider recovery."""

    def __init__(self, checkpoint_store: CheckpointStore) -> None:
        self.checkpoint_store = checkpoint_store

    def reserve(
        self,
        *,
        provider: str,
        operation: str,
        operation_key: str,
        idempotency_key: str,
        reference_key: str,
        business_key: str,
        frozen_request: Mapping[str, Any],
        request_digest_value: str,
        thread_id: str,
        run_id: str,
        task_id: str | None,
        business_fields: Mapping[str, Any] | None = None,
        legacy_operation_key: str | None = None,
    ) -> SideEffectReservation:
        """Address one invocation; the digest checks content, never provider status."""
        frozen_json = canonical_json(frozen_request)
        if request_digest(json.loads(frozen_json)) != request_digest_value:
            raise FrozenRequestMismatch(
                "Provided digest does not match the frozen request"
            )
        now = _utc_now()
        with self.checkpoint_store._connect() as connection:
            self.checkpoint_store._lock(
                connection, ["effect", provider, operation, thread_id, operation_key]
            )
            row = connection.execute(
                """SELECT * FROM side_effects
                   WHERE provider = %s AND operation = %s AND thread_id = %s AND operation_key = %s
                   FOR UPDATE""",
                (provider, operation, thread_id, operation_key),
            ).fetchone()
            if row is None and legacy_operation_key:
                alias = connection.execute(
                    "SELECT * FROM side_effect_invocations WHERE provider = %s AND operation = %s AND thread_id = %s AND operation_key = %s",
                    (provider, operation, thread_id, operation_key),
                ).fetchone()
                if alias:
                    if alias["request_digest"] != request_digest_value:
                        raise FrozenRequestMismatch("Adopted invocation request changed")
                    row = connection.execute("SELECT * FROM side_effects WHERE effect_id = %s FOR UPDATE", (alias["effect_id"],)).fetchone()
                else:
                    row = connection.execute(
                        "SELECT * FROM side_effects WHERE provider = %s AND operation = %s AND thread_id = %s AND operation_key = %s FOR UPDATE",
                        (provider, operation, thread_id, legacy_operation_key),
                    ).fetchone()
                    if row:
                        self._snapshot(row)
                        if ({k: v for k, v in row["frozen_request"].items() if k != "metadata"}
                                != {k: v for k, v in frozen_request.items() if k != "metadata"}):
                            raise FrozenRequestMismatch("Legacy invocation cannot be adopted with a changed request")
                        connection.execute(
                            "INSERT INTO side_effect_invocations (provider, operation, thread_id, operation_key, effect_id, request_digest) VALUES (%s, %s, %s, %s, %s, %s)",
                            (provider, operation, thread_id, operation_key, row["effect_id"], request_digest_value),
                        )
                if row:
                    # All dispatches continue to use the legacy frozen wire
                    # body, including its ORIGINAL correlation metadata.
                    return self._snapshot(row, matched_by="controller_adoption")
            if row is not None:
                self._snapshot(row)
                if row["request_digest"] != request_digest_value:
                    raise FrozenRequestMismatch(
                        "The frozen request for this invocation changed"
                    )
                if row["business_fields"] and row["business_fields"] != dict(
                    business_fields or {}
                ):
                    raise FrozenRequestMismatch(
                        "Provider business query fields changed"
                    )
                row = connection.execute(
                    """UPDATE side_effects SET run_id = %s, task_id = %s,
                       attempt_count = attempt_count + 1, updated_at = %s,
                       business_fields = %s
                       WHERE effect_id = %s RETURNING *""",
                    (
                        run_id,
                        task_id,
                        now,
                        Jsonb(dict(business_fields or {})),
                        row["effect_id"],
                    ),
                ).fetchone()
                return self._snapshot(row)
            row = connection.execute(
                """INSERT INTO side_effects (
                   effect_id, provider, operation, operation_key, idempotency_key,
                   reference_key, business_key, business_fields, frozen_request,
                   request_digest, status, thread_id, run_id, task_id,
                   attempt_count, created_at, updated_at
                   ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                             'pending', %s, %s, %s, 1, %s, %s) RETURNING *""",
                (
                    uuid.uuid4().hex,
                    provider,
                    operation,
                    operation_key,
                    idempotency_key,
                    reference_key,
                    business_key,
                    Jsonb(dict(business_fields or {})),
                    Jsonb(json.loads(frozen_json), dumps=canonical_json),
                    request_digest_value,
                    thread_id,
                    run_id,
                    task_id,
                    now,
                    now,
                ),
            ).fetchone()
            return self._snapshot(row, matched_by="new")

    @staticmethod
    def _snapshot(
        row: Mapping[str, Any], matched_by: str = "operation_key"
    ) -> SideEffectReservation:
        frozen = row["frozen_request"]
        if request_digest(frozen) != row["request_digest"]:
            raise FrozenRequestMismatch(
                "Persisted frozen request failed SHA-256 validation"
            )
        return SideEffectReservation(
            effect_id=row["effect_id"],
            status=row["status"],
            response=_load_json(row["response_blob"], None),
            provider_response_id=row["provider_response_id"],
            matched_by=matched_by,
            frozen_request=frozen,
            request_digest=row["request_digest"],
            idempotency_key=row["idempotency_key"],
            reference_key=row["reference_key"],
            business_key=row["business_key"],
            business_fields=row["business_fields"],
            dispatch_count=row["dispatch_count"],
            retry_action=row["retry_action"],
            provider_request_id=row["provider_request_id"],
        )

    def load(self, effect_id: str) -> SideEffectReservation:
        with self.checkpoint_store._connect() as connection:
            row = connection.execute(
                "SELECT * FROM side_effects WHERE effect_id = %s", (effect_id,)
            ).fetchone()
            if row is None:
                raise KeyError(effect_id)
            return self._snapshot(row)

    @contextmanager
    def execution_guard(self, effect_id: str) -> Iterator[bool]:
        """Nonblocking, process-safe single flight; a crashed session releases it.

        A dedicated autocommit connection holds only a session advisory lock,
        never a DB transaction across network I/O. It does not occupy a pool
        slot needed to persist acceptance/results. A partition can still allow
        remote overlap, so this is not an external exactly-once guarantee.
        """
        lock_key = _lock_key(
            [self.checkpoint_store.schema, "effect-execution", effect_id]
        )
        with psycopg.connect(
            self.checkpoint_store._pool.conninfo,
            autocommit=True,
            connect_timeout=5,
            application_name="github_ai_review_effect_guard",
        ) as connection:
            acquired = connection.execute(
                "SELECT pg_try_advisory_lock(%s)", (lock_key,)
            ).fetchone()[0]
            try:
                yield acquired
            finally:
                if acquired and not connection.closed:
                    connection.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))

    def begin_attempt(self, effect_id: str, *, run_id: str, task_id: str | None) -> str:
        attempt_id = uuid.uuid4().hex
        with self.checkpoint_store._connect() as connection:
            connection.execute(
                """INSERT INTO side_effect_attempts (
                   attempt_id, effect_id, run_id, task_id, action, client_request_id,
                   idempotency_key, reference_key, provider_response_id, provider_request_id)
                   SELECT %s, effect_id, %s, %s, 'reconcile', %s, idempotency_key,
                          reference_key, provider_response_id, provider_request_id
                   FROM side_effects WHERE effect_id = %s""",
                (attempt_id, run_id, task_id, attempt_id, effect_id),
            )
        return attempt_id

    def prepare_dispatch(
        self,
        effect_id: str,
        attempt_id: str,
        *,
        replay: bool = False,
        possible_duplicate: bool = False,
    ) -> SideEffectReservation:
        with self.checkpoint_store._connect() as connection:
            row = connection.execute(
                "SELECT * FROM side_effects WHERE effect_id = %s FOR UPDATE",
                (effect_id,),
            ).fetchone()
            # A deliberate re-execution is NOT an idempotent replay. Rotate its
            # execution key so a provider cannot return an unusable old result.
            key = row["idempotency_key"]
            if not replay and row["dispatch_count"]:
                key = "review-" + uuid.uuid4().hex
            row = connection.execute(
                """UPDATE side_effects SET dispatch_count = dispatch_count + 1,
                   idempotency_key = %s, retry_action = 'reconcile', status = 'pending',
                   provider_response_id = CASE WHEN %s THEN provider_response_id ELSE NULL END,
                   provider_request_id = NULL, updated_at = %s
                   WHERE effect_id = %s RETURNING *""",
                (key, replay, _utc_now(), effect_id),
            ).fetchone()
            connection.execute(
                """UPDATE side_effect_attempts SET action = %s, idempotency_key = %s,
                   possible_duplicate = %s, updated_at = now() WHERE attempt_id = %s""",
                (
                    "idempotent_replay" if replay else "execute",
                    key,
                    possible_duplicate,
                    attempt_id,
                ),
            )
            return self._snapshot(row)

    def record_attempt(
        self,
        attempt_id: str,
        *,
        status: str,
        recovery_path: list[dict[str, Any]] | None = None,
        error: Mapping[str, Any] | None = None,
        provider_response_id: str | None = None,
        provider_request_id: str | None = None,
        possible_duplicate: bool = False,
    ) -> None:
        with self.checkpoint_store._connect() as connection:
            connection.execute(
                """UPDATE side_effect_attempts SET status = %s,
                   recovery_path = COALESCE(%s, recovery_path), error = %s,
                   provider_response_id = COALESCE(%s, provider_response_id),
                   provider_request_id = COALESCE(%s, provider_request_id),
                   possible_duplicate = possible_duplicate OR %s, updated_at = now()
                   WHERE attempt_id = %s""",
                (
                    status,
                    Jsonb(recovery_path) if recovery_path is not None else None,
                    Jsonb(dict(error)) if error is not None else None,
                    provider_response_id,
                    provider_request_id,
                    possible_duplicate,
                    attempt_id,
                ),
            )

    def mark_provider_accepted(
        self,
        effect_id: str,
        *,
        provider_response_id: str | None,
        provider_request_id: str | None,
    ) -> None:
        self._update(
            effect_id,
            """status = 'provider_accepted',
               provider_response_id = COALESCE(%s, provider_response_id),
               provider_request_id = COALESCE(%s, provider_request_id), error = NULL""",
            (provider_response_id, provider_request_id),
        )

    def mark_succeeded(
        self,
        effect_id: str,
        response: Mapping[str, Any],
        *,
        provider_response_id: str | None = None,
        provider_request_id: str | None = None,
    ) -> None:
        self._update(
            effect_id,
            """status = 'succeeded', response_blob = %s,
               provider_response_id = COALESCE(%s, provider_response_id),
               provider_request_id = COALESCE(%s, provider_request_id), error = NULL""",
            (
                canonical_json(response).encode("utf-8"),
                provider_response_id,
                provider_request_id,
            ),
        )

    def mark_unknown(self, effect_id: str, error: Mapping[str, Any]) -> None:
        self._update(effect_id, "status = 'unknown', error = %s", (Jsonb(error),))

    def mark_retry(
        self, effect_id: str, error: Mapping[str, Any], *, action: str
    ) -> None:
        self._update(
            effect_id,
            "status = 'unknown', error = %s, retry_action = %s",
            (Jsonb(error), action),
        )

    def _update(
        self, effect_id: str, assignments: str, values: tuple[Any, ...]
    ) -> None:
        with self.checkpoint_store._connect() as connection:
            connection.execute(
                f"UPDATE side_effects SET {assignments}, updated_at = %s WHERE effect_id = %s AND status <> 'succeeded'",  # noqa: S608 - internal SQL only
                (*values, _utc_now(), effect_id),
            )


@dataclass
class CheckpointRun:
    """Run-scoped convenience wrapper used by orchestration controllers."""

    store: CheckpointStore
    thread_id: str
    run_id: str
    frozen_request: Mapping[str, Any]
    resume: bool = True
    request_digest: str = field(init=False)
    recovery: dict[str, Any] | None = field(init=False, default=None)
    _checkpoint_id: str | None = field(init=False, default=None)
    _expected_head_id: str | None = field(init=False, default=None)
    _write_sources: list[str] = field(init=False, default_factory=list)
    versions: Any = field(init=False, default=None)

    def __post_init__(self) -> None:
        self.request_digest = request_digest(self.frozen_request)

    def enable_input_versions(self) -> None:
        from github_ai_review.task_versions import TaskVersions
        self.versions = TaskVersions(self)

    def restore_state(self) -> dict[str, Any] | None:
        if not self.resume:
            return None
        latest = self.store.load_latest(
            thread_id=self.thread_id, request_digest_value=self.request_digest
        )
        if latest is None:
            return None
        self.recovery = latest["recovery"]
        if "source_update" in latest["metadata"]:
            self.recovery["source_update"] = latest["metadata"]["source_update"]
            self.recovery["input_generation"] = latest["metadata"].get("input_generation")
        self._checkpoint_id = latest["checkpoint_id"]
        self._expected_head_id = self.recovery["requested_checkpoint_id"]
        self._write_sources = [self._expected_head_id] if self.recovery["fallback"] else []
        if self.versions:
            self.versions.validate_restore(latest)
        return dict(latest["state"])

    def start_step(
        self,
        *,
        state: Mapping[str, Any],
        step_key: str,
        next_nodes: list[str],
        task_ids: list[str] | None = None,
        replay_policy: ReplayPolicy | None = None,
    ) -> str:
        checkpoint_id = self.store.start_checkpoint(
            thread_id=self.thread_id,
            run_id=self.run_id,
            request_digest_value=self.request_digest,
            state=state,
            step_key=step_key,
            next_nodes=next_nodes,
            task_ids=list(task_ids or []),
            metadata={
                "frozen_request": dict(self.frozen_request),
                "recovery_write_sources": list(self._write_sources),
                **({"input_generation": self.versions.generation} if self.versions else {}),
                **({"recovery": self.recovery} if self.recovery else {}),
            },
            replay_policy=replay_policy,
            parent_checkpoint_id=self._checkpoint_id,
            expected_head_id=self._expected_head_id,
            expected_generation=self.versions.generation if self.versions else None,
        )
        self._checkpoint_id = checkpoint_id
        self._expected_head_id = checkpoint_id
        return checkpoint_id

    def complete_step(
        self,
        checkpoint_id: str,
        *,
        state: Mapping[str, Any],
        next_nodes: list[str],
    ) -> None:
        self.store.complete_checkpoint(
            thread_id=self.thread_id,
            run_id=self.run_id,
            checkpoint_id=checkpoint_id,
            request_digest_value=self.request_digest,
            state=state,
            next_nodes=next_nodes,
            expected_generation=self.versions.generation if self.versions else None,
        )

    def recovered_envelopes(
        self, channel: str, tasks: list[Any]
    ) -> dict[str, dict[str, Any]]:
        if not self.resume:
            return {}
        return self.store.load_successful_writes(
            thread_id=self.thread_id,
            request_digest_value=self.request_digest,
            channel=channel,
            tasks=tasks,
            checkpoint_id=self._checkpoint_id,
            additional_checkpoint_ids=self._write_sources,
        )

    def write_envelope(
        self,
        checkpoint_id: str,
        *,
        channel: str,
        task_path: str,
        envelope: Mapping[str, Any],
    ) -> None:
        self.store.put_write(
            thread_id=self.thread_id,
            run_id=self.run_id,
            checkpoint_id=checkpoint_id,
            request_digest_value=self.request_digest,
            task_id=str(envelope.get("task_id") or ""),
            task_path=task_path,
            channel=channel,
            value=envelope,
            expected_generation=self.versions.generation if self.versions else None,
        )


_CHECKPOINT_DESCRIPTOR_FIELDS = (
    "thread_id", "checkpoint_ns", "checkpoint_id", "parent_checkpoint_id", "run_id",
    "request_digest", "superstep", "status", "next_nodes", "task_ids", "metadata", "channel_versions",
)


def _strict_checkpoint_json(value: Any, checkpoint_id: str, field_name: str) -> Any:
    def reject_constant(token: str) -> None:
        raise ValueError(f"Non-finite JSON value: {token}")

    try:
        if isinstance(value, (dict, list)):
            # JSONB is already decoded by psycopg; canonicalization still rejects NaN.
            canonical_json(value)
            return value
        if isinstance(value, (bytes, memoryview)):
            value = bytes(value).decode("utf-8")
        return json.loads(value, parse_constant=reject_constant)
    except (TypeError, ValueError, UnicodeError) as exc:
        raise CheckpointIntegrityError(checkpoint_id, f"Invalid JSON in {field_name}") from exc


def _checkpoint_header(row: Mapping[str, Any]) -> dict[str, Any]:
    """Validate structural metadata before trusting either state pointers or ancestry."""
    checkpoint_id = str(row["checkpoint_id"])
    header = {key: row[key] for key in _CHECKPOINT_DESCRIPTOR_FIELDS}
    for key, expected in (("next_nodes", list), ("task_ids", list),
                          ("metadata", dict), ("channel_versions", dict)):
        header[key] = _strict_checkpoint_json(row[key], checkpoint_id, key)
        if not isinstance(header[key], expected):
            raise CheckpointIntegrityError(checkpoint_id, f"Invalid {key} structure")
    if (any(not isinstance(item, str) for key in ("next_nodes", "task_ids") for item in header[key])
            or any(not isinstance(key, str) or not isinstance(value, str)
                   for key, value in header["channel_versions"].items())
            or header["status"] not in {"in_progress", "completed"}):
        raise CheckpointIntegrityError(checkpoint_id, "Invalid checkpoint descriptor")
    digest = row.get("integrity_digest")
    checkpoint_format = header["metadata"].get("checkpoint_format")
    if checkpoint_format is not None and (checkpoint_format != 3 or digest is None):
        raise CheckpointIntegrityError(checkpoint_id, "Missing descriptor digest or unsupported checkpoint format")
    if digest is not None and request_digest(header) != digest:
        raise CheckpointIntegrityError(checkpoint_id, "Checkpoint metadata SHA-256 mismatch; parent/replay policy cannot be trusted")
    policy = header["metadata"].get("replay_policy")
    if policy is not None:
        if (not isinstance(policy, dict) or policy.get("version") != 1
                or policy.get("mode") not in {"safe", "blocked"}
                or not isinstance(policy.get("reason"), str)
                or not isinstance(policy.get("input_digests"), dict)
                or any(not isinstance(key, str) or not isinstance(value, str)
                       or not re.fullmatch(r"[0-9a-f]{64}", value)
                       for key, value in policy["input_digests"].items())):
            raise CheckpointIntegrityError(checkpoint_id, "Invalid replay contract")
    sources = header["metadata"].get("recovery_write_sources", [])
    if not isinstance(sources, list) or any(not isinstance(item, str) for item in sources):
        raise CheckpointIntegrityError(checkpoint_id, "Invalid recovery write sources")
    return header


def _load_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, (bytes, memoryview)):
        value = bytes(value).decode("utf-8")
    try:
        return json.loads(value)
    except (TypeError, ValueError, UnicodeDecodeError):
        return default


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, set):
        return sorted(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _lock_key(identity: Any) -> int:
    return int.from_bytes(
        hashlib.sha256(canonical_json(identity).encode("utf-8")).digest()[:8],
        "big",
        signed=True,
    )
