"""Real discovery + source publication/version boundary, without external APIs."""
from collections import Counter

import pytest

import github_ai_review.nodes as nodes
from github_ai_review.github_service import GitHubChangeService
from github_ai_review.pr_discovery import IncompletePRDiscovery, PR_DISCOVERY_CONTRACT
from tests.support.github_api_fakes import GitHubPages, pull
from tests.support.review_fakes import FakeLLM, FakeService, args_for


class DiscoveryService(GitHubChangeService):
    def clone(self):
        return self

    def get_change_files(self, number):
        return []

    get_readme = FakeService.get_readme
    get_repository_tree = FakeService.get_repository_tree


class CountingLLM(FakeLLM):
    def __init__(self):
        self.calls = Counter()

    def complete_json(self, **kwargs):
        self.calls[kwargs["name"]] += 1
        result = super().complete_json(**kwargs)
        if kwargs["name"] == "pr_review_report":
            result["pr_number"] = kwargs["payload"]["pull_request"]["number"]
        return result


def test_partial_discovery_is_not_frozen_or_sent_to_review(tmp_path, postgres_store, postgres_url):
    def fault(url, params, body, request):
        if params["page"] == 2:
            body["incomplete_results"] = True
    session = GitHubPages([pull(n) for n in range(1, 151)], fault)
    service, llm = DiscoveryService("owner/repo", session=session), CountingLLM()
    args = args_for(tmp_path, postgres_store, postgres_url, limit=None,
                    after="2026-06-01", before="2026-07-01")
    with pytest.raises(IncompletePRDiscovery):
        nodes.UserLLMReviewNode(service, args, llm).run()
    assert not llm.calls
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT count(*) AS n FROM review_task_heads WHERE task_id='source:search'").fetchone()["n"] == 0
        assert connection.execute("SELECT count(*) AS n FROM checkpoint_writes").fetchone()["n"] == 0
        assert connection.execute("SELECT count(*) AS n FROM side_effects").fetchone()["n"] == 0


def test_new_discovery_contract_does_not_resume_a_legacy_truncated_snapshot(
    tmp_path, postgres_store, postgres_url, monkeypatch
):
    session = GitHubPages([pull(n) for n in range(1, 4)])
    service, llm = DiscoveryService("owner/repo", session=session), CountingLLM()
    args = args_for(tmp_path, postgres_store, postgres_url,
                    after="2026-06-01", before="2026-07-01")
    contract = nodes._workflow_frozen_request
    def legacy_contract(**kwargs):
        frozen = contract(**kwargs)
        frozen.pop("pr_discovery_contract")
        return frozen
    # Persist a completed legacy workflow with an incomplete discovery list.
    with monkeypatch.context() as old:
        old.setattr(nodes, "_workflow_frozen_request", legacy_contract)
        old.setattr(service, "search_changes", lambda *a, **kw: [service._normalize_pr(pull(1))])
        first = nodes.UserLLMReviewNode(service, args, llm).run()
    assert len(first["state"]["artifacts"]["pr_reviews"]) == 1

    second = nodes.UserLLMReviewNode(service, args, llm).run()
    assert {item["pull_request"]["number"] for item in second["state"]["artifacts"]["pr_reviews"]} == {1, 2, 3}
    assert second["state"]["execution"]["checkpoint"]["resumed"] is False
    assert first["state"]["input"]["request_digest"] != second["state"]["input"]["request_digest"]
    policy = second["state"]["plan"]["review_plan"]["selection_policy"]
    assert policy["discovery_contract"] == PR_DISCOVERY_CONTRACT
    before, api_calls = llm.calls.copy(), len(session.calls)
    third = nodes.UserLLMReviewNode(service, args, llm).run()
    assert third["state"]["execution"]["checkpoint"]["resumed"] is True
    assert third["report"] == second["report"]
    assert llm.calls == before and len(session.calls) == api_calls
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT count(DISTINCT request_digest) AS n FROM checkpoints").fetchone()["n"] == 2
