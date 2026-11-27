"""An old completed review cannot hide work omitted by lossy chunk identities."""
from collections import Counter

import github_ai_review.chunking as chunking
import github_ai_review.nodes as nodes
from tests.support.review_fakes import FakeLLM, FakeService, args_for


class CollidingPaths(FakeService):
    def __init__(self):
        self.reads = Counter()

    def search_changes(self, *args, **kwargs):
        self.reads["search"] += 1
        return super().search_changes(*args, **kwargs)

    def get_change_files(self, number):
        self.reads["files"] += 1
        template = super().get_change_files(number)[0]
        return [{**template, "filename": path} for path in ("src/a_b.py", "src_a/b.py")]


class CountingLLM(FakeLLM):
    def __init__(self):
        self.calls = []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        return super().complete_json(**kwargs)


def test_unranked_input_does_not_reuse_old_ranked_review_and_then_resumes(
    tmp_path, postgres_store, postgres_url, monkeypatch
):
    service, llm = CollidingPaths(), CountingLLM()
    args = args_for(tmp_path, postgres_store, postgres_url)
    contract, complete = nodes._workflow_frozen_request, nodes._versioned_completion

    def old_contract(**kwargs):
        value = contract(**kwargs)
        value.pop("review_input_contract")
        return value

    def ranked_request(*args, **kwargs):
        if kwargs.get("name") == "chunk_review":
            kwargs["payload"] = {**kwargs["payload"],
                "ranked_chunk_summaries": [{"chunk_id": "old", "score": 0.7}],
                "chunk_priority": {"score": 0.7}}
        return complete(*args, **kwargs)

    with monkeypatch.context() as legacy:
        legacy.setattr(nodes, "_workflow_frozen_request", old_contract)
        legacy.setattr(nodes, "_versioned_completion", ranked_request)
        first = nodes.UserLLMReviewNode(service, args, llm).run()
    old_call_count = len(llm.calls)
    second = nodes.UserLLMReviewNode(service, args, llm).run()
    assert first["state"]["input"]["request_digest"] != second["state"]["input"]["request_digest"]
    assert not second["state"]["execution"]["checkpoint"]["resumed"]
    fresh_chunks = [call for call in llm.calls[old_call_count:] if call["name"] == "chunk_review"]
    assert len(fresh_chunks) == 2
    assert all("ranked_chunk_summaries" not in call["payload"] and
               "chunk_priority" not in call["payload"] for call in fresh_chunks)
    review = second["state"]["artifacts"]["pr_reviews"][0]
    assert review["chunk_plan"]["selection_policy"]["review_input_contract"] == nodes.REVIEW_INPUT_CONTRACT
    with postgres_store._connect() as connection:
        scopes = connection.execute(
            "SELECT request_digest, count(*) AS n FROM checkpoint_writes "
            "WHERE channel = 'chunk_review' AND status = 'success' GROUP BY request_digest"
        ).fetchall()
    assert len(scopes) == 2 and all(row["n"] == 2 for row in scopes)
    calls, reads = len(llm.calls), service.reads.copy()
    third = nodes.UserLLMReviewNode(service, args, llm).run()
    assert third["state"]["execution"]["checkpoint"]["resumed"]
    assert third["state"]["artifacts"]["pr_reviews"] == second["state"]["artifacts"]["pr_reviews"]
    assert len(llm.calls) == calls and service.reads == reads


