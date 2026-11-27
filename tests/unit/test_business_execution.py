"""Synthetic offline execution tests, not contestant runs or quality results."""
from argparse import Namespace
from copy import deepcopy
import json
from threading import Barrier, Event, Lock, get_ident

import pytest

from evals.business.execute import execute_window, WINDOW_REPORT_SCHEMA, WINDOW_AGGREGATE_INSTRUCTIONS
from github_ai_review.persistence import request_digest
from github_ai_review.prompts import PR_AGGREGATE_INSTRUCTIONS
from tests.support.review_fakes import FakeLLM


@pytest.fixture
def packet():
    events = []
    files = {}
    for index in (1, 2):
        commit, parent = str(index) * 40, str(index - 1) * 40
        event_id = "commit-" + commit
        events.append({"id": event_id, "commit": commit, "parent": parent,
            "integrated_at": f"2024-03-0{index}T12:00:00Z", "subject": f"Immutable integration {index}",
            "pr": ({"number": 41, "url": "https://github.invalid/pull/41",
                    "created_at": "2024-02-01T12:00:00Z", "author": {"login": "alice", "identity_status": "known"}}
                   if index == 1 else None),
            "commit_author": {"name": "Commit Author", "email": "test@example.invalid"},
            "contributors": [], "changed_paths": [f"src/file{index}.py"], "patch": "raw archived patch"})
        files[event_id] = [{"filename": f"src/file{index}.py", "status": "modified", "additions": 1,
                           "deletions": 1, "changes": 2, "patch": "@@ -1 +1 @@\n-old\n+new\n",
                           "has_text_hunks": True, "warnings": []}]
    return {"dataset_id": "synthetic", "repository": "example/repository", "branch": "master",
            "window": {"id": "dev-mar", "split": "development", "start": "2024-03-01T00:00:00Z",
                       "end": "2024-04-01T00:00:00Z"}, "task": "Review all frozen integrations.",
            "baseline_commit": "0" * 40, "cutoff_commit": "2" * 40, "events": events}, files


@pytest.fixture
def args():
    return Namespace(max_chunk_chars=12000,
        chunk_review_workers=1, max_review_retries=0, max_failed_review_tasks=2,
        review_retry_base_seconds=0, review_attempt_timeout_seconds=0, review_model="test-model")


class Client(FakeLLM):
    model = "test-model"
    run_id = "synthetic-run"
    identity_config = {}

    def __init__(self, fail_name=None, fail_file=None):
        self.calls, self.fail_name, self.fail_file = [], fail_name, fail_file

    def complete_json(self, **kwargs):
        self.calls.append(deepcopy(kwargs))
        if kwargs["name"] == self.fail_name and (self.fail_file is None or
            kwargs["payload"].get("chunk", {}).get("file") == self.fail_file):
            raise RuntimeError("Synthetic provider failure")
        if kwargs["name"] == "repository_window_report":
            assert kwargs["schema"] == WINDOW_REPORT_SCHEMA
            return {"window_id": kwargs["payload"]["window"]["id"], "summary": "Combined review.",
                    "findings": [], "limitations": []}
        result = super().complete_json(**kwargs)
        if kwargs["name"] == "chunk_review":
            result["findings"] = [{"severity": "medium", "type": "bug", "file": kwargs["payload"]["chunk"]["file"],
                                   "evidence": "Synthetic cause at line 1", "recommendation": "Repair cause"}]
        if kwargs["name"] == "pr_review_report":
            result["pr_number"] = kwargs["payload"]["pull_request"]["number"]
            result["findings"] = [{"severity": "medium", "file": kwargs["payload"]["file_summary"][0]["filename"],
                                   "concern": "Synthetic cause", "recommendation": "Repair cause"}]
        return result


def run(packet, args, client, path):
    data, files = packet
    return execute_window(data, files, {"readme": "Frozen README"}, args, client, path)


