"""Tool boundary, delivery-budget and provider-dispatch contracts."""
from __future__ import annotations

from copy import deepcopy
import json
import threading

import pytest

from github_ai_review.review_tools import ReviewToolRegistry, ToolExecutionNode
from github_ai_review.source_tools import SourceToolError


class Repository:
    def __init__(self, code="return 1", *, count=1):
        self.calls = []
        self.result = {"repo": "fixture/repo", "sha": "a" * 40, "revision": "head",
                       "matches": [{"path": f"src/{i}.py", "start_line": 10,
                                    "end_line": 10 + len(code.splitlines()) - 1, "code": code}
                                   for i in range(count)],
                       "truncated": False, "warnings": [], "coverage": {"complete": True}}

    def read_source(self, **kwargs):
        self.calls.append(kwargs)
        return deepcopy(self.result)

    search_repository = read_source
    query_symbol = read_source


def test_native_registration_is_strict_and_provider_neutral():
    registry = ReviewToolRegistry(Repository())
    responses = registry.responses_tools()
    assert {tool["name"] for tool in responses} == {"read_source", "search_repository", "query_symbol"}
    for tool in responses:
        assert tool["strict"] is True
        assert tool["parameters"]["additionalProperties"] is False
        assert set(tool["parameters"]["required"]) == set(tool["parameters"]["properties"])
        assert not {"repository", "repo", "sha", "head_sha"} & set(tool["parameters"]["properties"])
    assert registry.chat_completions_tools()[0]["function"]["name"] == "read_source"
    responses[0]["parameters"]["properties"].clear()
    assert registry.responses_tools()[0]["parameters"]["properties"]


@pytest.mark.parametrize("name,args", [
    ("shell", {}), ("read_source", {"path": "ok.py", "sha": "b" * 40}),
    ("read_source", {"path": "ok.py", "revision": "main"}),
    ("read_source", {"path": "ok.py", "start_line": True}),
    ("read_source", {"path": 3}), ("read_source", {}),
    ("search_repository", {"query": "x", "max_results": 0}),
    ("query_symbol", {"symbol": "x", "kind": "execute"}),
    ("read_source", "[1,2]"), ("read_source", "{"),
    ("search_repository", {"query": "x" * 257}),
])
def test_reject_invalid_calls_before_backend(name, args):
    backend = Repository()
    result = ReviewToolRegistry(backend).call(name, args)
    assert result["status"] == "error"
    assert result["result"] is None
    assert backend.calls == []


def test_defaults_and_structured_error():
    backend = Repository()
    result = ReviewToolRegistry(backend).call("read_source", '{"path":"src/app.py"}', "a")
    assert result["status"] == "ok"
    assert backend.calls == [{"path": "src/app.py", "revision": "head", "start_line": 1, "end_line": None}]
    class Missing(Repository):
        def read_source(self, **kwargs):
            raise SourceToolError("not_found", "Path does not exist in selected revision")
    assert ReviewToolRegistry(Missing()).call("read_source", {"path": "missing"})["error"]["code"] == "not_found"


def test_delivery_budget_truncates_only_whole_lines_with_exact_locations():
    code = "\n".join(f"line_{i} = " + "'" + "x" * 80 + "'" for i in range(100))
    backend = Repository(code, count=3)
    backend.result["matches"][0].update(code_truncated=False, symbol_end_line=109)
    registry = ReviewToolRegistry(backend, max_output_chars=2048)
    result = registry.call("read_source", {"path": "src/0.py"})
    assert len(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))) <= 2048
    assert result["result"]["delivery_truncated"] is True
    match = result["result"]["matches"][0]
    delivered = match["code"].splitlines()
    assert len(delivered) < 100
    assert delivered == code.splitlines()[:len(delivered)]
    assert match["end_line"] == 10 + len(delivered) - 1
    assert match["code_truncated"] is True
    assert backend.result["matches"][0]["code"] == code


