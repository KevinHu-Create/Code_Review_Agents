"""Offline CLI orchestration; synthetic output is not a measured model score."""
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest

from evals.business import end_to_end as runner
from evals.business import execute
from tests.support.review_fakes import FakeLLM


@pytest.fixture
def offline_run(tmp_path, monkeypatch):
    settings = SimpleNamespace(
        llm_api_key="offline-placeholder", llm_provider="nvidia", review_model="offline-model",
        llm_base_url="https://provider.invalid/v1", llm_reasoning_effort="max",
        llm_max_output_tokens=16384, llm_timeout_seconds=300,
        llm_max_concurrency=4, llm_requests_per_minute=30,
        llm_backoff_base_seconds=2, llm_backoff_max_seconds=60,
        pr_review_workers=2, chunk_review_workers=1, max_review_retries=0, max_failed_review_tasks=2,
        review_retry_base_seconds=0, review_attempt_timeout_seconds=0,
        max_chunk_chars=12000,
        openai_input_cost_per_1m=0, openai_output_cost_per_1m=0,
        checkpoint_database_url="postgresql://offline.invalid/not-connected", checkpoint_pool_size=1,
    )
    cli = SimpleNamespace(output_dir=tmp_path / "run", window=["dev-mar"], resume=False,
                          pr_workers=2, chunk_workers=1, llm_concurrency=4,
                          env_file=tmp_path / "must-not-be-opened.env")
    window = {"id": "dev-mar", "split": "development", "start": "2024-03-01T00:00:00Z",
              "end": "2024-04-01T00:00:00Z"}
    event = {"id": "commit-" + "1" * 40, "commit": "1" * 40, "parent": "0" * 40,
             "integrated_at": "2024-03-03T12:00:00Z", "subject": "Frozen parser change",
             "pr": {"number": 1, "url": "https://github.invalid/pull/1",
                    "created_at": "2024-03-02T12:00:00Z",
                    "author": {"login": "alice", "identity_status": "known"}},
             "commit_author": {"name": "Synthetic Author", "email": "author@example.invalid"},
             "contributors": [], "changed_paths": ["src/parser.py"], "patch": "archived diff"}
    data = {"dataset_id": "synthetic", "repository": "example/repository", "branch": "master",
            "window": window, "task": "Review frozen integrations.",
            "baseline_commit": "0" * 40, "cutoff_commit": "1" * 40, "events": [event]}
    data["input_sha256"] = runner.ws.object_digest(data)
    files = {event["id"]: [{"filename": "src/parser.py", "status": "modified", "additions": 1,
                            "deletions": 1, "changes": 2, "patch": "@@ -1 +1 @@\n-old\n+new\n",
                            "has_text_hunks": True, "warnings": []}]}
    gold = {"schema_version": "finding-reference-1", "dataset_id": "synthetic", "split": "development",
            "status": "frozen", "release_version": "fixture", "corpus_sha256": "fixture", "provenance": {},
            "windows": [{"window_id": "dev-mar", "start": window["start"], "end": window["end"], "findings": []}]}
    gold["release_sha256"] = runner.ws.object_digest(gold)
    references = tmp_path / "synthetic-reference"
    runner.atomic_json(references / "windows.json", {"windows": [window]})
    monkeypatch.setattr(runner.ws, "ROOT", references)
    monkeypatch.setattr(runner, "validate_reference", lambda: deepcopy(gold))
    monkeypatch.setattr(runner, "selected_windows", lambda names: ["dev-mar"])
    monkeypatch.setattr(runner, "_settings", lambda arguments: settings)
    monkeypatch.setattr(runner, "implementation_hashes", lambda: {"offline-implementation": "fixed"})
    calls, execution_calls, closed = [], [], []

    @contextmanager
    def prepared(path, window_id):
        assert window_id == "dev-mar"
        runner.atomic_json(path / "input.json", data)
        yield SimpleNamespace(input_data=deepcopy(data), files_by_event=deepcopy(files),
                              repo_context={"readme": "Frozen README"},
                              input_policy={"tools": False}, warnings=[])

    @contextmanager
    def store(*args, **kwargs):
        yield object()

    class Checkpoint:
        def __init__(self, **kwargs):
            self.run_id = kwargs["run_id"]
            self.enabled = False

        def enable_input_versions(self):
            self.enabled = True

    class Client(FakeLLM):
        def __init__(self, api_key, model, **kwargs):
            self.api_key, self.model, self.run_id = api_key, model, kwargs["run_id"]
            self.identity_config = {key: kwargs[key] for key in (
                "provider", "base_url", "reasoning_effort", "max_output_tokens")}
            self.identity_config["api_mode"] = "chat_completions"
            self.client = SimpleNamespace(close=lambda: closed.append(True))

        def complete_json(self, **kwargs):
            calls.append(deepcopy(kwargs))
            if kwargs["name"] == "repository_window_report":
                return {"window_id": "dev-mar", "summary": "Synthetic review.",
                        "findings": [], "limitations": []}
            return super().complete_json(**kwargs)

    real_execute = execute.execute_window

    def execute_without_database(*args, checkpoint_run=None, **kwargs):
        # Exercise the real filesystem resume contract and production review nodes.
        # Database checkpoint wiring is asserted, but its persistence has integration coverage.
        assert checkpoint_run is not None and checkpoint_run.enabled
        execution_calls.append(kwargs["resume"])
        return real_execute(*args, **kwargs)

    monkeypatch.setattr(runner, "_prepared", prepared)
    monkeypatch.setattr(runner, "CheckpointStore", store)
    monkeypatch.setattr(runner, "CheckpointRun", Checkpoint)
    monkeypatch.setattr(runner, "SideEffectStore", lambda store: object())
    monkeypatch.setattr(runner, "OpenAIReviewClient", Client)
    monkeypatch.setattr(execute, "execute_window", execute_without_database)
    return SimpleNamespace(cli=cli, settings=settings, calls=calls,
                           execution_calls=execution_calls, closed=closed, gold=gold)