def test_real_production_nodes_review_every_event_and_record_stage_boundaries(packet, args, tmp_path):
    # The directory may already contain the caller's frozen packet.
    (tmp_path / "input.json").write_text("preserved input")
    client = Client()
    artifact = run(packet, args, client, tmp_path)
    assert artifact["status"] == "complete" and artifact["execution_completed"]
    # PRs may interleave; each PR must review its chunk before aggregation, and
    # the window must wait for both PR reports.
    assert len(client.calls) == 5
    assert client.calls[-1]["name"] == "repository_window_report"
    for number in (41, -2):
        assert [call["name"] for call in client.calls[:-1]
                if call["payload"]["pull_request"]["number"] == number] == ["chunk_review", "pr_review_report"]
    assert artifact["coverage"]["total_integrations"] == 2
    event1 = json.loads((tmp_path / "event-0001.json").read_text())
    event2 = json.loads((tmp_path / "event-0002.json").read_text())
    assert event1["execution_pr_number"] == 41 and event2["execution_pr_number"] == -2
    assert event1["event"] == {k: v for k, v in packet[0]["events"][0].items() if k != "patch"}
    chunk_payload = next(call["payload"] for call in client.calls
                         if call["name"] == "chunk_review" and call["payload"]["pull_request"]["number"] == 41)
    assert packet[0]["events"][0]["commit"] in chunk_payload["pull_request"]["description"]
    assert packet[0]["events"][0]["parent"] in chunk_payload["pull_request"]["description"]
    assert chunk_payload["pull_request"]["owner"] == "alice"
    assert (tmp_path / "input.json").read_text() == "preserved input"
    stages = artifact["trace"]["stages"]
    assert [stage["level"] for stage in stages] == ["chunk_to_pr", "chunk_to_pr", "pr_to_window"]
    assert len(stages[0]["child_findings"]) == len(stages[0]["parent_findings"]) == 1
    assert stages[0]["child_findings"][0]["source"]["commit"] == "1" * 40
    assert stages[0]["child_findings"][0]["source"]["hunk_ranges"][0]["new_start"] == 1
    assert stages[2]["child_findings"] == stages[0]["parent_findings"] + stages[1]["parent_findings"]
    # PR→window aggregation cannot bypass PR reports with raw chunks/diffs.
    final_payload = client.calls[-1]["payload"]
    assert client.calls[-1]["instructions"] == WINDOW_AGGREGATE_INSTRUCTIONS
    for call in client.calls:
        if call["name"] == "pr_review_report":
            assert call["instructions"] == PR_AGGREGATE_INSTRUCTIONS
    assert "raw archived patch" not in json.dumps(final_payload)
    assert "+new" not in json.dumps(final_payload)
    assert "chunk_reviews" not in json.dumps(final_payload)
    assert artifact["trace"]["reference_context"]["events"][1]["pr"] is None


def test_related_object_evidence_reaches_aggregation_without_prefiltering(packet, args, tmp_path):
    """Transport contract, not a claim that a fake model reasons correctly."""
    packet[1][packet[0]["events"][0]["id"]][0]["patch"] += "@@ -10 +10 @@\n-old2\n+new2\n"

    class RelatedObjectClient(Client):
        def complete_json(self, **kwargs):
            response = super().complete_json(**kwargs)
            if kwargs["name"] == "chunk_review":
                chunk_id = kwargs["payload"]["chunk"]["chunk_id"]
                response["summary"] = "Shared object cache: " + chunk_id
                response["test_notes"] = "Cache recreation is not asserted: " + chunk_id
                if chunk_id.endswith("hunk-2"):
                    response["findings"] = []  # Relevant summary must still reach PR.
            if kwargs["name"] == "pr_review_report":
                response["summary"] = "Shared cache lifecycle needs reconciliation."
                response["findings"] = [
                    {"severity": "medium", "file": "shared.py", "concern": mechanism,
                     "recommendation": "Check cache invariant."}
                    for mechanism in ("Cache key collision", "Cache eviction loses override")
                ]
            return response

    client = RelatedObjectClient()
    run(packet, args, client, tmp_path)
    pr = next(call for call in client.calls if call["name"] == "pr_review_report"
              and call["payload"]["pull_request"]["number"] == 41)
    reviews = pr["payload"]["chunk_reviews"]
    assert len(reviews) == 2
    assert all("Shared object cache" in review["summary"] for review in reviews)
    assert all("recreation" in review["test_notes"] for review in reviews)
    assert any(not review["findings"] for review in reviews)
    window_reviews = client.calls[-1]["payload"]["integration_reviews"]
    assert len(window_reviews) == 2
    for review in window_reviews:
        assert len(review["pr_findings"]) == 2
        assert [f["concern"] for f in review["pr_report"]["findings"]] == [
            "Cache key collision", "Cache eviction loses override"]
        assert "Shared cache lifecycle" in review["pr_report"]["summary"]


