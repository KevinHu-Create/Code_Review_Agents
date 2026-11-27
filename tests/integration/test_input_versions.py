"""Deterministic fault injection against real PostgreSQL, no paid LLM calls."""
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

from github_ai_review.openai_client import OpenAIReviewClient
from github_ai_review.persistence import (
    CheckpointIntegrityError, CheckpointRun, FrozenRequestMismatch, ReplayPolicy,
    SideEffectStore,
    UnsafeCheckpointReplay,
)
from github_ai_review.task_versions import CURRENT_INVOCATION, WorkflowRevisionChanged
from github_ai_review.provider_transport import ProviderGate
from tests.support.provider_fakes import RawResponses


def run(store):
    result = CheckpointRun(store, "version-test", "attempt", {"repo": "fixture"})
    result.enable_input_versions()
    result.restore_state()
    return result


def boundary(controller, state=None, step="export"):
    state = state if state is not None else {"artifacts": {}, "execution": {}, "report": {"final": {"ok": True}}}
    checkpoint = controller.start_step(state=state, step_key=step, next_nodes=[], replay_policy=ReplayPolicy.safe("test"))
    controller.complete_step(checkpoint, state=state, next_nodes=[])
    return checkpoint, state


def lose_input(store, task="source:files"):
    with store._connect() as connection:
        connection.execute("UPDATE review_task_versions SET input_blob = NULL WHERE task_id = %s", (task,))


def change_source(controller, value):
    lose_input(controller.store)
    with pytest.raises(WorkflowRevisionChanged, match="committed"):
        controller.versions.source("source:files", lambda: value)
    return run(controller.store)


def fail():
    pytest.fail("Unexpected external execution")


@pytest.mark.parametrize("value", [[], {}, {"files": ["old"]}])
def test_complete_input_is_never_refetched(postgres_store, value):
    controller = run(postgres_store)
    assert controller.versions.source("source:files", lambda: value) == value
    assert run(postgres_store).versions.source("source:files", fail) == value


@pytest.mark.parametrize("repair_from_checkpoint", [True, False])
def test_identical_repair_preserves_task_revision_and_cached_result(postgres_store, repair_from_checkpoint):
    controller = run(postgres_store)
    versions = controller.versions
    versions.source("source:files", lambda: ["old"])
    deps = versions.sources(["source:files"])
    assert versions.call("chunk", {"request": "old"}, deps, None, lambda frozen: {"ok": True}) == {"ok": True}
    lose_input(postgres_store)
    options = {"seed": ["old"]} if repair_from_checkpoint else {}
    versions.source("source:files", fail if repair_from_checkpoint else lambda: ["old"], **options)
    assert versions.generation == 0
    assert versions.sources(["source:files"]) == deps
    assert versions.call("chunk", {"request": "old"}, deps, None, lambda frozen: fail()) == {"ok": True}
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT count(*) AS n FROM review_task_versions").fetchone()["n"] == 2


def test_untrusted_digest_and_forbidden_refetch_fail_closed(postgres_store):
    controller = run(postgres_store)
    controller.versions.source("source:files", lambda: ["old"])
    lose_input(postgres_store)
    with pytest.raises(CheckpointIntegrityError, match="forbidden"):
        controller.versions.source("source:files", fail, allow_refetch=False)
    with postgres_store._connect() as connection:
        connection.execute("UPDATE review_task_heads SET input_digest = 'untrusted'")
    with pytest.raises(CheckpointIntegrityError, match="untrusted"):
        controller.versions.source("source:files", fail)


def test_version_switch_atomically_publishes_pending_manifest_and_fences_old_controller(postgres_store):
    old = run(postgres_store)
    old.versions.source("source:files", lambda: ["old"])
    old.versions.call("chunk", {"body": "old"}, old.versions.sources(["source:files"]), None, lambda _: {"old": True})
    checkpoint, state = boundary(old)
    new = change_source(old, ["new"])
    assert new.versions.generation == 1
    assert new.restore_state()["_durability"]["pending_tasks"] == ["chunk"]
    assert new.versions.source("source:files", fail) == ["new"]
    with postgres_store._connect() as connection:
        statuses = connection.execute("SELECT task_id, revision, status FROM review_task_versions ORDER BY task_id, revision").fetchall()
    assert statuses == [dict(task_id="chunk", revision=1, status="superseded"),
                        dict(task_id="source:files", revision=1, status="superseded"),
                        dict(task_id="source:files", revision=2, status="succeeded")]
    with pytest.raises(WorkflowRevisionChanged):
        old.complete_step(checkpoint, state=state, next_nodes=[])
    with pytest.raises(WorkflowRevisionChanged):
        old.write_envelope(checkpoint, channel="chunk", task_path="chunk", envelope={"task_id": "chunk", "status": "success"})
    with pytest.raises(WorkflowRevisionChanged):
        boundary(old)


