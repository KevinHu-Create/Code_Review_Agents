"""Complete, checked PR discovery despite GitHub's 1,000-result search cap.

Search is not a transactional snapshot. Detectable count/identity drift fails
closed: a partial result is never returned as a successful source snapshot.
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
import time
from typing import Any, Callable

import requests

PR_DISCOVERY_CONTRACT = "complete-pr-discovery-v2"
PAGE_SIZE = 100
SEARCH_CAP = 1_000
LOGGER = logging.getLogger(__name__)


class IncompletePRDiscovery(RuntimeError):
    """No complete, consistent PR set was obtained; do not persist a partial set."""


class PRDiscoveryLimitExceeded(IncompletePRDiscovery):
    """An explicit safety budget would be exceeded, not silently truncated."""


def _timestamp(value: Any) -> int:
    if not isinstance(value, str):
        raise IncompletePRDiscovery("Missing PR timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.microsecond:
            raise ValueError("Expected a timezone-aware, whole-second timestamp")
        return int(parsed.timestamp())
    except (ValueError, OverflowError) as exc:
        raise IncompletePRDiscovery(f"Invalid PR timestamp: {value!r}") from exc


def _date_bound(value: Any) -> int | None:
    if not value:
        return None
    return int(datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


def _number(item: Any) -> int:
    if not isinstance(item, dict):
        raise IncompletePRDiscovery("Invalid PR record")
    number = item.get("number")
    if type(number) is not int or number <= 0:
        raise IncompletePRDiscovery("Missing or invalid PR number")
    return number


class CompletePRDiscovery:
    def __init__(self, session: requests.Session, api_url: str,
                 query_params: dict[str, Any], build_query: Callable[[dict[str, Any]], str]):
        self.session, self.api_url = session, api_url
        self.filters = dict(query_params)
        self.query = build_query(self.filters)
        # Splitting always uses immutable created_at. Preserve merged-date
        # constraints; replace (rather than duplicate) created-date constraints.
        split_filters = dict(self.filters)
        if split_filters.get("status") != "merged":
            split_filters.pop("after", None)
            split_filters.pop("before", None)
        self.split_base = build_query(split_filters)
        self.stats = {"contract": PR_DISCOVERY_CONTRACT, "mode": "all_matching_prs",
                      "search_requests": 0, "split_count": 0, "list_requests": 0,
                      "http_requests": 0, "rate_limit_retries": 0, "rate_limit_wait_seconds": 0.0}
        self._listed: list[dict[str, Any]] | None = None

    def _get(self, url: str, params: dict[str, Any]):
        # Large searches normally cross the per-minute search request quota.
        # Retry the exact same read after GitHub's advertised reset; never skip
        # a page or treat permission failures as throttling. Bound each wait and
        # retry count so persistent throttling fails instead of hanging forever.
        for attempt in range(3):
            self.stats["http_requests"] += 1
            response = self.session.get(url, params=params, timeout=60)
            status = response.status_code
            if status not in {403, 429}:
                response.raise_for_status()
                return response
            headers = {key.lower(): value for key, value in response.headers.items()}
            try:
                body = response.json()
                message = str(body.get("message", "")).lower() if isinstance(body, dict) else ""
            except ValueError:
                message = ""
            throttled = (status == 429 or headers.get("x-ratelimit-remaining") == "0"
                         or "retry-after" in headers or "rate limit" in message)
            if not throttled or attempt == 2:
                response.raise_for_status()
            try:
                if "retry-after" in headers:
                    delay = max(1.0, float(headers["retry-after"]))
                elif headers.get("x-ratelimit-remaining") == "0" and "x-ratelimit-reset" in headers:
                    delay = max(1.0, float(headers["x-ratelimit-reset"]) - time.time() + 1)
                else:
                    delay = 60.0 * 2**attempt
            except (TypeError, ValueError) as exc:
                raise IncompletePRDiscovery("Invalid GitHub rate-limit retry headers") from exc
            if not math.isfinite(delay) or delay > 120:
                raise IncompletePRDiscovery("GitHub rate-limit reset exceeds the automatic wait budget; retry later")
            response.close()
            self.stats["rate_limit_retries"] += 1
            self.stats["rate_limit_wait_seconds"] += delay
            LOGGER.warning("PR discovery rate limited; retrying the same page in %.1f seconds", delay)
            remaining = delay
            while remaining > 0:
                pause = min(remaining, 30.0)
                time.sleep(pause)
                remaining -= pause
        raise AssertionError("Unreachable rate-limit retry state")

    def _search(self, query: str, page: int = 1, order: str = "asc") -> dict[str, Any]:
        self.stats["search_requests"] += 1
        response = self._get(f"{self.api_url}/search/issues",
            params={"q": query, "per_page": PAGE_SIZE, "page": page,
                    "sort": "created", "order": order})
        data = response.json()
        if not isinstance(data, dict) or data.get("incomplete_results") is not False:
            raise IncompletePRDiscovery("GitHub search did not certify complete results; retry discovery")
        total, items = data.get("total_count"), data.get("items")
        if type(total) is not int or total < 0 or not isinstance(items, list):
            raise IncompletePRDiscovery("GitHub search omitted valid total_count/items")
        expected = min(PAGE_SIZE, max(0, min(total, SEARCH_CAP) - (page - 1) * PAGE_SIZE))
        if len(items) != expected:
            raise IncompletePRDiscovery("GitHub search returned an unexpectedly short/long page")
        for item in items:
            _number(item)
            if not isinstance(item.get("pull_request"), dict):
                raise IncompletePRDiscovery("Non-PR record returned by PR search")
        return data

    @staticmethod
    def _check_total(data: dict[str, Any], expected: int) -> None:
        if data["total_count"] != expected:
            raise IncompletePRDiscovery("PR search count changed while paging/splitting; retry discovery")

    @staticmethod
    def _unique(items: list[dict[str, Any]], expected: int) -> list[dict[str, Any]]:
        identities = {_number(item) for item in items}
        if len(items) != expected or len(identities) != expected:
            raise IncompletePRDiscovery("PR discovery has missing or duplicate identities; retry discovery")
        return items

    def run(self, limit: int | None = None) -> list[dict[str, Any]]:
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError("PR safety limit must be positive or None (unlimited)")
        first = self._search(self.query)
        total = first["total_count"]
        if limit is not None and total > limit:
            raise PRDiscoveryLimitExceeded(
                f"Query matches {total} PRs, exceeding safety limit {limit}; "
                "narrow the scope or remove/increase --limit. No partial review was started."
            )
        if total <= SEARCH_CAP:
            items = self._pages(self.query, first)
        else:
            last = self._search(self.query, order="desc")
            self._check_total(last, total)
            lo = _timestamp(first["items"][0].get("created_at"))
            hi = _timestamp(last["items"][0].get("created_at"))
            if lo > hi:
                raise IncompletePRDiscovery("Invalid created-at search bounds")
            items = self._partition(lo, hi, total)
        self._unique(items, total)
        # Catch count drift even between completed partitions and publication.
        self._check_total(self._search(self.query), total)
        self.stats.update(total_count=total, unique_prs=len(items), complete=True,
                          safety_limit=limit)
        return sorted(items, key=_number)

    def _pages(self, query: str, first: dict[str, Any]) -> list[dict[str, Any]]:
        total = first["total_count"]
        items = list(first["items"])
        for page in range(2, (total + PAGE_SIZE - 1) // PAGE_SIZE + 1):
            data = self._search(query, page=page)
            self._check_total(data, total)
            items.extend(data["items"])
        return self._unique(items, total)

    def _range_query(self, lo: int, hi: int) -> str:
        def stamp(value: int) -> str:
            return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")
        return f"{self.split_base} created:{stamp(lo)}..{stamp(hi)}"

    def _partition(self, lo: int, hi: int, expected: int) -> list[dict[str, Any]]:
        if lo == hi:
            # More than 1,000 matching PRs can share one timestamp (imports).
            # Repository listing is not Search and does not have its 1,000 cap.
            return self._unique(self._list_window(lo, hi), expected)
        self.stats["split_count"] += 1
        mid = (lo + hi) // 2
        items: list[dict[str, Any]] = []
        for start, end in ((lo, mid), (mid + 1, hi)):
            query = self._range_query(start, end)
            first = self._search(query)
            if first["total_count"] > SEARCH_CAP:
                part = self._partition(start, end, first["total_count"])
            else:
                part = self._pages(query, first)
            if any(not start <= _timestamp(item.get("created_at")) <= end for item in part):
                raise IncompletePRDiscovery("PR lies outside its requested search partition")
            items.extend(part)
        return self._unique(items, expected)

    def _list_window(self, lo: int, hi: int) -> list[dict[str, Any]]:
        if self._listed is None:
            listed: list[dict[str, Any]] = []
            seen: set[int] = set()
            page = 1
            while True:
                self.stats["list_requests"] += 1
                response = self._get(f"{self.api_url}/repos/{self.filters['repo']}/pulls",
                    params={"state": "all", "sort": "created", "direction": "asc",
                            "per_page": PAGE_SIZE, "page": page})
                rows = response.json()
                if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
                    raise IncompletePRDiscovery("Invalid repository PR list response")
                for item in rows:
                    number = _number(item)
                    if number in seen:
                        raise IncompletePRDiscovery("Duplicate PR while enumerating repository")
                    seen.add(number)
                    _timestamp(item.get("created_at"))
                    listed.append(item)
                if len(rows) < PAGE_SIZE:
                    break
                page += 1
            self._listed = listed
        return [item for item in self._listed
                if lo <= _timestamp(item["created_at"]) <= hi and self._matches(item)]

    def _matches(self, item: dict[str, Any]) -> bool:
        """Apply the same structured query on REST rows, including merged time."""
        owner = self.filters.get("owner") or self.filters.get("author")
        login = (item.get("user") or {}).get("login")
        if owner:
            if not isinstance(login, str):
                raise IncompletePRDiscovery("Repository PR list omitted its author")
            if login.casefold() != str(owner).casefold():
                return False
        status = self.filters.get("status")
        if status == "merged":
            if "merged_at" not in item:
                raise IncompletePRDiscovery("Repository PR list omitted merged_at")
            if item["merged_at"] is None:
                return False
        elif status in {"open", "closed"}:
            if item.get("state") not in {"open", "closed"}:
                raise IncompletePRDiscovery("Repository PR list omitted its state")
            if item["state"] != status:
                return False
        when = _timestamp(item["merged_at"] if status == "merged" else item["created_at"])
        after, before = _date_bound(self.filters.get("after")), _date_bound(self.filters.get("before"))
        return (after is None or when >= after) and (before is None or when < before)
