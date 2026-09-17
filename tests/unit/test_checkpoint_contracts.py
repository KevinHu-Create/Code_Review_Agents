from copy import deepcopy
import pytest
from github_ai_review.nodes import _review_replay_policy
from github_ai_review.persistence import CheckpointIntegrityError, _strict_checkpoint_json

def test_review_replay_policy_requires_frozen_inputs_and_known_steps():
    state = {"context": {"repository": {"readme": "fixed"}}, "_runtime": {"review_plan": {"selected_candidates": [{"files": [{"patch": "+fixed"}]}]}}}
    for step in ("pr_review", "user_window_aggregation", "export"):
        policy = _review_replay_policy(step, state)
        assert policy.mode == "safe"
        assert set(policy.input_digests) == {"context", "_runtime"}
    for step in ("build_repo_context", "pr_planning", "unknown-special-task"):
        assert _review_replay_policy(step, state).mode == "blocked"
    unfrozen = deepcopy(state)
    unfrozen["_runtime"]["review_plan"]["selected_candidates"][0].pop("files")
    assert _review_replay_policy("pr_review", unfrozen).mode == "blocked"


@pytest.mark.parametrize("content", [b'{', b'\xff', b'NaN', b'Infinity'])
def test_invalid_json_never_turns_into_a_default_state(content):
    with pytest.raises(CheckpointIntegrityError, match="Invalid JSON"):
        _strict_checkpoint_json(content, "checkpoint", "channel")
