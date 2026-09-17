"""Corruption recovery tests use real PostgreSQL and isolated disposable schemas."""

import hashlib
import json
import os
import subprocess
import sys
from importlib.resources import files

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from github_ai_review.persistence import CheckpointIntegrityError, CheckpointRecoveryError, CheckpointRun, CheckpointStore, ReplayPolicy, SideEffectStore, UnsafeCheckpointReplay, _CHECKPOINT_DESCRIPTOR_FIELDS, canonical_json, request_digest
from github_ai_review.thread_pool import ThreadPoolTask, run_thread_pool_tasks


FROZEN = {"clock": "2026-09-16T12:00:00Z", "revision": "commit-fixed"}


def make_run(store, name="first"):
    return CheckpointRun(store, "recovery-thread", name, {"job": "fixed"})


def boundary(run, result, *, policy=None, complete=True, state=None):
    state = state or {"frozen": FROZEN, "artifacts": {"value": result}}
    checkpoint_id = run.start_step(
        state=state, step_key="pure-compute", next_nodes=["compute"], task_ids=["done", "pending"],
        replay_policy=policy or ReplayPolicy.safe("Pure computation over frozen inputs", frozen_channels={"frozen": FROZEN}),
    )
    if complete:
        run.complete_step(checkpoint_id, state=state, next_nodes=["compute"])
    return checkpoint_id


def damage_blob(store, checkpoint_id, *, kind="missing", channel="artifacts"):
    with store._connect() as connection:
        version = connection.execute("SELECT channel_versions FROM checkpoints WHERE checkpoint_id = %s", (checkpoint_id,)).fetchone()["channel_versions"][channel]
        if kind == "missing":
            connection.execute("DELETE FROM checkpoint_blobs WHERE channel = %s AND version = %s", (channel, version))
        elif kind == "type":
            connection.execute("UPDATE checkpoint_blobs SET type = 'unsupported' WHERE channel = %s AND version = %s", (channel, version))
        else:
            content = {"changed": b'{"value":"changed"}', "invalid-json": b'{', "invalid-utf8": b'\xff'}[kind]
            connection.execute("UPDATE checkpoint_blobs SET blob = %s WHERE channel = %s AND version = %s", (content, channel, version))


def resign_header(connection, checkpoint_id):
    """Test-only: create structurally invalid but correctly hashed descriptors."""
    row = connection.execute("SELECT * FROM checkpoints WHERE checkpoint_id = %s", (checkpoint_id,)).fetchone()
    digest = request_digest({key: row[key] for key in _CHECKPOINT_DESCRIPTOR_FIELDS})
    connection.execute("UPDATE checkpoints SET integrity_digest = %s WHERE checkpoint_id = %s", (digest, checkpoint_id))


@pytest.mark.parametrize("kind", ["missing", "changed", "invalid-json", "invalid-utf8", "type"])
def test_corrupt_blob_restores_whole_parent_not_a_mix(postgres_store, kind):
    run = make_run(postgres_store)
    parent = boundary(run, "parent")
    head = boundary(run, "head")
    damage_blob(postgres_store, head, kind=kind)
    restored = make_run(postgres_store, "resume")
    assert restored.restore_state() == {"frozen": FROZEN, "artifacts": {"value": "parent"}}
    assert restored.recovery["requested_checkpoint_id"] == head
    assert restored.recovery["restored_checkpoint_id"] == parent
    assert restored.recovery["fallback"] is True
    assert len(restored.recovery["skipped_checkpoints"]) == 1


def test_multiple_corrupt_ancestors_and_inflight_step_are_skipped(postgres_store):
    run = make_run(postgres_store)
    parent = boundary(run, "parent")
    middle = boundary(run, "middle")
    inflight = boundary(run, "inflight", complete=False)
    head = boundary(run, "head")
    damage_blob(postgres_store, middle)
    damage_blob(postgres_store, head)
    restored = make_run(postgres_store, "resume")
    assert restored.restore_state()["artifacts"]["value"] == "parent"
    assert restored.recovery["restored_checkpoint_id"] == parent
    assert [item["checkpoint_id"] for item in restored.recovery["skipped_checkpoints"]] == [head, inflight, middle]


def test_intact_inflight_checkpoint_does_not_require_rollback_permission(postgres_store):
    run = make_run(postgres_store)
    head = boundary(run, "inflight", complete=False, policy=ReplayPolicy())
    restored = make_run(postgres_store, "resume")
    assert restored.restore_state()["artifacts"]["value"] == "inflight"
    assert restored.recovery["restored_checkpoint_id"] == head
    assert restored.recovery["fallback"] is False