def test_version_switch_failure_rolls_back_every_part(postgres_store, monkeypatch):
    controller = run(postgres_store)
    controller.versions.source("source:files", lambda: ["old"])
    boundary(controller)
    lose_input(postgres_store)
    def broken(*args, **kwargs):
        raise OSError("injected before checkpoint commit")
    monkeypatch.setattr(postgres_store, "_write_checkpoint", broken)
    with pytest.raises(OSError, match="injected"):
        controller.versions.source("source:files", lambda: ["new"])
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT generation FROM review_workflows").fetchone()["generation"] == 0
        assert connection.execute("SELECT revision FROM review_task_heads").fetchone()["revision"] == 1
        assert connection.execute("SELECT count(*) AS n FROM checkpoints").fetchone()["n"] == 1
        assert connection.execute("SELECT status FROM review_task_versions").fetchone()["status"] == "succeeded"


def test_concurrent_refresh_has_one_winner(postgres_store):
    first, second = run(postgres_store), run(postgres_store)
    first.versions.source("source:files", lambda: ["old"])
    lose_input(postgres_store)
    barrier = Barrier(2)
    def refresh(controller, value):
        def load():
            barrier.wait(timeout=5)
            return [value]
        with pytest.raises(WorkflowRevisionChanged):
            controller.versions.source("source:files", load)
    with ThreadPoolExecutor(2) as workers:
        futures = [workers.submit(refresh, first, "A"), workers.submit(refresh, second, "B")]
        for future in futures:
            future.result(timeout=10)
    fresh = run(postgres_store)
    assert fresh.versions.generation == 1
    assert fresh.versions.sources(["source:files"]) == {"source:files": 2}


def test_accidental_payload_drift_does_not_allocate_another_call(postgres_store):
    controller = run(postgres_store)
    controller.versions.source("source:files", lambda: ["old"])
    deps = controller.versions.sources(["source:files"])
    keys = []
    def invoke(frozen):
        keys.append(CURRENT_INVOCATION.get().operation_key("review"))
        raise TimeoutError("provider retry")
    for _ in range(2):
        with pytest.raises(TimeoutError):
            controller.versions.call("chunk", {"body": "old"}, deps, None, invoke)
    assert keys[0] == keys[1]
    with pytest.raises(FrozenRequestMismatch, match="Unversioned"):
        controller.versions.call("chunk", {"body": "accidental"}, deps, None, lambda _: fail())
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT revision FROM review_task_heads WHERE task_id = 'chunk'").fetchone()["revision"] == 1


def test_controller_upstream_evidence_change_allocates_explicit_revision(postgres_store):
    controller = run(postgres_store)
    seen = []
    def invoke(value):
        seen.append(CURRENT_INVOCATION.get())
        return {"report": value}
    controller.versions.call("aggregate", {"completed": [1]}, {}, {"completed": [1]}, invoke)
    controller.versions.call("aggregate", {"completed": [1, 2]}, {}, {"completed": [1, 2]}, invoke)
    assert [item.revision for item in seen] == [1, 2]


def test_unchanged_full_call_input_can_be_rebound_but_context_change_cannot(postgres_store):
    old = run(postgres_store)
    old.versions.source("source:files", lambda: ["old"])
    old.versions.call("chunk", {"patch": "same", "context": "A"}, old.versions.sources(["source:files"]), None, lambda _: {"cached": True})
    new = change_source(old, ["new file elsewhere"])
    assert new.versions.call("chunk", {"patch": "same", "context": "A"}, new.versions.sources(["source:files"]), None, lambda _: fail()) == {"cached": True}
    newer = change_source(new, ["third"])
    assert newer.versions.call("chunk", {"patch": "same", "context": "B"}, newer.versions.sources(["source:files"]), None, lambda _: {"new": True}) == {"new": True}


def test_parallel_invocation_scopes_do_not_cross_contaminate(postgres_store):
    controller = run(postgres_store)
    barrier = Barrier(2)
    def worker(task):
        def invoke(frozen):
            before = CURRENT_INVOCATION.get()
            barrier.wait(timeout=5)
            assert before == CURRENT_INVOCATION.get()
            return {"task": before.task_id}
        return controller.versions.call(task, {"same": True}, {}, None, invoke)
    with ThreadPoolExecutor(2) as workers:
        assert list(workers.map(worker, ["A", "B"])) == [{"task": "A"}, {"task": "B"}]
    assert CURRENT_INVOCATION.get() is None


