from urllib.parse import unquote

import pytest

from github_ai_review.chunking import (
    DuplicateChunkIdError,
    build_review_chunks,
    chunk_file_patch,
    index_review_chunks,
    split_oversized_hunk,
    split_patch_into_hunks,
)


def test_split_patch_into_hunks_uses_hunk_headers() -> None:
    patch = "@@ -1 +1 @@\n-old\n+new\n@@ -10 +10 @@\n-a\n+b"

    hunks = split_patch_into_hunks(patch)

    assert len(hunks) == 2
    assert hunks[0].startswith("@@ -1 +1 @@")
    assert hunks[1].startswith("@@ -10 +10 @@")


def test_normal_hunk_becomes_single_chunk() -> None:
    chunks, warnings = chunk_file_patch(
        filename="src/app.py",
        status="modified",
        patch="@@ -1 +1 @@\n-old\n+new",
        pr_number=7,
        max_chunk_chars=100,
    )

    assert warnings == []
    assert len(chunks) == 1
    assert chunks[0].chunk_type == "hunk"
    assert chunks[0].chunk_id == "pr-7:src/app.py:hunk-1"
    assert chunks[0].is_oversized is False


def test_oversized_hunk_splits_into_line_subchunks() -> None:
    patch = "@@ -1,6 +1,6 @@\n" + "\n".join(f"+line {index} {'x' * 15}" for index in range(6))

    chunks, warnings = chunk_file_patch(
        filename="src/big.py",
        status="modified",
        patch=patch,
        pr_number=7,
        max_chunk_chars=80,
    )

    assert len(chunks) > 1
    assert all(chunk.chunk_type == "subchunk" for chunk in chunks)
    assert all(chunk.patch.startswith("@@ -1,6 +1,6 @@") for chunk in chunks)
    assert all(chunk.is_oversized for chunk in chunks)
    assert any("split into" in warning for warning in warnings)


def test_extreme_hunk_retains_every_line_beyond_four_subchunks() -> None:
    patch = "@@ -1,20 +1,20 @@\n" + "\n".join(f"+line {index} {'x' * 25}" for index in range(20))

    chunks, warnings = chunk_file_patch(
        filename="src/extreme.py",
        status="modified",
        patch=patch,
        pr_number=7,
        max_chunk_chars=80,
    )

    assert len(chunks) > 4
    assert all(chunk.is_oversized for chunk in chunks)
    assert all(chunk.chars <= 80 for chunk in chunks)
    assert [line for chunk in chunks for line in chunk.patch.splitlines()[1:]] == patch.splitlines()[1:]
    assert not any("omitted" in warning for warning in warnings)


def test_all_hunks_retained_beyond_twenty_chunks_per_file():
    patch = "\n".join(f"@@ -{i} +{i} @@\n-old{i}\n+new{i}" for i in range(1, 36))
    chunks, warnings = chunk_file_patch("many.py", "modified", patch, pr_number=1)
    assert len(chunks) == 35
    assert [c.patch for c in chunks] == split_patch_into_hunks(patch)
    assert len(index_review_chunks([c.to_dict() for c in chunks])) == 35
    assert warnings == []


def test_build_review_chunks_returns_dicts_and_warnings() -> None:
    chunks, warnings = build_review_chunks(
        [
            {
                "filename": "src/app.py",
                "status": "modified",
                "patch": "@@ -1 +1 @@\n-old\n+new",
            }
        ],
        pr_number=7,
    )

    assert warnings == []
    assert chunks[0]["chunk_id"] == "pr-7:src/app.py:hunk-1"
    assert chunks[0]["chars"] > 0


def test_split_oversized_hunk_repeats_header() -> None:
    subchunks = split_oversized_hunk(
        "@@ -1 +1 @@\n" + "+x" * 100,
        max_chunk_chars=30,
    )

    assert len(subchunks) > 4
    assert all(len(part) <= 30 for part in subchunks)
    assert all(subchunk.startswith("@@ -1 +1 @@") for subchunk in subchunks)
    assert "".join(part.split("\n", 1)[1] for part in subchunks) == "+x" * 100