def test_resume_reuses_bound_complete_results_without_any_model_calls(packet, args, tmp_path):
    original = run(packet, args, Client(), tmp_path)
    resumed_client = Client()
    assert run(packet, args, resumed_client, tmp_path) == original
    assert resumed_client.calls == []


def test_pr_and_chunk_fanout_overlap_with_controller_commits_and_stable_order(packet, args, tmp_path, monkeypatch):
    from evals.business import execute
    args.pr_review_workers, args.chunk_review_workers = 2, 2
    for files in packet[1].values():
        files[0]["patch"] += "@@ -10 +10 @@\n-old2\n+new2\n"
    barrier, second_committed, lock = Barrier(4), Event(), Lock()
    active, peak = 0, 0
    controller_thread, commits = get_ident(), []
    original_write = execute._atomic_json

    def record_commit(path, value):
        original_write(path, value)
        if path.name.startswith("event-") and value.get("execution_completed"):
            commits.append((path.name, get_ident()))
            if path.name == "event-0002.json":
                second_committed.set()

    monkeypatch.setattr(execute, "_atomic_json", record_commit)

    class ConcurrentClient(Client):
        def complete_json(self, **kwargs):
            nonlocal active, peak
            if kwargs["name"] == "chunk_review":
                with lock:
                    active += 1
                    peak = max(peak, active)
                try:
                    barrier.wait(timeout=5)
                    return super().complete_json(**kwargs)
                finally:
                    with lock:
                        active -= 1
            if kwargs["name"] == "pr_review_report" and kwargs["payload"]["pull_request"]["number"] == 41:
                assert second_committed.wait(5), "Other PR must be committed before this PR finishes"
            return super().complete_json(**kwargs)

    client = ConcurrentClient()
    result = run(packet, args, client, tmp_path)
    assert result["status"] == "complete"
    assert peak == 4  # Two separate PRs, each with two simultaneous chunks.
    assert commits == [("event-0002.json", controller_thread), ("event-0001.json", controller_thread)]
    assert [e["event_id"] for e in result["events"]] == [e["id"] for e in packet[0]["events"]]
    assert [e["event"]["id"] for e in client.calls[-1]["payload"]["integration_reviews"]] == [e["id"] for e in packet[0]["events"]]
    assert run(packet, args, Client(), tmp_path) == result


def test_parallel_resume_only_reexecutes_unfinished_pr(packet, args, tmp_path):
    args.pr_review_workers = 2
    first = run(packet, args, Client(fail_name="chunk_review", fail_file="src/file2.py"), tmp_path)
    assert first["events"][0]["status"] == "complete"
    assert not first["execution_completed"]
    completed_bytes = (tmp_path / "event-0001.json").read_bytes()
    client = Client()
    recovered = run(packet, args, client, tmp_path)
    assert recovered["execution_completed"]
    assert (tmp_path / "event-0001.json").read_bytes() == completed_bytes
    assert all(call["payload"].get("pull_request", {}).get("number") != 41 for call in client.calls)
    assert [call["name"] for call in client.calls] == ["chunk_review", "pr_review_report", "repository_window_report"]


@pytest.mark.parametrize("mutation", ["files", "model", "provider", "context", "args"])
def test_resume_rejects_changed_inputs_or_configuration(packet, args, tmp_path, mutation):
    run(packet, args, Client(), tmp_path)
    client, context = Client(), {"readme": "Frozen README"}
    if mutation == "files":
        packet[1][packet[0]["events"][0]["id"]][0]["patch"] += "+changed\n"
    elif mutation == "model":
        client.model = "other-model"
    elif mutation == "provider":
        client.identity_config = {"provider": "other"}
    elif mutation == "context":
        context["readme"] += " changed"
    else:
        args.max_chunk_chars += 1
    with pytest.raises(ValueError, match="changed"):
        execute_window(packet[0], packet[1], context, args, client, tmp_path)
    assert client.calls == []


@pytest.mark.parametrize("prompt_name", ["CHUNK_REVIEW_INSTRUCTIONS", "PR_AGGREGATE_INSTRUCTIONS",
                                        "WINDOW_AGGREGATE_INSTRUCTIONS"])