def test_run_writes_review_provisional_score_and_independent_judge_packet(offline_run):
    state = offline_run
    assert runner.run_review(state.cli) == 0
    path = state.cli.output_dir / "dev-mar"
    artifact = runner.load_verified_result(path, "dev-mar")
    assert artifact["status"] == "complete"
    assert [call["name"] for call in state.calls] == [
        "chunk_review", "pr_review_report", "repository_window_report"]
    progress = runner.ws.read_json(state.cli.output_dir / "progress.json")
    assert progress["status"] == "review_complete_awaiting_adjudication"
    assert progress["windows"][0]["model_attempts"] == 3
    config = runner.ws.read_json(state.cli.output_dir / "run.json")["configuration"]
    assert config["attempt_policy"] == "no_per_window_total_limit"
    assert "max_model_attempts_per_window" not in config
    assert not (path / "attempt-budget.json").exists()
    assert "limit" not in runner.ws.read_json(path / "attempt-count.json")
    score = runner.ws.read_json(path / "score.findings.pending.json")
    assert score["score_status"] == "awaiting_adjudication"
    assert score["output_sha256"] == runner.ws.object_digest(artifact)
    packet = runner.ws.read_json(path / "judge-packet.findings.json")
    assert packet["report"] == artifact
    assert packet["gold_release_sha256"] == state.gold["release_sha256"]
    assert packet["purpose"] == "independent_judgment_only_never_contestant_input"
    assert packet["judgment_template"]["evaluator"] is None
    assert not (path / "score.json").exists()
    assert runner.ws.read_json(path / "input-policy.json")["oracle_labels_supplied"] is False
    assert state.closed == [True]

    # A fresh process/client may invoke the executor, but sealed completion reuses
    # all event/window results without another model attempt or rewritten output.
    original_packet = (path / "judge-packet.findings.json").read_bytes()
    state.cli.resume = True
    assert runner.run_review(state.cli) == 0
    assert runner.load_verified_result(path, "dev-mar") == artifact
    assert len(state.calls) == 3
    assert runner.ws.read_json(path / "attempt-count.json")["attempts"] == 3
    assert (path / "judge-packet.findings.json").read_bytes() == original_packet
    assert state.execution_calls == [False, True]
    assert state.closed == [True, True]


