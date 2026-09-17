import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from github_ai_review.persistence import CheckpointRun, CheckpointStore
from github_ai_review.thread_pool import ThreadPoolTask


def test_checkpoint_tables_store_global_channels_and_intermediate_writes(
    postgres_store,
) -> None:
    store = postgres_store
    checkpoint_run = CheckpointRun(
        store=store,
        thread_id="thread-1",
        run_id="run-1",
        frozen_request={"repo": "owner/repo", "window": "2025-03"},
    )
    state = {"input": {"run_id": "run-1"}, "artifacts": {}}
    checkpoint_id = checkpoint_run.start_step(
        state=state,
        step_key="pr_review",
        next_nodes=["pr_review"],
        task_ids=["pr-1", "pr-2"],
    )
    success = {
        "task_group": "pr_review",
        "task_id": "pr-1",
        "status": "success",
        "attempts": 1,
        "metadata": {"input_digest": "digest-1"},
        "result": {"pr": 1},
        "error": None,
    }
    failure = {
        "task_group": "pr_review",
        "task_id": "pr-2",
        "status": "failed",
        "attempts": 1,
        "metadata": {"input_digest": "digest-2"},
        "result": None,
        "error": {"type": "exception"},
    }
    checkpoint_run.write_envelope(
        checkpoint_id, channel="pr_review", task_path="user/pr_review", envelope=success
    )
    checkpoint_run.write_envelope(
        checkpoint_id, channel="pr_review", task_path="user/pr_review", envelope=failure
    )
    final_state = {
        "input": {"run_id": "run-1"},
        "artifacts": {"pr_reviews": [{"pr": 1}]},
    }
    checkpoint_run.complete_step(
        checkpoint_id, state=final_state, next_nodes=["aggregate"]
    )

    latest = store.load_latest(
        thread_id="thread-1", request_digest_value=checkpoint_run.request_digest
    )

    assert latest is not None
    assert latest["status"] == "completed"
    assert latest["next_nodes"] == ["aggregate"]
    assert latest["state"] == final_state
    assert set(latest["channel_versions"]) == {"input", "artifacts"}

    tasks = [
        ThreadPoolTask(
            task_id="pr-1", fn=lambda: None, metadata={"input_digest": "digest-1"}
        ),
        ThreadPoolTask(
            task_id="pr-2", fn=lambda: None, metadata={"input_digest": "digest-2"}
        ),
    ]
    recovered = checkpoint_run.recovered_envelopes("pr_review", tasks)
    assert list(recovered) == ["pr-1"]
    assert recovered["pr-1"]["result"] == {"pr": 1}

    with store._connect() as connection:
        tables = {
            row["table_name"]
            for row in connection.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = %s",
                (store.schema,),
            )
        }
        assert {
            "checkpoints",
            "checkpoint_blobs",
            "checkpoint_writes",
            "side_effects",
        } <= tables
        assert connection.execute(
            "SELECT run_id, thread_id FROM checkpoint_blobs LIMIT 1"
        ).fetchone() == {"run_id": "run-1", "thread_id": "thread-1"}
        assert (
            connection.execute(
                "SELECT COUNT(*) AS count FROM checkpoint_writes"
            ).fetchone()["count"]
            == 2
        )


def test_checkpoint_restore_requires_same_frozen_workflow_digest(
    postgres_store,
) -> None:
    store = postgres_store
    first = CheckpointRun(store, "thread", "run-1", {"model": "a"})
    checkpoint_id = first.start_step(
        state={"input": {"model": "a"}}, step_key="input", next_nodes=[]
    )
    first.complete_step(checkpoint_id, state={"input": {"model": "a"}}, next_nodes=[])

    changed = CheckpointRun(store, "thread", "run-2", {"model": "b"})

    assert changed.restore_state() is None


def test_concurrent_initialization_applies_migration_once(
    postgres_url, postgres_schema
):
    barrier = Barrier(4)

    def initialize(_):
        barrier.wait(timeout=5)
        with CheckpointStore(postgres_url, schema=postgres_schema) as store:
            with store._connect() as connection:
                return connection.execute(
                    "SELECT version FROM checkpoint_migrations ORDER BY version"
                ).fetchall()

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(initialize, range(4)))
    assert results == [[{"version": 1}, {"version": 2}, {"version": 3}, {"version": 4}]] * 4


