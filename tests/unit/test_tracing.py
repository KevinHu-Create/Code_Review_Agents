from types import SimpleNamespace

import pytest

from github_ai_review.tracing import ReviewRunTrace, extract_usage


def test_review_run_trace_aggregates_latency_tokens_and_cost() -> None:
    trace = ReviewRunTrace(run_id="run-1", input_cost_per_1m=2.5, output_cost_per_1m=10.0)

    trace.record_event(
        category="llm",
        name="chunk_review",
        status="success",
        latency_ms=120,
        usage={"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200},
        estimated_cost_usd=trace.estimate_llm_cost(input_tokens=1000, output_tokens=200),
    )
    trace.record_event(category="github", name="get_change_files", status="success", latency_ms=80)

    payload = trace.finish(status="success", metrics={"reviewed_prs": 1})

    assert payload["aggregate"]["llm_latency_ms"] == 120
    assert payload["aggregate"]["github_latency_ms"] == 80
    assert payload["aggregate"]["total_tokens"] == 1200
    assert payload["aggregate"]["estimated_cost_usd"] == 0.0045
    assert payload["metrics"]["reviewed_prs"] == 1


@pytest.mark.parametrize("usage", [
    {"input_tokens": 12, "output_tokens": 8},
    {"prompt_tokens": 12, "completion_tokens": 8},
    SimpleNamespace(prompt_tokens=12, completion_tokens=8),
])
def test_extract_usage_supports_both_api_protocols(usage):
    assert extract_usage(SimpleNamespace(usage=usage)) == {
        "input_tokens": 12, "output_tokens": 8, "total_tokens": 20}


def test_chat_usage_from_polled_json_and_missing_usage():
    assert extract_usage({"usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}}) == {
        "input_tokens": 7, "output_tokens": 3, "total_tokens": 10}
    assert extract_usage({}) == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
