"""Stateful, page-size-sensitive GitHub contract double (no paid/network calls)."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone


def pull(number, *, created=None, merged="2026-06-02T12:00:00Z", owner="alice", state="closed"):
    created = created or (datetime(2026, 6, 1, tzinfo=timezone.utc) + timedelta(seconds=number)).isoformat()
    return {"number": number, "title": f"PR {number}", "body": f"Change {number}",
            "user": {"login": owner}, "state": state, "created_at": created, "merged_at": merged,
            "pull_request": {"merged_at": merged}, "html_url": f"https://github.com/owner/repo/pull/{number}"}


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def in_range(value, expression):
    start, end = expression.split("..")
    if not value:
        return False
    when = instant(value)
    def bound(text, upper=False):
        if "T" not in text:
            return instant(text + ("T23:59:59+00:00" if upper else "T00:00:00+00:00"))
        return instant(text)
    return (start == "*" or when >= bound(start)) and (end == "*" or when <= bound(end, True))


class Response:
    def __init__(self, body):
        self.body = body
        self.status_code = 200
        self.headers = {}

    def raise_for_status(self):
        pass

    def json(self):
        return deepcopy(self.body)


class GitHubPages:
    """Apply filters independently, then page using (page-1)*per_page."""
    def __init__(self, pulls, mutate=None):
        self.pulls = pulls
        self.calls = []
        self.headers = {}
        self.mutate = mutate

    def get(self, url, params, timeout):
        self.calls.append((url, dict(params)))
        rows = self.pulls
        if url.endswith("/search/issues"):
            assert params["page"] <= 10, "Search pagination crossed the 1,000-result cap"
            for token in params["q"].split():
                if token.startswith("author:"):
                    rows = [row for row in rows if row["user"]["login"].casefold() == token[7:].casefold()]
                elif token == "is:merged":
                    rows = [row for row in rows if row["merged_at"] is not None]
                elif token in {"is:open", "is:closed"}:
                    rows = [row for row in rows if row["state"] == token[3:]]
                elif token.startswith(("created:", "merged:")):
                    field, expression = token.split(":", 1)
                    rows = [row for row in rows if in_range(row[field + "_at"], expression)]
            rows = sorted(rows, key=lambda row: (instant(row["created_at"]), row["number"]), reverse=params["order"] == "desc")
            start = (params["page"] - 1) * params["per_page"]
            body = {"total_count": len(rows), "incomplete_results": False,
                    "items": rows[:1000][start:start + params["per_page"]]}
        else:
            assert url.endswith("/repos/owner/repo/pulls")
            assert params["state"] == "all" and params["direction"] == "asc"
            rows = sorted(rows, key=lambda row: (instant(row["created_at"]), row["number"]))
            start = (params["page"] - 1) * params["per_page"]
            body = [{key: value for key, value in row.items() if key != "pull_request"}
                    for row in rows[start:start + params["per_page"]]]
        body = deepcopy(body)
        if self.mutate:
            self.mutate(url, params, body, len(self.calls))
        return Response(body)
