"""Real SQL replay of native tool rounds; provider traffic is strictly mocked."""
from contextlib import contextmanager
from copy import deepcopy
import json

import httpx
from openai import OpenAI
import pytest

from github_ai_review.openai_client import OpenAIReviewClient
from github_ai_review.persistence import CheckpointRun, SideEffectStore, FrozenRequestMismatch
from github_ai_review.provider_transport import ProviderGate
from github_ai_review.tool_review import BoundedSourceRegistry, ToolReviewClient
from github_ai_review.tracing import ReviewRunTrace
from tests.unit.test_review_tools import Repository
from tests.unit.test_source_tools import source_repo

SCHEMA = {"type": "object", "properties": {"summary": {"type": "string"}},
          "required": ["summary"], "additionalProperties": False}
CALL = {"name": "chunk_review", "instructions": "Review", "schema": SCHEMA,
        "payload": {"chunk": {"chunk_id": "c1", "patch": "+value"}}}


def response(*, tools=False, repeated=False):
    message = {"role": "assistant", "content": None if tools else '{"summary":"reviewed source"}',
               "reasoning_content": "PRIVATE_PROVIDER_CONTINUATION"}
    if tools:
        message["tool_calls"] = [{"id": "read-2" if repeated else "read-1", "type": "function", "function": {
            "name": "read_source", "arguments": '{"path":"src/0.py","start_line":10,"end_line":10,"revision":"head"}'}}]
    else:
        message["tool_calls"] = [{"id": "submit-1", "type": "function", "function": {
            "name": "submit_review", "arguments": message["content"]}}]
        message["content"] = None
    return {"id": "diagnostic", "model": "deepseek-flash", "object": "chat.completion", "created": 1,
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28}}


@contextmanager
def session(store, handler, *, run_id="first", repository=None):
    repo = repository or Repository()
    repo.repo_id, repo.head_sha, repo.base_sha = "fixture/repo", "a" * 40, "b" * 40
    run = CheckpointRun(store, "tool-thread", run_id, {"tools": "test-v1"})
    run.enable_input_versions()
    trace = ReviewRunTrace(run_id=run_id)
    raw = OpenAIReviewClient("offline-only", "deepseek-flash", provider="deepseek", trace=trace,
        max_output_tokens=393216, side_effect_store=SideEffectStore(store), thread_id=run.thread_id,
        run_id=run_id, admission_gate=ProviderGate(requests_per_minute=0))
    raw.client.close()
    raw.client = OpenAI(api_key="offline-only", base_url="https://api.deepseek.com", max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    tool = ToolReviewClient(raw, BoundedSourceRegistry(repo), run.versions)
    def invoke(request=None):
        inputs = deepcopy(request or CALL)
        return run.versions.call("review:c1", inputs, {}, None, lambda frozen: tool.complete_json(**frozen))
    try:
        yield tool, invoke, repo, trace
    finally:
        raw.client.close()


@pytest.mark.parametrize("stage", ["chunk_review", "pr_review_report"])
def test_review_can_submit_directly_without_source_calls(postgres_store, stage):
    from github_ai_review.prompts import CHUNK_REVIEW_INSTRUCTIONS, PR_AGGREGATE_INSTRUCTIONS
    from github_ai_review.tool_review import TOOL_INSTRUCTIONS
    instructions = CHUNK_REVIEW_INSTRUCTIONS if stage == "chunk_review" else PR_AGGREGATE_INSTRUCTIONS
    bodies = []
    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=response())  # Mock chooses immediate submission.
    with session(postgres_store, handler) as (tool, invoke, repo, trace):
        request = {**CALL, "name": stage, "instructions": instructions}
        assert invoke(request) == {"summary": "reviewed source"}
        assert invoke(request) == {"summary": "reviewed source"}  # SQL reuse.
        assert repo.calls == [] and len(bodies) == 1
        assert not any(e["category"] == "tool" for e in trace.to_dict()["events"])
    # Wire/transport assertion only, not proof that a real model avoids over-retrieval.
    assert bodies[0]["messages"][0]["content"].startswith(instructions + TOOL_INSTRUCTIONS)
    assert len(bodies[0]["messages"]) == 2