def test_late_worker_cannot_publish_after_version_switch(postgres_store):
    old = run(postgres_store)
    old.versions.source("source:files", lambda: ["old"])
    started, finish = Event(), Event()
    def invoke(_):
        started.set()
        assert finish.wait(5)
        return {"late": True}
    with ThreadPoolExecutor(1) as workers:
        future = workers.submit(old.versions.call, "chunk", {"body": "old"}, old.versions.sources(["source:files"]), None, invoke)
        assert started.wait(5)
        new = change_source(old, ["new"])
        finish.set()
        with pytest.raises(WorkflowRevisionChanged):
            future.result(timeout=5)
    assert new.versions.generation == 1
    with postgres_store._connect() as connection:
        row = connection.execute("SELECT result_blob, status FROM review_task_versions WHERE task_id = 'chunk'").fetchone()
        assert row == {"result_blob": None, "status": "superseded"}


def test_gc_requires_full_coverage_and_no_readers_then_keeps_independent_anchor(postgres_store):
    old = run(postgres_store)
    old.versions.source("source:files", lambda: ["old"])
    boundary(old)
    new = change_source(old, ["new"])
    _, state = boundary(new)
    assert new.versions.collect({"execution": {"failed_pr_reviews": ["failed"]}})["reason"] == "incomplete_coverage"
    with new.versions.lease():
        assert new.versions.collect(state)["reason"] == "active_readers"
    result = new.versions.collect(state)
    assert result["collected"]
    assert result["task_versions"] == 1
    assert run(postgres_store).restore_state() == state
    with postgres_store._connect() as connection:
        heads = connection.execute("SELECT parent_checkpoint_id, metadata FROM checkpoints").fetchall()
        assert len(heads) == 1 and heads[0]["parent_checkpoint_id"] is None and heads[0]["metadata"]["gc_anchor"]
        assert connection.execute("SELECT count(*) AS n FROM review_task_versions").fetchone()["n"] == 1
    with pytest.raises(WorkflowRevisionChanged):
        old.versions.source("source:files", fail)