def test_single_huge_line_is_omitted_instead_of_fabricating_complete_evidence():
    result = ReviewToolRegistry(Repository("x" * 8000), max_output_chars=2048).call("read_source", {"path": "x"})
    assert result["result"]["matches"] == []
    assert result["result"]["truncated"] is True


def test_clipping_preserves_exact_crlf_unicode_and_drops_clipped_away_hits():
    lines = ["value = 'a\u2028b'\r\n"] + ["\fvalue = '" + "x" * 100 + "'\r\n"] * 40
    backend = Repository("".join(lines))
    backend.result["matches"][0]["end_line"] = 50
    result = ReviewToolRegistry(backend, max_output_chars=2048).call("read_source", {"path": "x"})
    match = result["result"]["matches"][0]
    count = match["end_line"] - match["start_line"] + 1
    assert match["code"] == "".join(lines[:count])
    backend.result["matches"][0]["matched_line"] = 50
    result = ReviewToolRegistry(backend, max_output_chars=2048).call("search_repository", {"query": "x"})
    assert result["result"]["matches"] == []


def test_empty_result_is_valid_execution_but_no_evidence():
    result = ReviewToolRegistry(Repository(count=0)).call("query_symbol", {"symbol": "missing"})
    assert result["status"] == "ok"
    assert result["result"]["matches"] == []


def test_parallel_batches_keep_call_order_ids_and_enforce_session_budget():
    barrier = threading.Barrier(2)
    class Parallel(Repository):
        def read_source(self, **kwargs):
            barrier.wait(timeout=3)
            return super().read_source(**kwargs)
    backend = Parallel()
    node = ToolExecutionNode(ReviewToolRegistry(backend), max_workers=2, max_calls=2)
    calls = [{"call_id": f"call-{i}", "name": "read_source", "arguments": {"path": f"{i}.py"}} for i in range(3)]
    results = node.execute(calls)
    assert [r["call_id"] for r in results] == ["call-0", "call-1", "call-2"]
    assert [r["status"] for r in results] == ["ok", "ok", "error"]
    assert results[2]["error"]["code"] == "budget_exhausted"
    assert len(backend.calls) == 2
    assert len(node.trace) == 3
    assert node.execute([calls[0]])[0]["error"]["code"] == "duplicate_call_id"


def test_responses_round_and_chat_round_use_same_registered_dispatch():
    backend = Repository()
    node = ToolExecutionNode(ReviewToolRegistry(backend))
    response_items = [{"type": "reasoning", "id": "reasoning-1"},
                      {"type": "function_call", "call_id": "call-1", "name": "query_symbol",
                       "arguments": '{"symbol":"parse","kind":"definitions"}'}]
    unchanged = deepcopy(response_items)
    outputs = node.execute_responses_calls(response_items)
    assert response_items == unchanged
    assert len(outputs) == 1
    assert outputs[0]["type"] == "function_call_output"
    assert outputs[0]["call_id"] == "call-1"
    assert json.loads(outputs[0]["output"])["status"] == "ok"
    chat_outputs = node.execute_chat_calls([{"id": "call-2", "function": {
        "name": "read_source", "arguments": '{"path":"src/a.py"}'}}])
    assert chat_outputs[0]["role"] == "tool"
    assert chat_outputs[0]["tool_call_id"] == "call-2"
    assert len(backend.calls) == 2


def test_batch_missing_id_cannot_execute_and_fault_does_not_expose_host_paths():
    backend = Repository()
    node = ToolExecutionNode(ReviewToolRegistry(backend))
    assert node.execute([{"name": "read_source", "arguments": {"path": "a.py"}}])[0]["status"] == "error"
    assert backend.calls == []
    class Broken(Repository):
        def read_source(self, **kwargs):
            raise RuntimeError("/private/host/secret: internal failure")
    result = ReviewToolRegistry(Broken()).call("read_source", {"path": "a.py"})
    assert result["error"]["code"] == "execution_error"
    assert "/private" not in json.dumps(result)
