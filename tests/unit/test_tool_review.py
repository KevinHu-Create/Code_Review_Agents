"""Bounded source deliveries and explicit truncation, without provider calls."""
import json
import pytest

from github_ai_review.tool_review import BoundedSourceRegistry, TOOL_POLICY
from tests.unit.test_review_tools import Repository


def test_read_window_clips_instead_of_rejecting_and_has_separate_chunk_round_budget():
    repo = Repository()
    registry = BoundedSourceRegistry(repo)
    registry.call("read_source", {"path": "src/0.py"})
    assert repo.calls[0]["end_line"] == 200
    clipped = registry.call("read_source", {"path": "src/0.py", "end_line": 500})
    assert clipped["status"] == "ok" and repo.calls[-1]["end_line"] == 200
    assert clipped["result"]["read_window"]["range_clipped"]
    assert clipped["result"]["truncated"]
    assert TOOL_POLICY["total_call_budget"] is TOOL_POLICY["total_round_budget"] is None
    assert TOOL_POLICY["retrieval_round_budget_by_stage"] == {"chunk_review": 10}


def test_source_delivery_bound_and_search_limit_are_visible():
    repo = Repository("line = '" + "x" * 100 + "'\n" * 2, count=40)
    registry = BoundedSourceRegistry(repo)
    value = registry.call("search_repository", {"query": "line", "max_results": 100})
    assert repo.calls[0]["max_results"] == 5
    assert len(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))) <= 8000
    assert "elapsed_ms" not in value
    assert registry.call("read_source", {"path": "x", "revision": "future"})["status"] == "error"


def test_deepseek_registration_uses_beta_strict_subset():
    schemas = BoundedSourceRegistry(Repository()).chat_completions_tools()
    assert len(schemas) == 3
    assert all(t["function"]["strict"] for t in schemas)
    assert schemas[0]["function"]["parameters"]["properties"]["end_line"]["type"] == "integer"
    assert schemas[1]["function"]["parameters"]["properties"]["max_results"]["maximum"] == 5


def test_strict_schema_compiles_all_review_outputs_without_changing_local_schema():
    from copy import deepcopy
    from github_ai_review.openai_client import deepseek_strict_schema
    from github_ai_review.review_schemas import CHUNK_REVIEW_SCHEMA, PR_REVIEW_SCHEMA, USER_REPORT_SCHEMA
    from evals.business.execute import WINDOW_FINDING_SCHEMA
    for schema in (CHUNK_REVIEW_SCHEMA, PR_REVIEW_SCHEMA, USER_REPORT_SCHEMA, WINDOW_FINDING_SCHEMA):
        original = deepcopy(schema)
        compiled = deepseek_strict_schema(schema)
        assert schema == original
        assert compiled['additionalProperties'] is False
        assert set(compiled['required']) == set(compiled['properties'])
    with pytest.raises(ValueError, match="Unsupported"):
        deepseek_strict_schema({"type": ["integer", "null"]})
    with pytest.raises(ValueError, match="Unsupported"):
        deepseek_strict_schema({"type": "string", "not": {}})
    assert deepseek_strict_schema({"type": "array", "items": {"type": "string", "minLength": 1},
                                   "uniqueItems": True, "minItems": 1, "maxItems": 3}) == {
        "type": "array", "items": {"type": "string"}}


def test_review_prompts_include_conditional_preexisting_and_context_scope():
    from github_ai_review.prompts import CHUNK_REVIEW_INSTRUCTIONS, PR_AGGREGATE_INSTRUCTIONS
    from evals.business.execute import WINDOW_AGGREGATE_INSTRUCTIONS
    for prompt in (CHUNK_REVIEW_INSTRUCTIONS, PR_AGGREGATE_INSTRUCTIONS, WINDOW_AGGREGATE_INSTRUCTIONS):
        assert "pre-existing" in prompt and "conditional" in prompt
        assert "CI" in prompt
        assert "F011" not in prompt and "finished_time" not in prompt  # No development answers.
    assert "entry point" in CHUNK_REVIEW_INSTRUCTIONS


