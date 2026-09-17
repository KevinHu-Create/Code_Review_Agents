from github_ai_review.nodes import _select_all_reviewable_chunk_ids

def test_select_all_reviewable_chunk_ids_keeps_all_chunks_in_priority_order() -> None:
    selected = _select_all_reviewable_chunk_ids(
        ranked_items=[
            {"chunk_id": "b", "score": 0.9},
            {"chunk_id": "a", "score": 0.4},
        ],
        chunks_by_id={"a": {}, "b": {}, "c": {}},
    )

    assert selected == ["b", "a", "c"]
