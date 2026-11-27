"""Offline orchestration guards; passing these is not a measured model score."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from threading import Event, Lock

import pytest

from evals.business.end_to_end import (
    AttemptCounter, EvaluationClient, atomic_json, safe_output, selected_windows,
    redact, load_verified_result, PersistentEvalTrace,
)
from evals.business import windowset as ws


def test_only_development_is_enabled():
    assert selected_windows(None) == ["dev-mar"]
    assert len(selected_windows(["development"])) == 7
    for values in (["holdout-aug"], ["dev-mar", "dev-mar"], ["unknown"]):
        with pytest.raises(ValueError):
            selected_windows(values)


def test_missing_reference_is_not_silently_an_empty_golden(tmp_path):
    from evals.business.end_to_end import validate_reference
    with pytest.raises(ValueError, match="No finding reference is published"):
        validate_reference(tmp_path / "not-published.json")


def test_missing_reference_fails_before_output_or_provider_setup(tmp_path, monkeypatch):
    from evals.business import end_to_end as runner
    monkeypatch.setattr(runner, "_settings", lambda _: pytest.fail("Provider setup must not run"))
    cli = SimpleNamespace(output_dir=tmp_path / "no-run", window=["dev-mar"], resume=False,
                          reference=tmp_path / "no-reference.json")
    with pytest.raises(ValueError, match="No finding reference is published"):
        runner.run_review(cli)
    assert not cli.output_dir.exists()


@pytest.mark.parametrize("path", [ws.PROJECT, ws.PROJECT / "evals/evil", ws.PROJECT / "reports/recovery/x", ws.PROJECT / ".git/x"])
def test_protected_output_rejected(path):
    with pytest.raises(ValueError):
        safe_output(path)


def test_attempt_counter_is_thread_safe_persistent_and_has_no_total_limit(tmp_path):
    counter = AttemptCounter(tmp_path / "attempts.json")
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: counter.record(), range(450)))
    assert counter.count == ws.read_json(counter.path)["attempts"] == 450
    assert "limit" not in ws.read_json(counter.path)
    recovered = AttemptCounter(counter.path)
    recovered.record()
    assert recovered.count == ws.read_json(counter.path)["attempts"] == 451


def test_calls_continue_past_400_and_after_counter_resume(tmp_path):
    calls = []
    delegate = SimpleNamespace(model="offline", identity_config={"provider": "fake"},
        complete_json=lambda **request: calls.append(request) or {"ok": True})
    counter = AttemptCounter(tmp_path / "attempts.json")
    client = EvaluationClient(delegate, counter)
    assert client.model == "offline"
    assert client.identity_config == {"provider": "fake"}
    for _ in range(401):
        assert client.complete_json(payload={}) == {"ok": True}
    resumed = EvaluationClient(delegate, AttemptCounter(counter.path))
    assert resumed.complete_json(payload={}) == {"ok": True}
    assert len(calls) == resumed.counter.count == 402


def test_clones_share_counter_without_an_extra_evaluator_concurrency_cap(tmp_path):
    lock, full, release = Lock(), Event(), Event()
    active, peak = 0, 0

    class Delegate:
        def clone_with_trace(self, trace):
            return self

        def complete_json(self, **request):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active == 6:
                    full.set()
            try:
                assert release.wait(5)
                return {"ok": True}
            finally:
                with lock:
                    active -= 1

    client = EvaluationClient(Delegate(), AttemptCounter(tmp_path / "attempts.json"))
    clone = client.clone_with_trace(None)
    assert clone.counter is client.counter
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit((client if n % 2 else clone).complete_json) for n in range(6)]
        try:
            assert full.wait(5)
            assert client.counter.count == 6
        finally:
            release.set()
        assert all(future.result() == {"ok": True} for future in futures)
    assert peak == 6  # The provider transport, not this wrapper, owns admission.
    assert client.counter.count == 6


def test_removed_total_attempt_budget_flag_is_rejected(tmp_path):
    from evals.business.end_to_end import main
    with pytest.raises(SystemExit):
        main(["run", "--output-dir", str(tmp_path/'run'), "--max-model-attempts", "400"])


def test_business_cli_defaults_add_no_worker_or_http_caps(tmp_path, monkeypatch):
    from evals.business import end_to_end as runner
    captured = []
    monkeypatch.setattr(runner, "plan", lambda cli: captured.append(cli) or 0)
    assert runner.main(["plan", "--output-dir", str(tmp_path)]) == 0
    cli = captured[0]
    assert cli.pr_workers == cli.chunk_workers == 0
    assert cli.llm_concurrency is None
    assert runner.main(["plan", "--output-dir", str(tmp_path), "--llm-concurrency", "0"]) == 0


def test_atomic_json_has_no_partial_file(tmp_path):
    path = tmp_path / "result.json"
    atomic_json(path, {"answer": 1})
    assert ws.read_json(path) == {"answer": 1}
    assert not path.with_name("result.json.tmp").exists()


def test_trace_redaction_recurses_without_mutating_original():
    original = {"errors": [{"message": "invalid offline-key"}]}
    assert redact(original, ["offline-key"]) == {"errors": [{"message": "invalid [REDACTED]"}]}
    assert original["errors"][0]["message"] == "invalid offline-key"


def test_grading_checks_execution_and_child_seals(tmp_path):
    from evals.business.execute import _seal
    child = _seal({"status": "complete"})
    artifact = _seal({"window_id": "dev-mar", "binding_sha256": "binding",
                      "events": [{"artifact": "event-0001.json", "artifact_sha256": child["artifact_sha256"]}]})
    atomic_json(tmp_path / "execution-manifest.json", _seal({"binding_sha256": "binding"}))
    atomic_json(tmp_path / "event-0001.json", child)
    for name in ("result.json", "execution.json"):
        atomic_json(tmp_path / name, artifact)
    assert load_verified_result(tmp_path, "dev-mar") == artifact
    with pytest.raises(ValueError, match="different requested window"):
        load_verified_result(tmp_path, "dev-apr")
    atomic_json(tmp_path / "event-0001.json", _seal({"status": "failed"}))
    with pytest.raises(ValueError, match="event digest"):
        load_verified_result(tmp_path, "dev-mar")
    atomic_json(tmp_path / "event-0001.json", child)
    atomic_json(tmp_path / "result.json", {**artifact, "window_id": "dev-apr"})
    with pytest.raises(ValueError, match="integrity"):
        load_verified_result(tmp_path, "dev-mar")


def test_call_trace_survives_resume_and_redacts_errors(tmp_path):
    settings = SimpleNamespace(openai_input_cost_per_1m=0, openai_output_cost_per_1m=0,
                               llm_api_key="offline-secret", checkpoint_database_url="db-secret")
    path = tmp_path / "model-trace.json"
    trace = PersistentEvalTrace(path=path, settings=settings, run_id="run")
    trace.record_event(category="llm", name="chunk_review", status="error", latency_ms=5,
                       usage={"total_tokens": 123}, error={"message": "offline-secret db-secret"})
    saved = ws.read_json(path)
    assert saved["ended_at"] is None
    assert saved["aggregate"]["estimated_cost_usd"] is None
    assert saved["events"][0]["error"]["message"] == "[REDACTED] [REDACTED]"
    resumed = PersistentEvalTrace(path=path, settings=settings, run_id="run")
    resumed.record_event(category="llm", name="chunk_review", status="success", latency_ms=6,
                         usage={"total_tokens": 45})
    assert ws.read_json(path)["aggregate"]["total_tokens"] == 168
    with pytest.raises(ValueError, match="another evaluation"):
        PersistentEvalTrace(path=path, settings=settings, run_id="other")