@pytest.mark.parametrize("stage", ["chunk_review", "pr_review_report"])
def test_tool_rounds_persist_wire_reasoning_and_replay_after_restart(postgres_store, stage):
    calls = []
    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=response(tools=len(calls) == 1))
    request = {**CALL, "name": stage}
    class SimulatedCrash(BaseException):
        pass
    with session(postgres_store, handler) as (tool, invoke, repo, trace):
        original = tool._round
        def crash_after_evidence(session_id, index, *args):
            if index == 1:
                raise SimulatedCrash()
            return original(session_id, index, *args)
        tool._round = crash_after_evidence
        with pytest.raises(SimulatedCrash):
            invoke(request)
        assert len(calls) == len(repo.calls) == 1
        assert "PRIVATE_PROVIDER_CONTINUATION" not in json.dumps(trace.to_dict())
    with session(postgres_store, handler, run_id="restart") as (tool, invoke, repo, trace):
        assert invoke(request) == {"summary": "reviewed source"}
        assert len(repo.calls) == 0  # SQL evidence replay, no source re-read.
        assert len(calls) == 2  # The completed first model round was not re-sent.
        assert invoke(request) == {"summary": "reviewed source"}
        assert len(calls) == 2
        assert "PRIVATE_PROVIDER_CONTINUATION" not in json.dumps(trace.to_dict())
    body = calls[1]
    assert body["max_tokens"] == 393216
    assert body["messages"][-2]["reasoning_content"] == "PRIVATE_PROVIDER_CONTINUATION"
    assert body["messages"][-1]["role"] == "tool"
    assert "return 1" in body["messages"][-1]["content"]
    assert len(body["tools"]) == 4
    assert all(t["function"]["strict"] for t in body["tools"])
    http_events = [e for e in trace.to_dict()["events"] if e["category"] == "provider_http"]
    detail = http_events[-1]["metadata"]
    assert detail["base_url"] == "https://api.deepseek.com/beta"
    assert detail["request_message_count"] == 4
    assert detail["request_component_chars"]["assistant_reasoning"] == len("PRIVATE_PROVIDER_CONTINUATION")
    assert detail["request_component_chars"]["tool_results"] == len(body["messages"][-1]["content"])
    with postgres_store._connect() as conn:
        rows = conn.execute("SELECT frozen_request FROM side_effects ORDER BY created_at").fetchall()
    assert [row["frozen_request"] for row in rows] == calls


def test_repeated_query_reuses_evidence_without_reinserting_source(postgres_store):
    bodies = []
    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=response(tools=len(bodies) < 3, repeated=len(bodies) == 2))
    with session(postgres_store, handler) as (tool, invoke, repo, trace):
        invoke()
        assert len(repo.calls) == 1
    last = [m for m in bodies[-1]["messages"] if m["role"] == "tool"][-1]
    assert json.loads(last["content"])["previous_call_id"] == "read-1"
    assert "return 1" not in last["content"]


def test_independent_source_calls_are_delivered_in_one_model_round(postgres_store):
    bodies = []
    def handler(request):
        bodies.append(json.loads(request.content))
        value = response(tools=len(bodies) == 1)
        if len(bodies) == 1:
            second = deepcopy(value["choices"][0]["message"]["tool_calls"][0])
            second["id"] = "second"
            second["function"]["arguments"] = '{"path":"src/other.py","start_line":10,"end_line":10}'
            value["choices"][0]["message"]["tool_calls"].append(second)
        return httpx.Response(200, json=value)
    with session(postgres_store, handler) as (tool, invoke, repo, trace):
        invoke()
        assert len(repo.calls) == 2
        assert len(bodies) == 2
        assert len([m for m in bodies[1]["messages"] if m["role"] == "tool"]) == 2