def test_chunk_prompt_checks_contracts_with_existing_evidence_before_retrieval():
    from github_ai_review.prompts import CHUNK_REVIEW_INSTRUCTIONS
    prompt = " ".join(CHUNK_REVIEW_INSTRUCTIONS.lower().split())
    # Instruction contract only; not a semantic model-quality assertion.
    for required in ("behavior constraints", "completion conditions", "resource boundaries",
                     "state lifetime", "permitted/prohibited side effects", "counterexample check",
                     "creation -> use -> mutation -> destruction -> recreation",
                     "check -> execution -> allocation -> rejection", "input producer -> consumer",
                     "not a mandatory retrieval checklist", "could materially change",
                     "grounded conditional concern", "do not keep scanning for certainty",
                     "switches, wraps, or enables a call path", "check both sides",
                     "the selected implementation and the caller's control flow, even if unchanged",
                     "correct dispatch does not prove correct behavior", "use existing evidence",
                     "retrieve only to resolve a specific gap"):
        assert required in prompt


def test_tool_instructions_allow_direct_submission_and_question_scoped_batches():
    from github_ai_review.tool_review import TOOL_INSTRUCTIONS
    prompt = " ".join(TOOL_INSTRUCTIONS.lower().split())
    for required in ("tools are optional", "submit_review directly without source calls",
                     "entire supplied chunk", "existing evidence first", "missing fact",
                     "batch independent necessary", "do not add speculative calls",
                     "new source lines alone do not justify another call",
                     "do not wait for the automatic no-progress stop"):
        assert required in prompt
    assert TOOL_POLICY["total_call_budget"] is TOOL_POLICY["total_round_budget"] is None
    assert TOOL_POLICY["no_progress_batches_to_stop"] == 2


def test_counterexample_check_names_boundary_cases_without_adding_retrieval_or_answers():
    from github_ai_review.prompts import CHUNK_REVIEW_INSTRUCTIONS
    prompt = " ".join(CHUNK_REVIEW_INSTRUCTIONS.lower().split())
    # A prompt contract, not proof of better recall on development findings.
    step = prompt.split("2. before a material safety claim", 1)[1].split("3. follow only", 1)[0]
    for required in ("explicit termination condition", "resource-limit check",
                     "empty input", "zero values", "just below, at, and just above",
                     "where applicable to the visible contract", "actual execution order",
                     "when the guard is evaluated", "allocation or side effect",
                     "intended completion condition or resource bound",
                     "unverified external contract", "rather than assuming safety or failure",
                     "already available evidence first", "not a request for additional tools",
                     "or a written walkthrough"):
        assert required in step
    for answer in ("f002", "f003", "f016", "f022", "brotli", "max_size", "scrapy",
                   "slot eviction", "list-only", "pr-6261"):
        assert answer not in prompt
    assert "compress wording, not coverage" in prompt


def test_review_inclusion_is_not_a_new_regression_gate():
    from github_ai_review.prompts import CHUNK_REVIEW_INSTRUCTIONS, PR_AGGREGATE_INSTRUCTIONS, AGGREGATE_INSTRUCTIONS
    from evals.business.execute import WINDOW_AGGREGATE_INSTRUCTIONS
    # Contract checks only; the real-model targeted diagnostic tests adherence.
    for prompt in (CHUNK_REVIEW_INSTRUCTIONS, PR_AGGREGATE_INSTRUCTIONS,
                   AGGREGATE_INSTRUCTIONS, WINDOW_AGGREGATE_INSTRUCTIONS):
        normalized = " ".join(prompt.lower().split())
        assert '"behavior unchanged" answers the regression question only' in normalized
        assert "pre-existing, unchanged, conditional or untriggered" in normalized
        assert "findings" in normalized and "summar" in normalized
        for answer in ("F012", "finished_time", "brotli", "dev-mar", "download_slot"):
            assert answer not in prompt
    assert "Promote a supported concern" in PR_AGGREGATE_INSTRUCTIONS
    assert "not a request for additional tools" in CHUNK_REVIEW_INSTRUCTIONS
    assert "do not silently endorse the exclusion or fabricate lineage" in WINDOW_AGGREGATE_INSTRUCTIONS


