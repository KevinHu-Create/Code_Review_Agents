from github_ai_review.chunking import build_review_chunks, chunk_file_patch, split_oversized_hunk, split_patch_into_hunks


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
    assert chunks[0].chunk_id == "pr-7:src_app.py:hunk-1"
    assert chunks[0].is_oversized is False


def test_oversized_hunk_splits_into_line_subchunks() -> None:
    patch = "@@ -1,6 +1,6 @@\n" + "\n".join(f"+line {index} {'x' * 15}" for index in range(6))

    chunks, warnings = chunk_file_patch(
        filename="src/big.py",
        status="modified",
        patch=patch,
        pr_number=7,
        max_chunk_chars=80,
        max_subchunks_per_hunk=4,
    )

    assert len(chunks) > 1
    assert all(chunk.chunk_type == "subchunk" for chunk in chunks)
    assert all(chunk.patch.startswith("@@ -1,6 +1,6 @@") for chunk in chunks)
    assert all(chunk.is_oversized for chunk in chunks)
    assert any("split into" in warning for warning in warnings)


def test_extreme_hunk_is_capped_and_marked_with_warning() -> None:
    patch = "@@ -1,20 +1,20 @@\n" + "\n".join(f"+line {index} {'x' * 25}" for index in range(20))

    chunks, warnings = chunk_file_patch(
        filename="src/extreme.py",
        status="modified",
        patch=patch,
        pr_number=7,
        max_chunk_chars=80,
        max_subchunks_per_hunk=2,
        max_chunks_per_file=2,
    )

    assert len(chunks) == 2
    assert all(chunk.is_oversized for chunk in chunks)
    assert any("remaining diff lines omitted" in warning for warning in warnings)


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
    assert chunks[0]["chunk_id"] == "pr-7:src_app.py:hunk-1"
    assert chunks[0]["chars"] > 0


def test_split_oversized_hunk_repeats_header() -> None:
    subchunks, truncated = split_oversized_hunk(
        "@@ -1 +1 @@\n" + "+x" * 100,
        max_chunk_chars=30,
        max_parts=2,
    )

    assert truncated is True
    assert all(subchunk.startswith("@@ -1 +1 @@") for subchunk in subchunks)