def test_no_progress_closes_retrieval_and_restart_preserves_exact_final_request(postgres_store):
    bodies = []
    class Crash(BaseException):
        pass
    def handler(request):
        bodies.append(json.loads(request.content))
        value = response(tools=len(bodies) <= 3)
        if len(bodies) <= 3:
            call = value["choices"][0]["message"]["tool_calls"][0]
            call["id"] = f"read-{len(bodies)}"
            if len(bodies) == 2:
                # Same normalized query despite ordering, whitespace and omitted default.
                call["function"]["arguments"] = '{"end_line":10, "start_line":10, "path":"src/0.py"}'
        return httpx.Response(200, json=value)
    with session(postgres_store, handler) as (tool, invoke, repo, trace):
        original = tool._round
        def crash_before_final(session_id, index, *args):
            if index == 3:
                raise Crash()
            return original(session_id, index, *args)
        tool._round = crash_before_final
        with pytest.raises(Crash):
            invoke()
        assert len(bodies) == 3 and len(repo.calls) == 1
        decisions = [e["metadata"] for e in trace.to_dict()["events"] if e["category"] == "retrieval_control"]
        assert [d["stagnant_batches"] for d in decisions] == [0, 1, 2]
        assert decisions[-1]["stop_retrieval"]
    with session(postgres_store, handler, run_id="restart") as (tool, invoke, repo, trace):
        final = invoke()
        assert "Retrieval stopped" in final["summary"]
        assert len(repo.calls) == 0
        assert len(bodies) == 4
        assert [t["function"]["name"] for t in bodies[-1]["tools"]] == ["submit_review"]
        assert "Retrieval is now closed" in bodies[-1]["messages"][-1]["content"]
        assert invoke() == final and len(bodies) == 4
    with postgres_store._connect() as conn:
        rows = conn.execute("SELECT frozen_request FROM side_effects ORDER BY created_at").fetchall()
    assert [r["frozen_request"] for r in rows] == bodies


def test_closed_retrieval_rejects_provider_source_call_before_persisting_success(postgres_store):
    from github_ai_review.side_effects import RetryableSideEffectError
    bodies = []
    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=response(tools=len(bodies) <= 4))
    with session(postgres_store, handler) as (tool, invoke, repo, trace):
        with pytest.raises(RetryableSideEffectError, match="not available"):
            invoke()
        assert len(repo.calls) == 1
        assert "Retrieval stopped" in invoke()["summary"]
        assert len(repo.calls) == 1
        assert bodies[-2] == bodies[-1]  # Failed final-only round is frozen.


def test_task_input_drift_is_rejected_before_new_requests(postgres_store):
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=response())
    with session(postgres_store, handler) as (tool, invoke, repo, trace):
        invoke()
        with pytest.raises(FrozenRequestMismatch):
            invoke({**CALL, "instructions": "changed without a revision"})
        assert len(requests) == 1


def budget_response(body, *, invalid=False):
    """Two independent novel calls per model round, not one-call/one-round."""
    closed = [t["function"]["name"] for t in body["tools"]] == ["submit_review"]
    value = response(tools=not closed)
    if not closed:
        round_index = sum(m["role"] == "assistant" for m in body["messages"])
        template = value["choices"][0]["message"]["tool_calls"][0]
        calls = []
        for j in range(2):
            call = deepcopy(template)
            call["id"] = f"read-{round_index}-{j}"
            call["function"]["arguments"] = json.dumps({"path": f"src/{round_index}-{j}.py",
                "start_line": -1 if invalid else 1, "end_line": 1, "revision": "head"})
            calls.append(call)
        value["choices"][0]["message"]["tool_calls"] = calls
    return value


def test_ten_batch_budget_survives_crash_and_failed_final_submission(postgres_store):
    from openai import InternalServerError
    from github_ai_review.side_effects import RetryableSideEffectError
    from tests.unit.test_tool_review import LineRepository
    bodies = []
    class Crash(BaseException):
        pass
    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if len(bodies) == 11:
            return httpx.Response(503, json={"error": {"message": "temporary outage"}})
        return httpx.Response(200, json=budget_response(body))
    with session(postgres_store, handler, repository=LineRepository()) as (tool, invoke, repo, trace):
        original = tool._round
        def crash_before_final(session_id, index, *args):
            if index == 10:
                raise Crash()
            return original(session_id, index, *args)
        tool._round = crash_before_final
        with pytest.raises(Crash):
            invoke()
        assert len(bodies) == 10 and len(repo.calls) == 20
        decisions = [e["metadata"] for e in trace.to_dict()["events"] if e["category"] == "retrieval_control"]
        assert [d["retrieval_rounds_used"] for d in decisions] == list(range(1, 11))
        assert all(not d["stop_retrieval"] for d in decisions[:-1])
        assert decisions[-1]["stop_reason"] == "retrieval_round_budget"
        assert decisions[-1]["retrieval_rounds_remaining"] == 0
    with session(postgres_store, handler, run_id="restart", repository=LineRepository()) as (tool, invoke, repo, trace):
        with pytest.raises(InternalServerError):
            invoke()
        # Existing recovery contract reconciles unknown provider outcomes first;
        # an unsupported lookup schedules resubmission, without an HTTP request.
        with pytest.raises(RetryableSideEffectError, match="provider_result_unrecoverable"):
            invoke()
        assert len(bodies) == 11 and repo.calls == []
        final = invoke()
        assert "10-round retrieval budget" in final["summary"]
        assert len(bodies) == 12 and repo.calls == []
        assert bodies[-2] == bodies[-1]  # Failed final-only request remains frozen.
        assert [t["function"]["name"] for t in bodies[-1]["tools"]] == ["submit_review"]
        assert invoke() == final and len(bodies) == 12


