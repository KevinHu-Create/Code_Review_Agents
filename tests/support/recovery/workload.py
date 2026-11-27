"""Fixed 3-PR x 4-chunk workload and schema-valid deterministic provider."""
from __future__ import annotations

import random

from github_ai_review.chunking import build_review_chunks
from github_ai_review.persistence import request_digest
from tests.support.review_fakes import FakeLLM, FakeService


class Workload(FakeService):
    def __init__(self, seed: int, revision: int = 0):
        self.seed, self.revision = seed, revision

    def search_changes(self, query_params, limit):
        return [{"repo": "owner/repo", "number": number, "owner": "alice", "title": f"PR {number}",
                 "description": "Frozen evaluation fixture", "status": "merged", "url": f"https://example.test/pr/{number}"}
                for number in range(1, 4)]

    def get_change_files(self, pr_number):
        # Exercise the formerly colliding directory/underscore pair in every
        # real crash trial, not only in the chunk-ID unit tests.
        paths = ("src/a_b.py", "src_a/b.py", "src/module_2.py", "src/module_3.py")
        files = [{"filename": path, "status": "modified", "additions": 1, "deletions": 1,
                  "changes": 2, "patch": f"@@ -1 +1 @@\n-old_{index}\n+new_{index}_v{self.revision if pr_number == 1 else 0}"}
                 for index, path in enumerate(paths)]
        random.Random(self.seed + pr_number).shuffle(files)
        return files

    def chunk_ids(self):
        rng = random.Random(self.seed)
        numbers = [1, 2, 3]
        rng.shuffle(numbers)
        ordered = []
        for number in numbers:
            chunks = sorted(chunk["chunk_id"] for chunk in build_review_chunks(self.get_change_files(number),
                pr_number=number, max_chunk_chars=12000)[0])
            # Target a runnable slot; gating queued work behind occupied slots
            # would manufacture a harness deadlock rather than an app fault.
            target = rng.choice(chunks[:2+self.seed % 3])
            ordered.extend([target, *[item for item in chunks if item != target]])
        return ordered


def review_response(request: dict) -> dict:
    response = FakeLLM().complete_json(**request)
    payload, name = request["payload"], request["name"]
    evidence = request_digest(request)
    if name == "chunk_review":
        response.update(chunk_id=payload["chunk"]["chunk_id"], summary="chunk:" + evidence)
    elif name == "pr_review_report":
        response.update(pr_number=payload["pull_request"]["number"], title=payload["pull_request"]["title"], summary="pr:" + evidence)
    else:
        response.update(overall_summary="user:" + evidence,
                        reviewed_prs=sorted(item["pr_number"] for item in payload["pull_request_reviews"]))
    return response


def business_projection(result: dict) -> dict:
    """Explicit business allowlist; never discard fields by fuzzy regex."""
    state = result["state"]
    reviews = state["artifacts"]["pr_reviews"]
    return {"report": result["report"], "context": state["context"],
            "input_generation": state["_durability"]["input_generation"],
            "prs": [{key: item[key] for key in ("pull_request", "file_summary", "chunk_warnings", "chunk_plan",
                                               "chunk_reviews", "failed_chunk_reviews", "pr_report")}
                    for item in sorted(reviews, key=lambda item: item["pull_request"]["number"])],
            "failures": state["execution"]["failed_pr_reviews"]}
