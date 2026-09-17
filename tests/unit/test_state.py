from github_ai_review.state import empty_review_state, exportable_state, merge_state


def test_merge_state_recursively_merges_namespaces_without_mutating_input() -> None:
    state = empty_review_state()
    state = merge_state(state, {"plan": {"ranked_prs": [1]}, "execution": {"attempts": {"count": 1}}})
    original = state

    merged = merge_state(state, {"execution": {"attempts": {"failed": 0}}, "report": {"final": {"status": "ok"}}})

    assert merged["plan"]["ranked_prs"] == [1]
    assert merged["execution"]["attempts"] == {"count": 1, "failed": 0}
    assert merged["report"]["final"]["status"] == "ok"
    assert "failed" not in original["execution"]["attempts"]


def test_exportable_state_returns_only_review_namespaces() -> None:
    state = merge_state(empty_review_state(), {"plan": {"selected": [1]}, "extra": {"debug": True}})

    exported = exportable_state(state)

    assert sorted(exported) == ["artifacts", "context", "execution", "input", "outputs", "plan", "report"]
    assert exported["plan"]["selected"] == [1]
    assert "extra" not in exported