def test_unsafe_replay_stops_instead_of_silently_restarting(postgres_store):
    reason = "Uses a fresh wall-clock timestamp"
    run = make_run(postgres_store)
    boundary(run, "parent")
    head = boundary(run, "head", policy=ReplayPolicy(reason=reason))
    damage_blob(postgres_store, head)
    with pytest.raises(UnsafeCheckpointReplay, match=reason):
        make_run(postgres_store, "resume").restore_state()


def test_unsafe_intermediate_step_cannot_be_bypassed(postgres_store):
    run = make_run(postgres_store)
    boundary(run, "parent")
    middle = boundary(run, "middle", policy=ReplayPolicy(reason="Cannot recreate the original timestamp"))
    head = boundary(run, "head")
    damage_blob(postgres_store, middle)
    damage_blob(postgres_store, head)
    with pytest.raises(UnsafeCheckpointReplay, match="original timestamp"):
        make_run(postgres_store, "resume").restore_state()


@pytest.mark.parametrize("missing", [False, True])
def test_frozen_input_must_exist_and_match_at_rollback_target(postgres_store, missing):
    run = make_run(postgres_store)
    state = {"artifacts": {"value": "parent"}}
    if not missing:
        state["frozen"] = {**FROZEN, "clock": "different"}
    boundary(run, "parent", state=state)
    head = boundary(run, "head")
    damage_blob(postgres_store, head)
    with pytest.raises(UnsafeCheckpointReplay, match="Frozen replay input"):
        make_run(postgres_store, "resume").restore_state()


def test_no_complete_ancestor_is_an_error_not_a_new_run(postgres_store):
    run = make_run(postgres_store)
    head = boundary(run, "head")
    damage_blob(postgres_store, head)
    with pytest.raises(CheckpointRecoveryError, match="No complete compatible ancestor"):
        make_run(postgres_store, "resume").restore_state()


@pytest.mark.parametrize("field,value", [
    ("channel_versions", {}), ("channel_versions", []), ("next_nodes", []),
    ("task_ids", []), ("metadata", {}),
])
def test_bad_metadata_never_silently_becomes_an_empty_state(postgres_store, field, value):
    run = make_run(postgres_store)
    boundary(run, "parent")
    head = boundary(run, "head")
    with postgres_store._connect() as connection:
        connection.execute(sql.SQL("UPDATE checkpoints SET {} = %s WHERE checkpoint_id = %s").format(sql.Identifier(field)), (Jsonb(value), head))
    with pytest.raises(CheckpointIntegrityError):
        make_run(postgres_store, "resume").restore_state()


@pytest.mark.parametrize("parent_kind", ["missing", "cycle", "other-workflow", "other-thread"])
def test_fallback_does_not_follow_invalid_or_incompatible_parents(postgres_store, parent_kind):
    run = make_run(postgres_store)
    boundary(run, "parent")
    head = boundary(run, "head")
    if parent_kind == "other-workflow":
        other = CheckpointRun(postgres_store, "recovery-thread", "other", {"job": "different"})
        parent_id = boundary(other, "other")
    elif parent_kind == "other-thread":
        other = CheckpointRun(postgres_store, "other-thread", "other", {"job": "fixed"})
        parent_id = boundary(other, "other")
    else:
        parent_id = head if parent_kind == "cycle" else "nonexistent"
    with postgres_store._connect() as connection:
        connection.execute("UPDATE checkpoints SET parent_checkpoint_id = %s WHERE checkpoint_id = %s", (parent_id, head))
        resign_header(connection, head)
    damage_blob(postgres_store, head)
    with pytest.raises(CheckpointIntegrityError, match="parent"):
        make_run(postgres_store, "resume").restore_state()


def test_fallback_uses_parent_chain_not_an_unrelated_newer_sibling(postgres_store):
    run = make_run(postgres_store)
    parent = boundary(run, "parent")
    sibling = boundary(run, "sibling")
    head = postgres_store.start_checkpoint(
        thread_id=run.thread_id, run_id="branch", request_digest_value=run.request_digest,
        state={"frozen": FROZEN, "artifacts": {"value": "head"}}, step_key="compute",
        next_nodes=["compute"], task_ids=[], parent_checkpoint_id=parent,
        replay_policy=ReplayPolicy.safe("Pure computation", frozen_channels={"frozen": FROZEN}),
    )
    damage_blob(postgres_store, head)
    resumed = make_run(postgres_store, "resume")
    assert resumed.restore_state()["artifacts"]["value"] == "parent"
    assert resumed.recovery["restored_checkpoint_id"] != sibling


