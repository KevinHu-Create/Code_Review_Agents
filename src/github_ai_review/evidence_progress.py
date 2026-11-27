"""Deterministic per-conversation retrieval progress, not semantic relevance.

Only delivered source lines count; no model reasoning/summary is inspected.
State is reconstructed from persisted tool results in original batch order.
"""
from __future__ import annotations

import hashlib

from github_ai_review.review_tools import _source_lines


class EvidenceProgress:
    def __init__(self, *, stagnant_batches=2):
        self.stagnant_batches = stagnant_batches
        self.lines = set()
        self.negative_queries = set()
        self.queries = {}
        self.streak = 0
        self.stopped = False

    def observe(self, evidence, query_key):
        units, negatives = set(), set()
        result = evidence.get("result") or {}
        incomplete = int(evidence.get("status") != "ok" or bool(result.get("truncated"))
                         or bool(result.get("delivery_truncated"))
                         or result.get("coverage", {}).get("complete") is not True)
        if evidence.get("status") == "already_delivered":
            units, negatives, incomplete = self.queries.get(query_key, (set(), set(), 1))
        elif evidence.get("status") == "ok":
            for match in result.get("matches", []):
                scope = (result.get("repo"), result.get("sha"), match.get("path"))
                first, last = match.get("start_line"), match.get("end_line")
                if not all(isinstance(value, str) and value for value in scope):
                    incomplete = 1
                    continue
                if type(first) is not int or type(last) is not int:
                    incomplete = 1
                    continue
                for offset, line in enumerate(_source_lines(match.get("code") or "")):
                    number = first + offset
                    if number > last:
                        break
                    digest = hashlib.sha256(line.removesuffix("\n").encode()).hexdigest()
                    units.add((*scope, number, digest))
            # A new exhaustive empty search is useful negative evidence within
            # that query's scope. A clipped/failed search cannot prove absence.
            if (evidence.get("name") in {"search_repository", "query_symbol"}
                    and not result.get("matches") and not result.get("truncated")
                    and not result.get("delivery_truncated")
                    and result.get("coverage", {}).get("complete") is True):
                negatives.add(query_key)
            self.queries[query_key] = (units, negatives, incomplete)
        new_lines, new_negatives = units - self.lines, negatives - self.negative_queries
        self.lines.update(units)
        self.negative_queries.update(negatives)
        return {"source_lines": len(units), "repeated_source_lines": len(units - new_lines),
                "new_source_lines": len(new_lines), "new_negative_queries": len(new_negatives),
                "error_or_incomplete": incomplete}

    def finish_batch(self, observations):
        total = {key: sum(item[key] for item in observations) for key in (
            "source_lines", "repeated_source_lines", "new_source_lines",
            "new_negative_queries", "error_or_incomplete")}
        progressed = bool(total["new_source_lines"] or total["new_negative_queries"])
        # Failure/truncation is not proof that retrieval has no remaining value.
        comparable = bool(observations) and not total["error_or_incomplete"]
        self.streak = 0 if progressed or not comparable else self.streak + 1
        self.stopped = self.streak >= self.stagnant_batches
        overlap = (total["repeated_source_lines"] / total["source_lines"]
                   if total["source_lines"] else None)
        return {**total, "progress_comparable": comparable, "overlap_ratio": overlap,
                "stagnant_batches": self.streak, "stop_retrieval": self.stopped,
                "stop_reason": "consecutive_no_new_evidence" if self.stopped else None}