def test_lossless_policy_does_not_resume_a_completed_capped_review(
    tmp_path, postgres_store, postgres_url, monkeypatch
):
    class ManyHunks(FakeService):
        def get_change_files(self, number):
            files = super().get_change_files(number)
            files[0]["patch"] = "\n".join(
                f"@@ -{i} +{i} @@\n-old{i}\n+new{i}" for i in range(1, 32))
            return files

    service, llm = ManyHunks(), CountingLLM()
    args = args_for(tmp_path, postgres_store, postgres_url)
    contract, build = nodes._workflow_frozen_request, nodes.build_review_chunks

    def capped_contract(**kwargs):
        value = contract(**kwargs)
        value.pop("chunking_contract")
        value.update(max_subchunks_per_hunk=4, max_file_chunks=20)
        return value

    def capped_plan(*args, **kwargs):
        chunks, warnings = build(*args, **kwargs)
        return chunks[:20], warnings + ["Legacy cap: remaining hunks omitted."]

    with monkeypatch.context() as legacy:
        legacy.setattr(nodes, "_workflow_frozen_request", capped_contract)
        legacy.setattr(nodes, "build_review_chunks", capped_plan)
        first = nodes.UserLLMReviewNode(service, args, llm).run()
    assert len(first["state"]["artifacts"]["pr_reviews"][0]["chunk_reviews"]) == 20

    second = nodes.UserLLMReviewNode(service, args, llm).run()
    assert first["state"]["input"]["request_digest"] != second["state"]["input"]["request_digest"]
    review = second["state"]["artifacts"]["pr_reviews"][0]
    assert len(review["chunk_reviews"]) == 31
    assert review["chunk_plan"]["selection_policy"]["chunking_contract"] == chunking.CHUNKING_CONTRACT
    assert not second["state"]["execution"]["checkpoint"]["resumed"]
    count = len(llm.calls)
    third = nodes.UserLLMReviewNode(service, args, llm).run()
    assert third["state"]["execution"]["checkpoint"]["resumed"]
    assert third["state"]["artifacts"]["pr_reviews"] == second["state"]["artifacts"]["pr_reviews"]
    assert len(llm.calls) == count


def test_new_chunk_contract_isolates_legacy_omissions_and_then_resumes(
    tmp_path, postgres_store, postgres_url, monkeypatch
):
    service, llm = CollidingPaths(), CountingLLM()
    args = args_for(tmp_path, postgres_store, postgres_url)
    contract = nodes._workflow_frozen_request

    def legacy_contract(**kwargs):
        frozen = contract(**kwargs)
        frozen.pop("chunk_id_contract")
        return frozen

    def legacy_id(pr_number, filename, hunk_index, subchunk_index=None):
        value = f"pr-{pr_number}:{filename.replace('/', '_')}:hunk-{hunk_index}"
        return value if subchunk_index is None else f"{value}:part-{subchunk_index}"

    # Reproduce and persist the old silent omission, including completed PR
    # and workflow checkpoints; patching only the new ID generator is unsafe.
    with monkeypatch.context() as legacy:
        legacy.setattr(nodes, "_workflow_frozen_request", legacy_contract)
        legacy.setattr(chunking, "_chunk_id", legacy_id)
        legacy.setattr(nodes, "index_review_chunks", lambda chunks: {item["chunk_id"]: item for item in chunks})
        first = nodes.UserLLMReviewNode(service, args, llm).run()
    assert len(first["state"]["artifacts"]["pr_reviews"][0]["chunk_reviews"]) == 1
    old_calls = len(llm.calls)

    second = nodes.UserLLMReviewNode(service, args, llm).run()
    old_digest, new_digest = (result["state"]["input"]["request_digest"] for result in (first, second))
    assert old_digest != new_digest
    assert second["state"]["execution"]["checkpoint"]["resumed"] is False
    review = second["state"]["artifacts"]["pr_reviews"][0]
    expected = {"pr-1:src/a_b.py:hunk-1", "pr-1:src_a/b.py:hunk-1"}
    assert {item["chunk_id"] for item in review["chunk_reviews"]} == expected
    assert review["chunk_plan"]["selection_policy"]["chunk_id_contract"] == chunking.CHUNK_ID_CONTRACT
    newly_reviewed = [call["payload"]["chunk"] for call in llm.calls[old_calls:] if call["name"] == "chunk_review"]
    assert len(newly_reviewed) == 2
    assert {item["file"] for item in newly_reviewed} == {"src/a_b.py", "src_a/b.py"}

    with postgres_store._connect() as connection:
        rows = connection.execute(
            "SELECT task_id FROM checkpoint_writes WHERE request_digest = %s AND channel = 'chunk_review' AND status = 'success'",
            (new_digest,),
        ).fetchall()
        assert {row["task_id"] for row in rows} == expected
        assert connection.execute("SELECT count(DISTINCT request_digest) AS n FROM checkpoints").fetchone()["n"] == 2

    calls, reads = len(llm.calls), service.reads.copy()
    third = nodes.UserLLMReviewNode(service, args, llm).run()
    assert third["state"]["execution"]["checkpoint"]["resumed"] is True
    assert third["state"]["artifacts"]["pr_reviews"] == second["state"]["artifacts"]["pr_reviews"]
    assert len(llm.calls) == calls and service.reads == reads