def write_success(run, checkpoint_id, task_id="done"):
    run.write_envelope(checkpoint_id, channel="chunk_review", task_path="pr/chunks", envelope={
        "task_id": task_id, "status": "success", "metadata": {"input_digest": "frozen"},
        "result": {"review": "saved"},
    })


def test_rollback_and_second_restart_preserve_writes_and_side_effects(postgres_store):
    run = make_run(postgres_store)
    parent = boundary(run, "parent")
    head = boundary(run, "head")
    write_success(run, head)
    ledger = SideEffectStore(postgres_store)
    body = {"timestamp": FROZEN["clock"]}
    effect = ledger.reserve(
        provider="fake", operation="review", operation_key="unchanged-invocation",
        idempotency_key="idem", reference_key="ref", business_key="business",
        frozen_request=body, request_digest_value=request_digest(body),
        thread_id=run.thread_id, run_id=run.run_id, task_id="done",
    )
    ledger.mark_succeeded(effect.effect_id, {"review": "saved"})
    damage_blob(postgres_store, head)
    resumed = make_run(postgres_store, "resume")
    restored = resumed.restore_state()
    branch = boundary(resumed, "parent", complete=False, state=restored)
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT parent_checkpoint_id FROM checkpoints WHERE checkpoint_id = %s", (branch,)).fetchone()["parent_checkpoint_id"] == parent
        assert connection.execute("SELECT count(*) AS n FROM checkpoint_writes").fetchone()["n"] == 1
    # Simulate losing all controller memory immediately after creating the branch.
    second = make_run(postgres_store, "second-resume")
    second.restore_state()
    executed = []
    tasks = [ThreadPoolTask(name, lambda name=name: executed.append(name), {"input_digest": "frozen"}) for name in ("done", "pending")]
    result = run_thread_pool_tasks(
        tasks=tasks, task_group="chunk_review", max_workers=2, max_retries=0,
        max_failed_tasks=0, retry_base_seconds=0,
        recovered_envelopes=second.recovered_envelopes("chunk_review", tasks),
    )
    assert result["success_count"] == 2
    assert executed == ["pending"]
    recovered_effect = ledger.load(effect.effect_id)
    assert recovered_effect.response == {"review": "saved"}
    assert recovered_effect.frozen_request == body
    assert recovered_effect.idempotency_key == "idem"


def test_writes_from_unrelated_siblings_are_not_reused(postgres_store):
    run = make_run(postgres_store)
    parent = boundary(run, "parent")
    sibling = boundary(run, "sibling")
    write_success(run, sibling, "sibling-task")
    head = postgres_store.start_checkpoint(
        thread_id=run.thread_id, run_id="branch", request_digest_value=run.request_digest,
        state={"frozen": FROZEN, "artifacts": {}}, step_key="compute", next_nodes=[], task_ids=[],
        parent_checkpoint_id=parent, replay_policy=ReplayPolicy.safe("Pure computation"),
    )
    resumed = make_run(postgres_store, "resume")
    # Direct write recovery before restore must also exclude unrelated branches.
    assert resumed.recovered_envelopes("chunk_review", [ThreadPoolTask("sibling-task", lambda: None, {"input_digest": "frozen"})]) == {}
    resumed.restore_state()
    assert resumed.recovered_envelopes("chunk_review", [ThreadPoolTask("sibling-task", lambda: None, {"input_digest": "frozen"})]) == {}
    assert resumed.recovery["restored_checkpoint_id"] == head


def test_corrupt_accepted_write_is_not_silently_discarded_or_reexecuted(postgres_store):
    run = make_run(postgres_store)
    head = boundary(run, "head")
    write_success(run, head)
    with postgres_store._connect() as connection:
        connection.execute("UPDATE checkpoint_writes SET blob = %s WHERE task_id = 'done'", (b'{"task_id":"done","status":"success","result":"tampered"}',))
    with pytest.raises(CheckpointIntegrityError, match="Corrupt accepted write"):
        run.recovered_envelopes("chunk_review", [ThreadPoolTask("done", lambda: None)])


def test_changed_head_cannot_be_overwritten_by_a_stale_recovery(postgres_store):
    run = make_run(postgres_store)
    boundary(run, "parent")
    resumed = make_run(postgres_store, "resume")
    resumed.restore_state()
    boundary(run, "concurrent")
    with pytest.raises(CheckpointRecoveryError, match="head changed"):
        boundary(resumed, "stale")