def test_invalid_queries_consume_batches_and_cannot_bypass_chunk_budget(postgres_store):
    bodies = []
    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        return httpx.Response(200, json=budget_response(body, invalid=True))
    with session(postgres_store, handler) as (tool, invoke, repo, trace):
        assert "10-round retrieval budget" in invoke()["summary"]
        assert len(bodies) == 11 and repo.calls == []
        errors = [e for e in trace.to_dict()["events"] if e["category"] == "tool"]
        assert len(errors) == 20 and all(e["status"] == "error" for e in errors)


def test_pr_aggregation_does_not_inherit_chunk_round_limit(postgres_store):
    from tests.unit.test_tool_review import LineRepository
    bodies = []
    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        return httpx.Response(200, json=response() if len(bodies) == 12 else budget_response(body))
    with session(postgres_store, handler, repository=LineRepository()) as (tool, invoke, repo, trace):
        assert invoke({**CALL, "name": "pr_review_report"}) == {"summary": "reviewed source"}
        assert len(bodies) == 12 and len(repo.calls) == 22
        assert len(bodies[-1]["tools"]) == 4


@pytest.mark.parametrize("arguments,diagnostic", [
    ('{"summary":', "JSON syntax error"),
    ('{"summary":7}', "keyword=type"),
    ('{}', "keyword=required"),
    ('{"summary":"ok","PRIVATE_VALUE":"PRIVATE_SECRET"}', "keyword=additionalProperties"),
])
def test_strict_output_still_validates_locally_with_safe_diagnostics(postgres_store, arguments, diagnostic):
    from github_ai_review.side_effects import RetryableSideEffectError
    bodies = []
    def handler(request):
        assert request.url.path == "/beta/chat/completions"
        bodies.append(json.loads(request.content))
        value = response()
        if len(bodies) == 1:
            value["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = arguments
        return httpx.Response(200, json=value)
    with session(postgres_store, handler) as (tool, invoke, repo, trace):
        with pytest.raises(RetryableSideEffectError, match=diagnostic):
            invoke()
        assert invoke() == {"summary": "reviewed source"}
        assert bodies[0] == bodies[1]
        public = json.dumps(trace.to_dict())
        assert "PRIVATE_SECRET" not in public and "PRIVATE_VALUE" not in public
        assert "validation_error" in public and "submission_sha256" in public


def test_final_submission_cannot_execute_source_calls_in_same_response(postgres_store):
    from github_ai_review.side_effects import RetryableSideEffectError
    def handler(request):
        value = response()
        value["choices"][0]["message"]["tool_calls"].extend(
            response(tools=True)["choices"][0]["message"]["tool_calls"])
        return httpx.Response(200, json=value)
    with session(postgres_store, handler) as (tool, invoke, repo, trace):
        with pytest.raises(RetryableSideEffectError, match="standalone submit_review"):
            invoke()
        assert repo.calls == []


def test_crash_after_final_submission_replays_without_http(postgres_store):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=response())
    class Crash(BaseException):
        pass
    with session(postgres_store, handler) as (tool, invoke, repo, trace):
        original = tool._round
        def crash_after_saved(*args):
            original(*args)
            raise Crash()
        tool._round = crash_after_saved
        with pytest.raises(Crash):
            invoke()
    with session(postgres_store, handler, run_id="restart") as (tool, invoke, repo, trace):
        assert invoke() == {"summary": "reviewed source"}
    assert len(calls) == 1


