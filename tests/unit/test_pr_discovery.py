"""Full-set assertions, not just response length or the same-code baseline."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest
import requests

import github_ai_review.pr_discovery as discovery_module
from github_ai_review.github_service import GitHubChangeService
from github_ai_review.pr_discovery import IncompletePRDiscovery, PRDiscoveryLimitExceeded
from tests.support.github_api_fakes import GitHubPages, pull
from tests.support.review_fakes import args_for
from github_ai_review.nodes import ReviewPlanNode


def discover(rows, filters=None, limit=None, mutate=None):
    session = GitHubPages(rows, mutate)
    result = GitHubChangeService("owner/repo", session=session).search_changes(filters or {}, limit)
    return result, session


@pytest.mark.parametrize("count", [0, 1, 99, 100, 101, 150, 200, 1000, 1001, 2501])
def test_all_prs_are_returned_once_with_fixed_page_size(count):
    result, session = discover([pull(number) for number in range(1, count + 1)])
    assert [row["number"] for row in result] == list(range(1, count + 1))
    assert all(params["per_page"] == 100 for _, params in session.calls)
    if count > 1000:
        assert any("created:" in params.get("q", "") for _, params in session.calls)
        assert not any(url.endswith("/pulls") for url, _ in session.calls)


def test_limit_150_does_not_change_second_page_size_or_silently_truncate():
    rows = [pull(n) for n in range(1, 151)]
    result, session = discover(rows, limit=150)
    assert {row["number"] for row in result} == set(range(1, 151))
    assert session.calls[1][1]["page"] == 2
    assert session.calls[1][1]["per_page"] == 100
    with pytest.raises(PRDiscoveryLimitExceeded, match="151 PRs"):
        discover(rows + [pull(151)], limit=150)


@pytest.mark.parametrize("limit", [0, -1, True])
def test_invalid_safety_limits_fail_before_request(limit):
    session = GitHubPages([])
    with pytest.raises(ValueError):
        GitHubChangeService("owner/repo", session=session).search_changes({}, limit)
    assert session.calls == []


@pytest.mark.parametrize("status", ["all", "open", "closed", "merged"])
def test_split_preserves_original_scope_and_has_no_boundary_holes(status):
    # PR creation can precede the merge window by years: do not split merge
    # queries using the merge window as if it were the PR creation window.
    base = datetime(2019 if status == "merged" else 2026, 6, 1, tzinfo=timezone.utc)
    state = "open" if status == "open" else "closed"
    merged = None if status == "open" else "2026-06-02T12:00:00Z"
    rows = [pull(n, created=(base + timedelta(seconds=n)).isoformat(), state=state, merged=merged)
            for n in range(1, 1102)]
    rows.extend([pull(9001, owner="bob"), pull(9002, created="2026-07-01T00:00:00Z", merged="2026-07-01T00:00:00Z"),
                 pull(9003, created="2018-01-01T00:00:00Z", merged="2026-05-01T00:00:00Z")])
    result, session = discover(rows, {"status": status, "owner": "alice", "after": "2026-06-01", "before": "2026-07-01"})
    assert {row["number"] for row in result} == set(range(1, 1102))
    for _, params in session.calls:
        query = params["q"]
        assert "repo:owner/repo" in query and "author:alice" in query
        assert query.count("created:") <= 1
        if status == "merged":
            assert "is:merged" in query and "merged:2026-06-01..2026-06-30" in query


@pytest.mark.parametrize("window", [{}, {"after": "2026-06-01"}, {"before": "2026-07-01"}])
def test_open_ended_queries_can_split(window):
    result, _ = discover([pull(n) for n in range(1, 1002)], window)
    assert {row["number"] for row in result} == set(range(1, 1002))


def test_same_second_overflow_uses_repository_listing_and_exact_filters():
    rows = [pull(n, created="2019-01-01T00:00:00Z") for n in range(1, 1002)]
    rows += [pull(9001, created="2019-01-01T00:00:00Z", owner="bob"),
             pull(9002, created="2019-01-01T00:00:00Z", merged=None, state="open"),
             pull(9003, created="2019-01-01T00:00:00Z", merged="2026-07-01T00:00:00Z"),
             pull(9004, created="2019-01-01T00:00:00Z", merged="2026-05-31T23:59:59Z")]
    result, session = discover(rows, {"status": "merged", "author": "ALICE", "after": "2026-06-01", "before": "2026-07-01"})
    assert {row["number"] for row in result} == set(range(1, 1002))
    assert len([url for url, _ in session.calls if url.endswith("/pulls")]) == 11


def test_nested_dense_partition_can_fall_back_without_losing_adjacent_second():
    rows = [pull(n, created="2026-06-01T00:00:00Z") for n in range(1, 1002)]
    rows.append(pull(1002, created="2026-06-01T00:00:01Z"))
    result, _ = discover(rows)
    assert [row["number"] for row in result] == list(range(1, 1003))


def test_all_users_discovery_includes_authors_beyond_the_search_cap():
    rows = [pull(n, owner=f"author{n}") for n in range(1, 1102)]
    service = GitHubChangeService("owner/repo", session=GitHubPages(rows))
    users = service.discover_users({"owner": "ignored-for-author-discovery", "status": "merged"})
    assert set(users) == {f"author{n}" for n in range(1, 1102)}


@pytest.mark.parametrize("count", [150, 1001])
def test_discovered_set_becomes_the_complete_pr_fanout(tmp_path, count):
    class Service(GitHubChangeService):
        def clone(self):
            return self
        def get_change_files(self, number):
            return []
    service = Service("owner/repo", session=GitHubPages([pull(n) for n in range(1, count + 1)]))
    args = args_for(tmp_path, SimpleNamespace(schema="unused"), "unused", limit=None,
                    after="2026-06-01", before="2026-07-01")
    plan = ReviewPlanNode(service, args).run()
    assert {item["change"]["number"] for item in plan["selected_candidates"]} == set(range(1, count + 1))
    assert len(plan["selected_candidates"]) == count
    assert plan["failed_candidates"] == []
    assert plan["selection_policy"]["discovery_scope"] == "all_matching_prs"


@pytest.mark.parametrize("fault", ["incomplete", "missing_count", "missing_flag", "short", "duplicate", "count_drift", "not_pr"])
def test_untrustworthy_search_results_never_return_a_partial_list(fault):
    def mutate(url, params, body, request):
        if params["page"] != 2:
            return
        if fault == "incomplete": body["incomplete_results"] = True
        elif fault == "missing_count": body.pop("total_count")
        elif fault == "missing_flag": body.pop("incomplete_results")
        elif fault == "short": body["items"].pop()
        elif fault == "duplicate": body["items"][0] = pull(1)
        elif fault == "count_drift": body["total_count"] += 1
        elif fault == "not_pr": body["items"][0].pop("pull_request")
    with pytest.raises(IncompletePRDiscovery):
        discover([pull(n) for n in range(1, 151)], mutate=mutate)


def test_mutation_between_partitions_is_detected_against_parent_total():
    def mutate(url, params, body, request):
        if "created:" in params.get("q", "") and params["page"] == 1:
            body["total_count"] = 0
            body["items"] = []
    with pytest.raises(IncompletePRDiscovery, match="missing or duplicate"):
        discover([pull(n) for n in range(1, 1002)], mutate=mutate)


def test_final_count_recheck_prevents_publication_of_detectably_changed_scope():
    def mutate(url, params, body, request):
        if request == 3: body["total_count"] += 1
    with pytest.raises(IncompletePRDiscovery, match="count changed"):
        discover([pull(n) for n in range(1, 151)], mutate=mutate)


@pytest.mark.parametrize("fault", ["missing_row", "duplicate", "missing_merge_time"])
def test_repository_fallback_is_checked_not_assumed_complete(fault):
    def mutate(url, params, body, request):
        if not url.endswith("/pulls"):
            return
        if fault == "missing_row" and params["page"] == 11: body.clear()
        elif fault == "duplicate" and params["page"] == 2: body[0] = pull(1, created="2019-01-01T00:00:00Z")
        elif fault == "missing_merge_time": body[0].pop("merged_at", None)
    with pytest.raises(IncompletePRDiscovery):
        discover([pull(n, created="2019-01-01T00:00:00Z") for n in range(1, 1002)],
                 {"status": "merged"}, mutate=mutate)


@pytest.mark.parametrize("status,headers,message,wait", [
    (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1050"}, "API rate limit exceeded", 51),
    (429, {"Retry-After": "2"}, "Too many requests", 2),
    (403, {}, "You have exceeded a secondary rate limit", 60),
])
def test_rate_limit_retries_the_same_page_then_returns_the_full_set(monkeypatch, status, headers, message, wait):
    pauses = []
    monkeypatch.setattr(discovery_module.time, "sleep", pauses.append)
    monkeypatch.setattr(discovery_module.time, "time", lambda: 1000)
    class RateLimited(GitHubPages):
        sent_limit = False
        blocked = None
        retry = None
        def get(self, url, params, timeout):
            if params["page"] == 2 and not self.sent_limit:
                self.sent_limit, self.blocked = True, dict(params)
                response = requests.Response()
                response.status_code = status
                response.headers.update(headers)
                response._content = json.dumps({"message": message}).encode()
                return response
            if self.sent_limit and self.retry is None:
                self.retry = dict(params)
            return super().get(url, params, timeout)
    session = RateLimited([pull(n) for n in range(1, 151)])
    result = GitHubChangeService("owner/repo", session=session).search_changes({})
    assert {row["number"] for row in result} == set(range(1, 151))
    assert session.blocked == session.retry
    assert sum(pauses) == wait


@pytest.mark.parametrize("status,headers,message,expected_requests", [
    (403, {}, "Resource not accessible by integration", 1),
    (401, {}, "Bad credentials", 1),
    (429, {}, "Rate limit exceeded", 3),
])
def test_permission_errors_and_exhausted_rate_retries_never_return_success(monkeypatch, status, headers, message, expected_requests):
    monkeypatch.setattr(discovery_module.time, "sleep", lambda _: None)
    class Failing(GitHubPages):
        requests = 0
        def get(self, url, params, timeout):
            self.requests += 1
            response = requests.Response()
            response.status_code = status
            response.headers.update(headers)
            response._content = json.dumps({"message": message}).encode()
            return response
    session = Failing([])
    with pytest.raises(requests.HTTPError):
        GitHubChangeService("owner/repo", session=session).search_changes({})
    assert session.requests == expected_requests


def test_long_rate_reset_fails_without_retrying_too_early(monkeypatch):
    pauses = []
    monkeypatch.setattr(discovery_module.time, "sleep", pauses.append)
    class LongReset(GitHubPages):
        def get(self, url, params, timeout):
            response = requests.Response()
            response.status_code = 429
            response.headers["Retry-After"] = "3600"
            response._content = b'{"message":"rate limit"}'
            return response
    with pytest.raises(IncompletePRDiscovery, match="wait budget"):
        GitHubChangeService("owner/repo", session=LongReset([])).search_changes({})
    assert pauses == []