def test_v2_checkpoints_remain_readable_but_unknown_rollback_is_blocked(postgres_url, postgres_schema):
    with psycopg.connect(postgres_url) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(postgres_schema)))
        connection.execute(sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(postgres_schema)))
        connection.execute("CREATE TABLE checkpoint_migrations (version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        for version, filename in ((1, "001_postgres.sql"), (2, "002_provider_recovery.sql")):
            connection.execute(files("github_ai_review").joinpath(f"migrations/{filename}").read_text(), prepare=False)
            connection.execute("INSERT INTO checkpoint_migrations (version) VALUES (%s)", (version,))
        digest = request_digest({"job": "fixed"})
        blob = canonical_json({"value": "legacy"}).encode()
        version = f"{digest}:{0:020d}:{hashlib.sha256(blob).hexdigest()}"
        connection.execute("INSERT INTO checkpoint_blobs VALUES ('recovery-thread', 'github_ai_review', 'artifacts', %s, 'json', %s, 'old-run', %s, 0, now())", (version, blob, digest))
        connection.execute("""INSERT INTO checkpoints VALUES (
            'recovery-thread', 'github_ai_review', 'legacy', NULL, 'old-run', %s,
            0, 'completed', '[]', '[]', '{}', %s, now(), now())""", (digest, Jsonb({"artifacts": version})))
    with CheckpointStore(postgres_url, schema=postgres_schema) as store:
        assert make_run(store).restore_state() == {"artifacts": {"value": "legacy"}}
        damage_blob(store, "legacy")
        with pytest.raises(UnsafeCheckpointReplay, match="legacy"):
            make_run(store).restore_state()


def test_fresh_process_recovers_from_corrupt_head(postgres_store, postgres_url):
    run = make_run(postgres_store)
    parent = boundary(run, "parent")
    head = boundary(run, "head")
    write_success(run, head)
    damage_blob(postgres_store, head)
    script = """
import json, os
from github_ai_review.persistence import CheckpointStore, CheckpointRun
from github_ai_review.thread_pool import ThreadPoolTask
with CheckpointStore(os.environ['TEST_CHECKPOINT_DATABASE_URL'], schema=os.environ['TEST_CHECKPOINT_SCHEMA']) as store:
    run = CheckpointRun(store, 'recovery-thread', 'fresh-process', {'job':'fixed'})
    state = run.restore_state()
    writes = run.recovered_envelopes('chunk_review', [ThreadPoolTask('done', lambda: None, {'input_digest':'frozen'})])
    print(json.dumps({'state':state, 'checkpoint':run.recovery['restored_checkpoint_id'], 'writes':list(writes)}))
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=15, check=True,
        env={**os.environ, "TEST_CHECKPOINT_DATABASE_URL": postgres_url, "TEST_CHECKPOINT_SCHEMA": postgres_store.schema, "PYTHONPATH": os.pathsep.join(sys.path)})
    assert json.loads(result.stdout) == {"state": {"frozen": FROZEN, "artifacts": {"value": "parent"}}, "checkpoint": parent, "writes": ["done"]}


def test_missing_new_descriptor_digest_cannot_downgrade_to_legacy(postgres_store):
    run = make_run(postgres_store)
    head = boundary(run, "head")
    with postgres_store._connect() as connection:
        connection.execute("UPDATE checkpoints SET integrity_digest = NULL WHERE checkpoint_id = %s", (head,))
    with pytest.raises(CheckpointIntegrityError, match="Missing descriptor digest"):
        make_run(postgres_store, "resume").restore_state()


def test_partial_or_changed_task_writes_are_not_terminal_recovery_successes(postgres_store):
    run = make_run(postgres_store)
    parent = boundary(run, "parent")
    head = boundary(run, "head")
    run.write_envelope(head, channel="pr_review", task_path="pr", envelope={
        "task_id": "partial", "status": "success", "metadata": {"input_digest": "frozen"},
        "result": {"failed_chunk_reviews": [{"task_id": "failed-chunk"}]},
    })
    write_success(run, head, "changed")
    damage_blob(postgres_store, head)
    resumed = make_run(postgres_store, "resume")
    resumed.restore_state()
    assert resumed.recovery["restored_checkpoint_id"] == parent
    assert resumed.recovered_envelopes("pr_review", [ThreadPoolTask("partial", lambda: None, {"input_digest": "frozen"})]) == {}
    assert resumed.recovered_envelopes("chunk_review", [ThreadPoolTask("changed", lambda: None, {"input_digest": "new-revision"})]) == {}