def test_concurrent_supersteps_form_one_parent_chain(postgres_store):
    barrier = Barrier(8)

    def start(index):
        barrier.wait(timeout=5)
        run = CheckpointRun(postgres_store, "same-thread", f"run-{index}", {"job": 1})
        return run.start_step(
            state={"input": index}, step_key="fanout", next_nodes=["fanout"]
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        checkpoint_ids = list(executor.map(start, range(8)))

    with postgres_store._connect() as connection:
        rows = connection.execute(
            "SELECT checkpoint_id, parent_checkpoint_id, superstep FROM checkpoints ORDER BY superstep"
        ).fetchall()
    assert {row["checkpoint_id"] for row in rows} == set(checkpoint_ids)
    assert [row["superstep"] for row in rows] == list(range(8))
    assert rows[0]["parent_checkpoint_id"] is None
    for previous, current in zip(rows, rows[1:]):
        assert current["parent_checkpoint_id"] == previous["checkpoint_id"]


def test_distinct_threads_can_write_while_another_thread_lock_is_held(postgres_store):
    run = CheckpointRun(postgres_store, "free-thread", "run", {"job": 1})
    with ThreadPoolExecutor(max_workers=1) as executor:
        with postgres_store._connect() as connection:
            postgres_store._lock(
                connection,
                ["checkpoint", "locked-thread", "github_ai_review", run.request_digest],
            )
            connection.execute(
                "INSERT INTO checkpoint_migrations (version) VALUES (99)"
            )
            future = executor.submit(
                run.start_step, state={"input": {}}, step_key="input", next_nodes=[]
            )
            assert future.result(timeout=5)


def test_checkpoint_transaction_rolls_back_blobs_on_serialization_failure(
    postgres_store,
):
    run = CheckpointRun(postgres_store, "thread", "run", {"job": 1})
    with pytest.raises(TypeError):
        run.start_step(
            state={"valid": {"value": 1}, "invalid": object()},
            step_key="test",
            next_nodes=[],
        )
    with postgres_store._connect() as connection:
        assert (
            connection.execute("SELECT count(*) AS n FROM checkpoints").fetchone()["n"]
            == 0
        )
        assert (
            connection.execute("SELECT count(*) AS n FROM checkpoint_blobs").fetchone()[
                "n"
            ]
            == 0
        )


def test_postgres_types_and_connection_endpoint_exclude_credentials(postgres_store):
    with postgres_store._connect() as connection:
        rows = connection.execute(
            "SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = %s",
            (postgres_store.schema,),
        ).fetchall()
    types = {(row["table_name"], row["column_name"]): row["data_type"] for row in rows}
    assert types["checkpoints", "metadata"] == "jsonb"
    assert types["checkpoints", "channel_versions"] == "jsonb"
    assert types["checkpoint_blobs", "blob"] == "bytea"
    assert types["checkpoint_writes", "blob"] == "bytea"
    assert types["side_effects", "frozen_request"] == "jsonb"
    assert set(postgres_store.endpoint) == {"host", "port", "database", "schema"}


def test_fresh_process_recovers_unfinished_superstep(postgres_store, postgres_url):
    run = CheckpointRun(postgres_store, "thread", "run-before-crash", {"job": 1})
    checkpoint_id = run.start_step(
        state={"artifacts": {}},
        step_key="fanout",
        next_nodes=["fanout"],
        task_ids=["done", "missing"],
    )
    run.write_envelope(
        checkpoint_id,
        channel="chunk_review",
        task_path="pr/chunks",
        envelope={
            "task_id": "done",
            "status": "success",
            "metadata": {"input_digest": "frozen"},
            "result": {"review": "durable"},
        },
    )
    script = """
import json, os
from github_ai_review.persistence import CheckpointStore, CheckpointRun
from github_ai_review.thread_pool import ThreadPoolTask, run_thread_pool_tasks
with CheckpointStore(os.environ['TEST_CHECKPOINT_DATABASE_URL'], schema=os.environ['TEST_CHECKPOINT_SCHEMA']) as store:
    run = CheckpointRun(store, 'thread', 'run-after-crash', {'job': 1})
    executed = []
    tasks = [
        ThreadPoolTask('done', lambda: executed.append('done'), {'input_digest': 'frozen'}),
        ThreadPoolTask('missing', lambda: executed.append('missing') or {'review': 'new'}, {'input_digest': 'other'}),
    ]
    result = run_thread_pool_tasks(
        tasks=tasks, task_group='chunk_review', max_workers=2, max_retries=0,
        max_failed_tasks=0, retry_base_seconds=0,
        recovered_envelopes=run.recovered_envelopes('chunk_review', tasks),
    )
    print(json.dumps({'state': run.restore_state(), 'executed': executed, 'success_count': result['success_count']}))
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={
            **os.environ,
            "TEST_CHECKPOINT_DATABASE_URL": postgres_url,
            "TEST_CHECKPOINT_SCHEMA": postgres_store.schema,
            "PYTHONPATH": os.pathsep.join(sys.path),
        },
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert json.loads(result.stdout) == {
        "state": {"artifacts": {}},
        "executed": ["missing"],
        "success_count": 2,
    }