def test_resume_rejects_changed_review_prompt(packet, args, tmp_path, monkeypatch, prompt_name):
    from evals.business import execute
    run(packet, args, Client(), tmp_path)
    original_result = (tmp_path / "execution.json").read_bytes()
    monkeypatch.setattr(execute, prompt_name, getattr(execute, prompt_name) + "\nNew reconciliation policy.")
    client = Client()
    with pytest.raises(ValueError, match="changed"):
        run(packet, args, client, tmp_path)
    assert client.calls == []
    assert (tmp_path / "execution.json").read_bytes() == original_result


def test_resume_detects_tampered_event_result(packet, args, tmp_path):
    run(packet, args, Client(), tmp_path)
    path = tmp_path / "event-0001.json"
    value = json.loads(path.read_text())
    value["result"]["pr_report"]["summary"] = "tampered"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="integrity"):
        run(packet, args, Client(), tmp_path)


def test_pr_aggregation_failure_keeps_successful_chunks_and_continues_all_events(packet, args, tmp_path):
    client = Client(fail_name="pr_review_report")
    artifact = run(packet, args, client, tmp_path)
    assert artifact["status"] == "failed" and artifact["report"] is None
    assert artifact["coverage"]["failed_integrations"] == 2
    assert len(client.calls) == 4
    event = json.loads((tmp_path / "event-0001.json").read_text())
    assert event["calls"][0]["status"] == "success"
    assert event["calls"][1]["status"] == "failed"
    assert len(artifact["trace"]["stages"][0]["child_findings"]) == 1
    assert artifact["trace"]["stages"][0]["parent_findings"] == []
    assert event["errors"]


def test_failed_events_can_resume_and_preserve_prior_attempt_trace(packet, args, tmp_path):
    run(packet, args, Client(fail_name="pr_review_report"), tmp_path)
    artifact = run(packet, args, Client(), tmp_path)
    assert artifact["status"] == "complete"
    event = json.loads((tmp_path / "event-0001.json").read_text())
    assert len(event["calls"]) == 4
    assert event["calls"][1]["status"] == "failed" and event["calls"][3]["status"] == "success"


def test_chunk_failure_keeps_coverage_partial_even_when_aggregations_succeed(packet, args, tmp_path):
    artifact = run(packet, args, Client(fail_name="chunk_review", fail_file="src/file1.py"), tmp_path)
    assert artifact["status"] == "partial" and not artifact["execution_completed"]
    assert artifact["coverage"]["partial_integrations"] == 1
    assert artifact["events"][0]["coverage"]["failed_or_unfinished_chunks"] == 1


def test_all_hunks_reviewed_while_binary_paths_remain_incomplete(packet, args, tmp_path):
    event = packet[0]["events"][0]
    files = packet[1][event["id"]]
    files[0]["patch"] = "\n".join(f"@@ -{i} +{i} @@\n-old{i}\n+new{i}" for i in range(1, 32))
    event["changed_paths"].append("image.bin")
    files.append({"filename": "image.bin", "status": "modified", "additions": 0, "deletions": 0,
                  "changes": 0, "patch": None, "has_text_hunks": False,
                  "warnings": ["Binary source omitted from text inference"]})
    artifact = run(packet, args, Client(), tmp_path)
    assert artifact["status"] == "partial" and artifact["execution_completed"]
    coverage = artifact["events"][0]["coverage"]
    assert coverage["changed_path_count"] == 2 and coverage["truncated_path_count"] == 0
    assert coverage["generated_chunks"] == coverage["successful_chunks"] == 31
    assert coverage["files_without_text_review"] == ["image.bin"]
    assert coverage["omission_warning_count"] == 0


@pytest.mark.parametrize("mutation", ["missing_event", "missing_path", "duplicate_path", "gold_labels"])
def test_incomplete_raw_inventory_or_labels_rejected_before_calls(packet, args, tmp_path, mutation):
    event_id = packet[0]["events"][0]["id"]
    if mutation == "missing_event":
        packet[1].pop(event_id)
    elif mutation == "missing_path":
        packet[1][event_id] = []
    elif mutation == "duplicate_path":
        packet[1][event_id] *= 2
    else:
        packet[0]["bugs"] = []
    client = Client()
    with pytest.raises(ValueError):
        run(packet, args, client, tmp_path)
    assert client.calls == []