@pytest.mark.parametrize("field,value", [("review_model", "different-model"),
                                         ("pr_review_workers", 3),
                                         ("chunk_review_workers", 2),
                                         ("llm_requests_per_minute", 20),
                                         ("llm_max_concurrency", 2),
                                         ("llm_max_output_tokens", 32768)])
def test_resume_changed_configuration_refuses_before_executor_or_model(offline_run, field, value):
    state = offline_run
    assert runner.run_review(state.cli) == 0
    path = state.cli.output_dir / "dev-mar"
    original_result = (path / "result.json").read_bytes()
    state.cli.resume = True
    setattr(state.settings, field, value)
    with pytest.raises(ValueError, match="Resume configuration/code/reference changed"):
        runner.run_review(state.cli)
    assert state.execution_calls == [False]
    assert len(state.calls) == 3
    assert (path / "result.json").read_bytes() == original_result
    progress = runner.ws.read_json(state.cli.output_dir / "progress.json")
    assert progress["status"] == "stopped_on_error"
    assert progress["error_type"] == "ValueError"


def test_first_window_gate_stops_before_next_window_on_incomplete_result(offline_run, monkeypatch):
    state = offline_run
    state.cli.gate_first_window = True
    monkeypatch.setattr(runner, "selected_windows", lambda names: ["dev-mar", "dev-apr"])
    original = execute.execute_window
    def partial(*args, **kwargs):
        result = original(*args, **kwargs)
        result["status"] = "partial"
        return result
    monkeypatch.setattr(execute, "execute_window", partial)
    assert runner.run_review(state.cli) == 1
    progress = runner.ws.read_json(state.cli.output_dir / "progress.json")
    assert progress["status"] == "stopped_on_incomplete_gate"
    assert progress["first_window_gate"]["passed"] is False
    assert [w["window_id"] for w in progress["windows"]] == ["dev-mar"]
    assert not (state.cli.output_dir / "dev-apr").exists()


def test_first_window_gate_passes_and_resume_reuses_the_completed_window(offline_run):
    state = offline_run
    state.cli.gate_first_window = True
    assert runner.run_review(state.cli) == 0
    progress = runner.ws.read_json(state.cli.output_dir / "progress.json")
    assert progress["first_window_gate"]["passed"] is True
    assert progress["first_window_gate"]["meaning"] == "execution_completeness_only_not_semantic_quality"
    assert runner.ws.read_json(state.cli.output_dir / "run.json")["configuration"]["gate_first_window"] is True
    before = len(state.calls)
    state.cli.resume = True
    assert runner.run_review(state.cli) == 0
    assert len(state.calls) == before


@pytest.mark.parametrize("mutation", ["report", "chunk", "pr", "file", "failure"])
def test_gate_checks_coverage_not_just_success_label(offline_run, mutation):
    state = offline_run
    assert runner.run_review(state.cli) == 0
    artifact = runner.load_verified_result(state.cli.output_dir / "dev-mar", "dev-mar")
    if mutation == "report":
        artifact["report"] = None
    elif mutation == "chunk":
        artifact["evaluation_coverage"]["execution_coverage"]["chunk_completion"]["numerator"] = 0
    elif mutation in {"pr", "file"}:
        artifact["evaluation_coverage"]["scope_coverage"][mutation + "_coverage"]["numerator"] = 0
    else:
        artifact["coverage"]["failed_integrations"] = 1
    assert artifact["status"] == "complete"
    assert not runner.execution_gate(artifact)["passed"]