@pytest.mark.parametrize("limit", [1, 10, 30])
def test_long_hunk_header_respects_size_without_discarding_characters(limit):
    header = "@@ -1 +1 @@ " + "function_name" * 20
    parts = split_oversized_hunk(header + "\n+new", max_chunk_chars=limit)
    assert all(len(part) <= limit for part in parts)
    assert "".join(parts).replace("\n", "") == header + "+new"


@pytest.mark.parametrize("limit", [0, -1])
def test_invalid_chunk_size_rejected_even_for_empty_file_list(limit):
    with pytest.raises(ValueError, match="positive"):
        build_review_chunks([], max_chunk_chars=limit)
    with pytest.raises(ValueError, match="positive"):
        split_oversized_hunk("@@ -1 +1 @@\n+new", max_chunk_chars=limit)


@pytest.mark.parametrize("max_chars", [12_000, 40])
def test_directory_and_underscore_paths_have_distinct_hunk_and_subchunk_ids(max_chars):
    patch = "@@ -1,3 +1,3 @@\n" + "\n".join("+" + letter * 20 for letter in "abc")
    files = [{"filename": path, "patch": patch} for path in ("src/a_b.py", "src_a/b.py")]
    chunks, warnings = build_review_chunks(files, pr_number=7, max_chunk_chars=max_chars)
    indexed = index_review_chunks(chunks)

    assert len(chunks) == (2 if max_chars == 12_000 else 6)
    assert len(indexed) == len(chunks)
    assert {chunk["file"] for chunk in indexed.values()} == {file["filename"] for file in files}
    assert all(chunk["hunk_index"] == 1 for chunk in chunks)
    assert all((chunk["subchunk_index"] is None) == (max_chars == 12_000) for chunk in chunks)
    # Neither the API's file order nor another PR can alias these identities.
    reversed_chunks, _ = build_review_chunks(list(reversed(files)), pr_number=7, max_chunk_chars=max_chars)
    assert index_review_chunks(reversed_chunks) == indexed
    other_pr, _ = build_review_chunks(files, pr_number=8, max_chunk_chars=max_chars)
    assert set(indexed).isdisjoint(index_review_chunks(other_pr))


def test_path_encoding_is_lossless_and_does_not_normalize_distinct_names():
    paths = ["src/a_b.py", "src_a/b.py", "src/a:b.py", "src/a%3Ab.py",
             "src/a/b.py", "src/a%2Fb.py", "src/A.py", "src/a.py",
             "src/a b.py", "src/a%20b.py", "src/解析.py", "src/é.py", "src/e\u0301.py",
             "src/a\\b.py", "unknown-file"]
    chunks, _ = build_review_chunks(
        [{"filename": path, "patch": "@@ -1 +1 @@\n-old\n+new"} for path in paths], pr_number=7,
    )
    assert len(index_review_chunks(chunks)) == len(paths)
    for chunk, path in zip(chunks, paths):
        pr, encoded_path, hunk = chunk["chunk_id"].split(":")
        assert (pr, unquote(encoded_path), hunk) == ("pr-7", path, "hunk-1")


def test_chunk_identity_is_stable_when_only_patch_content_changes():
    first, _ = chunk_file_patch("src/app.py", "modified", "@@ -1 +1 @@\n-old\n+new", pr_number=7)
    second, _ = chunk_file_patch("src/app.py", "modified", "@@ -1 +1 @@\n-old\n+updated", pr_number=7)
    assert first[0].chunk_id == second[0].chunk_id
    assert first[0].patch != second[0].patch  # Content drift belongs to input digest/version checks.


def test_reviewable_patch_requires_a_filename():
    with pytest.raises(ValueError, match="non-empty filename"):
        build_review_chunks([{"patch": "@@ -1 +1 @@\n-old\n+new"}], pr_number=7)


@pytest.mark.parametrize("second_path", ["src/a.py", "src/b.py"])
def test_chunk_index_rejects_duplicates_even_for_identical_files(second_path):
    chunks = [{"chunk_id": "same-id", "file": path} for path in ("src/a.py", second_path)]
    with pytest.raises(DuplicateChunkIdError, match="Duplicate chunk_id"):
        index_review_chunks(chunks)


@pytest.mark.parametrize("chunk_id", [None, "", 7])
def test_chunk_index_rejects_missing_or_invalid_ids(chunk_id):
    with pytest.raises(ValueError, match="non-empty string chunk_id"):
        index_review_chunks([{"chunk_id": chunk_id}])