def test_gc_rolls_back_anchor_and_deletes_if_compaction_fails(postgres_store, monkeypatch):
    old = run(postgres_store)
    old.versions.source("source:files", lambda: ["old"])
    new = change_source(old, ["new"])
    _, state = boundary(new)
    original = postgres_store._write_checkpoint
    def broken(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("crash after anchor INSERT")
    monkeypatch.setattr(postgres_store, "_write_checkpoint", broken)
    with pytest.raises(OSError):
        new.versions.collect(state)
    assert run(postgres_store).restore_state() == state
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT count(*) AS n FROM review_task_versions").fetchone()["n"] == 2
        assert connection.execute("SELECT count(*) AS n FROM checkpoints").fetchone()["n"] == 2


def test_process_death_releases_read_lease_and_committed_call_reuses_identity(postgres_store, postgres_url):
    controller = run(postgres_store)
    script = '''
import os
from github_ai_review.persistence import CheckpointStore, CheckpointRun
store = CheckpointStore(os.environ['TEST_CHECKPOINT_DATABASE_URL'], schema=os.environ['VERSION_TEST_SCHEMA'])
run = CheckpointRun(store, 'version-test', 'crashed', {'repo':'fixture'})
run.enable_input_versions()
run.versions.call('chunk', {'body':'frozen'}, {}, None, lambda frozen: os._exit(71))
'''
    completed = subprocess.run([sys.executable, "-c", script], timeout=15, capture_output=True,
        env={**os.environ, "TEST_CHECKPOINT_DATABASE_URL": postgres_url,
             "VERSION_TEST_SCHEMA": postgres_store.schema, "PYTHONPATH": os.pathsep.join(sys.path)})
    assert completed.returncode == 71
    assert controller.versions.call("chunk", {"body": "frozen"}, {}, None,
        lambda frozen: {"revision": CURRENT_INVOCATION.get().revision}) == {"revision": 1}


def test_real_client_uses_controller_identity_and_adopts_legacy_ledger(postgres_store):
    class Responses:
        def __init__(self):
            self.requests = []
        def create(self, **body):
            self.requests.append(body)
            return SimpleNamespace(id="response", status="completed", output_text='{"ok":true}', usage=None, _request_id="diagnostic")
    responses = Responses()
    responses.with_raw_response = RawResponses(responses)
    controller = run(postgres_store)
    client = OpenAIReviewClient("test-key", "test-model", side_effect_store=SideEffectStore(postgres_store),
                                thread_id=controller.thread_id, run_id=controller.run_id,
                                admission_gate=ProviderGate(requests_per_minute=1e9))
    client.client.close()
    client.client = SimpleNamespace(responses=responses)
    request = dict(name="test", instructions="instructions", schema={"type": "object"}, payload={"value": "old"}, max_output_tokens=100)
    assert client.complete_json(**request) == {"ok": True}  # pre-versioning invocation
    assert controller.versions.call("task", request, {}, None, lambda frozen: client.complete_json(**frozen)) == {"ok": True}
    assert len(responses.requests) == 1
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT count(*) AS n FROM side_effects").fetchone()["n"] == 1
        alias = connection.execute("SELECT operation_key FROM side_effect_invocations").fetchone()["operation_key"]
        assert alias.startswith("invocation:v1:")
        # Simulate death after provider result commit but before local task result.
        connection.execute("UPDATE review_task_versions SET result_blob = NULL, result_digest = NULL, status = 'pending' WHERE task_id = 'task'")
    assert controller.versions.call("task", request, {}, None, lambda frozen: client.complete_json(**frozen)) == {"ok": True}
    assert len(responses.requests) == 1
    changed = {**request, "payload": {"value": "new"}}
    with pytest.raises(FrozenRequestMismatch):
        controller.versions.call("task", changed, {}, None, lambda frozen: client.complete_json(**frozen))
    assert controller.versions.call("task", changed, {}, {"upstream": 2}, lambda frozen: client.complete_json(**frozen)) == {"ok": True}
    assert len(responses.requests) == 2


def test_input_commit_barrier_prevents_provider_dispatch(postgres_store, monkeypatch):
    controller = run(postgres_store)
    original = controller.versions._save
    def crash(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("injected failure before input transaction commits")
    monkeypatch.setattr(controller.versions, "_save", crash)
    with pytest.raises(OSError):
        controller.versions.call("chunk", {"body": "frozen"}, {}, None, lambda _: fail())
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT count(*) AS n FROM review_task_versions").fetchone()["n"] == 0
        assert connection.execute("SELECT count(*) AS n FROM review_task_heads").fetchone()["n"] == 0


def test_gc_preserves_provider_ledger_and_other_workflow(postgres_store):
    from github_ai_review.persistence import request_digest
    ledger = SideEffectStore(postgres_store)
    effect = ledger.reserve(provider="fake", operation="send", operation_key="old-call", idempotency_key="idem",
        reference_key="ref", business_key="biz", frozen_request={"old": True}, request_digest_value=request_digest({"old": True}),
        thread_id="version-test", run_id="old", task_id="old-task")
    old = run(postgres_store)
    old.versions.source("source:files", lambda: ["old"])
    other = CheckpointRun(postgres_store, "unrelated", "run", {"repo": "fixture"})
    other.enable_input_versions()
    other.versions.source("other-source", lambda: ["untouched"])
    boundary(other)
    new = change_source(old, ["new"])
    _, state = boundary(new)
    assert new.versions.collect(state)["collected"]
    assert ledger.load(effect.effect_id).frozen_request == {"old": True}
    assert other.restore_state()["report"]["final"] == {"ok": True}
    assert other.versions.source("other-source", fail) == ["untouched"]


def test_damaged_new_generation_never_rolls_back_to_old_business_version(postgres_store):
    old = run(postgres_store)
    old.versions.source("source:files", lambda: ["old"])
    boundary(old)
    new = change_source(old, ["new"])
    with postgres_store._connect() as connection:
        row = connection.execute("SELECT channel_versions FROM checkpoints ORDER BY superstep DESC LIMIT 1").fetchone()
        connection.execute("DELETE FROM checkpoint_blobs WHERE version = %s", (row["channel_versions"]["_durability"],))
    with pytest.raises(UnsafeCheckpointReplay, match="Business revision boundary"):
        new.restore_state()


def test_recovered_worker_results_are_rebound_before_old_version_gc(postgres_store):
    old = run(postgres_store)
    old.versions.source("source:files", lambda: ["old"])
    old.versions.call("pr-1:chunk", {"unchanged_full_call": True}, old.versions.sources(["source:files"]), None,
                      lambda _: {"expensive": "saved"})
    new = change_source(old, ["changed outside this chunk's complete input"])
    # Controller already validated the full chunk input digest in its write.
    new.versions.rebind_recovered("pr-1:chunk")
    _, state = boundary(new)
    assert new.versions.collect(state)["collected"]
    assert new.versions.call("pr-1:chunk", {"unchanged_full_call": True}, new.versions.sources(["source:files"]), None,
                             lambda _: fail()) == {"expensive": "saved"}
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT revision FROM review_task_versions WHERE task_id = 'pr-1:chunk'").fetchone()["revision"] == 2