def test_aggregation_prompts_reconcile_objects_without_merging_distinct_causes():
    from github_ai_review.prompts import PR_AGGREGATE_INSTRUCTIONS, AGGREGATE_INSTRUCTIONS
    from evals.business.execute import WINDOW_AGGREGATE_INSTRUCTIONS
    # Instruction contracts only: these assertions do not measure model quality.
    for prompt in (PR_AGGREGATE_INSTRUCTIONS, AGGREGATE_INSTRUCTIONS,
                   WINDOW_AGGREGATE_INSTRUCTIONS):
        normalized = " ".join(prompt.lower().split())
        for required in ("concern object", "object grouping is not a finding merge key",
                         "independent", "unsupported claim", "majority vote",
                         "not proof of safety", "existing", "schema"):
            assert required in normalized
    assert "creation" in PR_AGGREGATE_INSTRUCTIONS
    assert "chunk IDs" in PR_AGGREGATE_INSTRUCTIONS
    assert "no source tools or raw chunk inputs" in WINDOW_AGGREGATE_INSTRUCTIONS
    assert "earlier concern" in WINDOW_AGGREGATE_INSTRUCTIONS
    assert "limitations" in WINDOW_AGGREGATE_INSTRUCTIONS


def test_compact_report_style_preserves_concern_eligibility_and_lineage():
    from github_ai_review.prompts import CHUNK_REVIEW_INSTRUCTIONS, PR_AGGREGATE_INSTRUCTIONS, AGGREGATE_INSTRUCTIONS
    from evals.business.execute import WINDOW_AGGREGATE_INSTRUCTIONS
    from github_ai_review.review_schemas import CHUNK_REVIEW_SCHEMA, PR_REVIEW_SCHEMA, USER_REPORT_SCHEMA
    from evals.business.execute import WINDOW_REPORT_SCHEMA
    # Prompt contract only: real-model brevity and finding coverage need a new run.
    for prompt in (CHUNK_REVIEW_INSTRUCTIONS, PR_AGGREGATE_INSTRUCTIONS,
                   AGGREGATE_INSTRUCTIONS, WINDOW_AGGREGATE_INSTRUCTIONS):
        normalized = " ".join(prompt.lower().split())
        for rule in ("use concise json", "compress wording, not coverage",
                     "1-3 short sentences", "style targets, not hard length limits",
                     "never drop an independent concern", "necessary condition",
                     "decisive reference or uncertainty", "do not merge distinct concerns"):
            assert rule in normalized
        assert "conditional" in normalized and "pre-existing" in normalized
    assert "not a second copy of the findings" in CHUNK_REVIEW_INSTRUCTIONS
    assert "not a request for additional retrieval" in CHUNK_REVIEW_INSTRUCTIONS
    assert "not a tutorial" in PR_AGGREGATE_INSTRUCTIONS
    assert "all required child_finding_ids and source_event_ids" in WINDOW_AGGREGATE_INSTRUCTIONS
    for schema in (CHUNK_REVIEW_SCHEMA, PR_REVIEW_SCHEMA, USER_REPORT_SCHEMA, WINDOW_REPORT_SCHEMA):
        # Never turn brevity into schema failures/retries or truncate findings.
        assert '"maxLength"' not in json.dumps(schema)
        assert '"maxItems"' not in json.dumps(schema["properties"]["findings"])