def test_temporary_source_failure_is_not_persisted_as_success(postgres_store):
    from github_ai_review.source_tools import SourceToolError
    class FlakyRepository(Repository):
        def read_source(self, **kwargs):
            if not self.calls:
                self.calls.append(kwargs)
                raise SourceToolError("git_timeout", "Temporary read timeout")
            return super().read_source(**kwargs)
    bodies = []
    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=response(tools=len(bodies) == 1))
    repo = FlakyRepository()
    with session(postgres_store, handler, repository=repo) as (tool, invoke, repo, trace):
        with pytest.raises(ConnectionError):
            invoke()
        assert invoke() == {"summary": "reviewed source"}
        assert len(bodies) == 2  # Never redo the completed first model round.
        assert len(repo.calls) == 2


def test_real_window_wires_chunk_and_pr_tools_but_not_window_tools(postgres_store, tmp_path, source_repo):
    from argparse import Namespace
    from evals.business.execute import execute_window
    from tests.support.review_fakes import FakeLLM
    head, base = source_repo["head"], source_repo["base"]
    event = {"id": "commit-" + head, "commit": head, "parent": base,
        "integrated_at": "2024-03-05T12:00:00Z", "subject": "Change parser (#1)",
        "pr": {"number": 1, "author": {"login": "alice", "identity_status": "known"},
               "created_at": "2024-03-01T12:00:00Z", "url": "https://example.invalid/1"},
        "changed_paths": ["src/pipeline.py"]}
    data = {"dataset_id": "offline", "repository": "fixture/repo", "events": [event],
        "window": {"id": "dev-mar", "start": "2024-03-01T00:00:00Z", "end": "2024-04-01T00:00:00Z"},
        "cutoff_commit": head, "task": "Review integrations"}
    files = {event["id"]: [{"filename": "src/pipeline.py", "status": "modified", "additions": 1,
        "deletions": 1, "changes": 2, "has_text_hunks": True, "patch": "@@ -4 +4 @@\n-        return data\n+        return data + 'head'"}]}
    args = Namespace(review_source_tools=True, review_model="deepseek-flash", llm_provider="deepseek",
        llm_max_output_tokens=393216, llm_reasoning_effort="high", max_chunk_chars=12000,
        pr_review_workers=1, chunk_review_workers=1, max_review_retries=0, max_failed_review_tasks=2,
        review_retry_base_seconds=0, review_attempt_timeout_seconds=0)
    bodies = []
    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        payload = json.loads(body["messages"][1]["content"])
        source_tools = len(body.get("tools", [])) == 4
        if source_tools and len(body["messages"]) == 2:
            value = response(tools=True)
            value["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps({
                "path": "src/pipeline.py", "start_line": 1, "end_line": 8, "revision": "head"})
        else:
            value = response()
            if source_tools:
                name = "chunk_review" if "chunk" in payload else "pr_review_report"
                result = FakeLLM().complete_json(name=name, schema={}, instructions="", payload=payload, max_output_tokens=1)
            else:
                result = {"window_id": "dev-mar", "summary": "Complete", "findings": [], "limitations": []}
            value["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps(result)
        return httpx.Response(200, json=value)
    with session(postgres_store, handler) as (tool, invoke, repo, trace):
        run = tool.versions.run
        result = execute_window(data, files, {}, args, tool.delegate, tmp_path / "result",
                                checkpoint_run=run, source_repository=source_repo["path"])
        assert result["execution_completed"] is True
        assert result["coverage"]["tool_calls"] == 2
        assert len(result["trace"]["tool_evidence"]) == 2
        assert "PRIVATE_PROVIDER_CONTINUATION" not in json.dumps(result)
        assert len(bodies) == 5 and len(bodies[-1]["tools"]) == 1
        assert all(json.loads(b["messages"][1]["content"])["tool_scope"]["head"] == head for b in bodies[:-1])
        assert "DIRTY_WORKTREE_SECRET" not in json.dumps(bodies)
        assert execute_window(data, files, {}, args, tool.delegate, tmp_path / "result",
                              checkpoint_run=run, source_repository=source_repo["path"]) == result
        assert len(bodies) == 5