def test_new_run_cannot_overwrite_unowned_existing_artifact(packet, args, tmp_path):
    (tmp_path / "event-0001.json").write_text('{"user":"data"}')
    with pytest.raises(ValueError, match="no trusted manifest"):
        run(packet, args, Client(), tmp_path)
    assert json.loads((tmp_path / "event-0001.json").read_text()) == {"user": "data"}


def test_journal_is_saved_before_dispatch_and_after_completion(packet, args, tmp_path):
    class JournalClient(Client):
        def complete_json(self, **kwargs):
            if kwargs["name"] == "chunk_review":
                index = 1 if kwargs["payload"]["pull_request"]["number"] == 41 else 2
                journal = json.loads((tmp_path / f"event-{index:04d}.json").read_text())
                assert journal["calls"][-1]["status"] == "running"
                assert journal["artifact_sha256"] == request_digest({k: v for k, v in journal.items() if k != "artifact_sha256"})
            return super().complete_json(**kwargs)
    assert run(packet, args, JournalClient(), tmp_path)["status"] == "complete"


def test_window_aggregation_failure_is_explicit_and_does_not_erase_pr_reports(packet, args, tmp_path):
    artifact = run(packet, args, Client(fail_name="repository_window_report"), tmp_path)
    assert artifact["status"] == "failed" and artifact["report"] is None
    assert artifact["coverage"]["complete_integrations"] == 2
    assert artifact["aggregation_trace"][0]["status"] == "failed"
    assert len(artifact["trace"]["stages"][-1]["child_findings"]) == 2


def test_secret_echo_in_nested_provider_failure_is_redacted_everywhere(packet, args, tmp_path):
    class SecretEchoClient(Client):
        api_key = "synthetic-secret-token"
        def complete_json(self, **kwargs):
            if kwargs["name"] == "chunk_review":
                raise RuntimeError("Failure echoed " + self.api_key)
            return super().complete_json(**kwargs)
    client = SecretEchoClient()
    artifact = run(packet, args, client, tmp_path)
    assert artifact["status"] == "partial"
    for path in tmp_path.glob("*.json"):
        assert client.api_key not in path.read_text()
    assert client.api_key not in json.dumps(artifact)


def test_window_report_cannot_claim_another_window(packet, args, tmp_path):
    class WrongWindowClient(Client):
        def complete_json(self, **kwargs):
            result = super().complete_json(**kwargs)
            if kwargs["name"] == "repository_window_report":
                result["window_id"] = "not-this-window"
            return result
    artifact = run(packet, args, WrongWindowClient(), tmp_path)
    assert artifact["status"] == "failed" and artifact["report"] is None
    assert artifact["errors"]


def test_window_aggregation_accepts_conditional_findings_without_old_labels(packet, args, tmp_path):
    class FindingClient(Client):
        def complete_json(self, **kwargs):
            result = super().complete_json(**kwargs)
            if kwargs["name"] == "repository_window_report":
                child = kwargs["payload"]["integration_reviews"][0]["pr_findings"][0]
                result["findings"] = [{
                    "finding_id": "W001", "title": "Conditional compatibility concern",
                    "concern": "Verify behavior when the caller supplies a newer dependency version.",
                    "source_event_ids": [child["source"]["event_id"]],
                    "child_finding_ids": [child["finding_id"]]}]
            return result
    artifact = run(packet, args, FindingClient(), tmp_path)
    assert artifact["status"] == "complete"
    assert len(artifact["report"]["findings"]) == 1
    assert artifact["evaluation_coverage"]["scope_coverage"]["pr_coverage"]["value"] == 1


@pytest.mark.parametrize("mutation", ["child", "event", "duplicate", "old_label"])
def test_window_report_rejects_invented_links_and_retired_fields(packet, mutation):
    from evals.business.execute import _validate_report
    from jsonschema import ValidationError
    finding = {"finding_id": "W001", "title": "Concern", "concern": "Conditional behavior",
               "source_event_ids": [packet[0]["events"][0]["id"]], "child_finding_ids": ["child"]}
    report = {"window_id": "dev-mar", "summary": "Review", "findings": [finding], "limitations": []}
    if mutation == "child":
        finding["child_finding_ids"] = ["invented"]
    elif mutation == "event":
        finding["source_event_ids"] = ["invented"]
    elif mutation == "duplicate":
        report["findings"].append(deepcopy(finding))
    else:
        finding["certainty"] = "confirmed"
    with pytest.raises((ValueError, ValidationError)):
        _validate_report(report, packet[0], {"child"})