def delivered(first, last, *, sha="a", path="src.py", **updates):
    result = {"repo": "fixture", "sha": sha, "matches": [{"path": path,
        "start_line": first, "end_line": last,
        "code": "".join(f"line {n}\n" for n in range(first, last + 1))}],
        "truncated": False, "delivery_truncated": False, "coverage": {"complete": True}}
    result.update(updates)
    return {"status": "ok", "name": "read_source", "result": result}


def test_overlap_is_diagnostic_only_and_retains_novel_evidence():
    from github_ai_review.evidence_progress import EvidenceProgress
    progress = EvidenceProgress()
    progress.finish_batch([progress.observe(delivered(1, 100), "first")])
    decision = progress.finish_batch([progress.observe(delivered(1, 120), "extended")])
    assert decision["overlap_ratio"] == 100 / 120
    assert decision["new_source_lines"] == 20
    assert "high_overlap" not in decision
    assert "overlap_warning_threshold" not in TOOL_POLICY
    assert not decision["stop_retrieval"]
    assert progress.finish_batch([progress.observe(delivered(1, 120), "repeated")])["stagnant_batches"] == 1
    assert progress.finish_batch([progress.observe(delivered(121, 125), "new")])["stagnant_batches"] == 0


def test_identity_distinguishes_versions_paths_lines_and_changed_content():
    from github_ai_review.evidence_progress import EvidenceProgress
    progress = EvidenceProgress()
    for key, evidence in enumerate((delivered(1, 2), delivered(1, 2, sha="b"),
                                    delivered(1, 2, path="other.py"), delivered(3, 4))):
        assert progress.observe(evidence, str(key))["new_source_lines"] == 2
    changed = delivered(1, 2)
    changed["result"]["matches"][0]["code"] = "different\nline 2\n"
    assert progress.observe(changed, "changed")["new_source_lines"] == 1


def test_new_complete_empty_query_is_progress_but_repeating_it_is_not():
    from github_ai_review.evidence_progress import EvidenceProgress
    progress = EvidenceProgress()
    empty = delivered(1, 1, matches=[])
    empty["name"] = "search_repository"
    assert progress.observe(empty, "first")["new_negative_queries"] == 1
    for key in ("first", "first"):
        decision = progress.finish_batch([progress.observe(empty, key)])
    assert decision["stop_retrieval"]
    progress = EvidenceProgress()
    for key in ("one", "two", "three"):
        assert not progress.finish_batch([progress.observe(empty, key)])["stop_retrieval"]


def test_truncated_empty_delivery_and_errors_are_not_new_negative_evidence():
    from github_ai_review.evidence_progress import EvidenceProgress
    progress = EvidenceProgress()
    clipped = delivered(1, 1, matches=[], delivery_truncated=True)
    clipped["name"] = "search_repository"
    assert progress.observe(clipped, "clipped")["new_negative_queries"] == 0
    assert progress.observe({"status": "error", "result": None}, "error")["error_or_incomplete"] == 1
    for _ in range(4):
        decision = progress.finish_batch([progress.observe(clipped, "clipped")])
        assert not decision["stop_retrieval"] and not decision["progress_comparable"]
    cached = progress.observe({"status": "already_delivered"}, "clipped")
    assert cached["error_or_incomplete"] == 1


def test_only_delivered_lines_count_and_replay_cache_respects_prior_delivery():
    from github_ai_review.evidence_progress import EvidenceProgress
    progress = EvidenceProgress()
    evidence = delivered(1, 4)
    evidence["result"]["matches"][0]["end_line"] = 2
    assert progress.observe(evidence, "query")["new_source_lines"] == 2
    repeated = progress.observe({"status": "already_delivered"}, "query")
    assert repeated["repeated_source_lines"] == 2 and repeated["new_source_lines"] == 0


def test_query_identity_normalizes_defaults_whitespace_and_key_order():
    registry = BoundedSourceRegistry(Repository())
    assert registry.query_key({}, "read_source", '{"path":"src.py"}') == registry.query_key(
        {}, "read_source", '{ "revision":"head", "end_line":200,"path":"src.py","start_line":1}')
    assert registry.query_key({}, "search_repository", {"query": "x", "max_results": 20}) == registry.query_key(
        {}, "search_repository", {"query": "x", "max_results": 5})


class LineRepository(Repository):
    def __init__(self, total=600, width=15):
        super().__init__()
        self.total, self.width = total, width

    def read_source(self, **kwargs):
        from github_ai_review.source_tools import SourceToolError
        first, last = kwargs["start_line"], kwargs["end_line"]
        if last < first or first > self.total:
            raise SourceToolError("invalid_range", "Invalid source range")
        value = super().read_source(**kwargs)
        last = min(last, self.total)
        value["matches"] = [{"path": kwargs["path"], "start_line": first, "end_line": last,
            "total_lines": self.total,
            "code": "".join(f"line {n} " + "x" * self.width + "\n" for n in range(first, last + 1))}]
        return value


@pytest.mark.parametrize("end", [250, 400, 500])
def test_oversized_ranges_deliver_prefix_without_limit_probing(end):
    registry = BoundedSourceRegistry(LineRepository())
    result = registry.call("read_source", {"path": "x", "start_line": 50, "end_line": end})
    assert result["status"] == "ok"
    body = result["result"]
    assert (body["matches"][0]["start_line"], body["matches"][0]["end_line"]) == (50, 249)
    assert body["read_window"]["requested_end_line"] == end
    assert body["read_window"]["next_start_line"] == 250
    assert body["read_window"]["range_clipped"] and body["truncated"]
    assert not body["delivery_truncated"]


def test_character_clipping_continues_from_actual_delivery_and_metadata_fits_budget():
    registry = BoundedSourceRegistry(LineRepository(width=150))
    result = registry.call("read_source", {"path": "x", "start_line": 50, "end_line": 500})
    assert len(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))) <= 8000
    body = result["result"]
    last = body["matches"][0]["end_line"]
    assert 50 < last < 249 and body["delivery_truncated"]
    assert body["read_window"]["next_start_line"] == last + 1
    following = registry.call("read_source", {"path": "x", "start_line": last + 1, "end_line": 500})
    assert following["result"]["matches"][0]["start_line"] == last + 1
    assert registry.query_key({}, "read_source", {"path": "x", "end_line": 200}) != registry.query_key(
        {}, "read_source", {"path": "x", "end_line": 500})


def test_short_reads_eof_and_invalid_ranges_are_not_expanded_or_hidden():
    registry = BoundedSourceRegistry(LineRepository(total=80))
    exact = registry.call("read_source", {"path": "x", "start_line": 10, "end_line": 20})["result"]
    assert exact["matches"][0]["end_line"] == 20
    assert exact["read_window"]["next_start_line"] is None
    assert not exact["read_window"]["range_clipped"]
    eof = registry.call("read_source", {"path": "x", "start_line": 10, "end_line": 500})["result"]
    assert eof["matches"][0]["end_line"] == 80
    assert eof["read_window"]["next_start_line"] is None
    assert registry.call("read_source", {"path": "x", "start_line": 50, "end_line": 20})["error"]["code"] == "invalid_range"
    assert registry.call("read_source", {"path": "x", "start_line": -1, "end_line": 20})["status"] == "error"


def test_clipped_replay_is_incomplete_and_never_proves_no_remaining_evidence():
    from github_ai_review.evidence_progress import EvidenceProgress
    registry = BoundedSourceRegistry(LineRepository())
    progress = EvidenceProgress()
    args = {"path": "x", "start_line": 1, "end_line": 500}
    key = registry.query_key({}, "read_source", args)
    progress.finish_batch([progress.observe(registry.call("read_source", args), key)])
    for _ in range(3):
        decision = progress.finish_batch([progress.observe({"status": "already_delivered"}, key)])
        assert not decision["stop_retrieval"] and not decision["progress_comparable"]
