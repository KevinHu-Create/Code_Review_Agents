from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess

import pytest

from github_ai_review.source_tools import SnapshotRepository, SourceToolError


def git(path: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
               GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
    result = subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                             "-C", str(path), *args], env=env, capture_output=True, check=True, timeout=10)
    return result.stdout.decode().strip()


def commit(path: Path) -> str:
    git(path, "add", "-A")
    git(path, "commit", "-qm", "fixture")
    return git(path, "rev-parse", "HEAD")


@pytest.fixture
def source_repo(tmp_path: Path) -> dict:
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q")
    (path / "src").mkdir()
    baseline = (
        "raise RuntimeError('Source must never execute')\n"
        "class Store:\n"
        "    def persist(self, data):\n"
        "        return data\n"
        "class Other:\n"
        "    def persist(self, data):\n"
        "        return {'other': data}\n"
        "def write(store, value):\n"
        "    return store.persist(value)\n"
    )
    (path / "src/pipeline.py").write_text(baseline)
    (path / "src/unchanged.py").write_text(
        "from .pipeline import Store\n"
        "BOUND = Store.persist\n"
        "def dispatch(value):\n"
        "    return Store().persist(value)\n"
    )
    (path / "README.md").write_text("Literal a.*b and persist; second persist\n")
    (path / "broken.py").write_text("def broken(:\n")
    (path / "empty.py").write_bytes(b"")
    (path / "binary.bin").write_bytes(b"persist\x00do not decode\n")
    outside = tmp_path / "outside.py"
    outside.write_text("OUTSIDE_SECRET = 'persist'\n")
    (path / "link.py").symlink_to(outside)
    base = commit(path)
    head_source = baseline.replace("return data\n", "return data + 'head'\n")
    (path / "src/pipeline.py").write_text(head_source)
    git(path, "add", "-A")
    git(path, "update-index", "--add", "--cacheinfo", f"160000,{base},vendor/subproject")
    git(path, "commit", "-qm", "fixture with gitlink")
    head = git(path, "rev-parse", "HEAD")
    (path / "src/pipeline.py").write_text("DIRTY_WORKTREE_SECRET = 'persist'\n")
    (path / "untracked.py").write_text("UNTRACKED_SECRET = 'persist'\n")
    return {"path": path, "head": head, "base": base, "head_source": head_source, "base_source": baseline}


def snapshot(source_repo: dict, **kwargs) -> SnapshotRepository:
    return SnapshotRepository(source_repo["path"], repo_id="test/repo", head_sha=source_repo["head"],
                              base_sha=source_repo["base"], **kwargs)


def test_snapshot_uses_pinned_objects_and_reads_unchanged_files(source_repo: dict) -> None:
    repo = snapshot(source_repo)
    head = repo.read_source("src/pipeline.py")
    base = repo.read_source("src/pipeline.py", revision="base")
    assert head["repo"] == "test/repo"
    assert head["sha"] == source_repo["head"]
    assert head["matches"][0]["code"] == source_repo["head_source"]
    assert base["matches"][0]["code"] == source_repo["base_source"]
    assert head["matches"][0]["content_sha256"] == hashlib.sha256(source_repo["head_source"].encode()).hexdigest()
    assert "Store().persist" in repo.read_source("src/unchanged.py")["matches"][0]["code"]
    assert repo.search_repository("DIRTY_WORKTREE_SECRET")["matches"] == []
    assert repo.search_repository("UNTRACKED_SECRET")["matches"] == []


def test_replace_refs_and_inherited_git_paths_do_not_change_snapshot(source_repo: dict, monkeypatch) -> None:
    git(source_repo["path"], "replace", source_repo["head"], source_repo["base"])
    monkeypatch.setenv("GIT_DIR", "/not/the/configured/repository")
    monkeypatch.setenv("GIT_WORK_TREE", "/another/worktree")
    result = snapshot(source_repo).read_source("src/pipeline.py")
    assert result["matches"][0]["code"] == source_repo["head_source"]


@pytest.mark.parametrize("path", ["../outside.py", "/etc/passwd", "src/../../outside.py", "src/./pipeline.py",
                                  "C:/windows/file.py", "src\\pipeline.py", ".git/config", "src//pipeline.py", "src/\0x"])
def test_paths_are_confined_to_repository_namespace(source_repo: dict, path: str) -> None:
    repo = snapshot(source_repo)
    with pytest.raises(SourceToolError, match="paths|Path") as error:
        repo.read_source(path)
    assert error.value.code == "invalid_path"
    with pytest.raises(SourceToolError) as error:
        repo.search_repository("persist", path_prefix=path)
    assert error.value.code == "invalid_path"


@pytest.mark.parametrize("revision", ["HEAD", "main", "head~1", "base:path", "--help", "0" * 40])
def test_runtime_revision_cannot_select_other_refs(source_repo: dict, revision: str) -> None:
    with pytest.raises(SourceToolError) as error:
        snapshot(source_repo).query_symbol("Store", revision=revision)
    assert error.value.code == "invalid_revision"


def test_constructor_rejects_short_refs_and_noncommit_objects(source_repo: dict) -> None:
    with pytest.raises(SourceToolError) as error:
        SnapshotRepository(source_repo["path"], repo_id="r" * 513, head_sha=source_repo["head"])
    assert error.value.code == "invalid_repository"
    for value in ("HEAD", source_repo["head"][:12], "--help", "z" * 40):
        with pytest.raises(SourceToolError) as error:
            SnapshotRepository(source_repo["path"], repo_id="r", head_sha=value)
        assert error.value.code == "invalid_commit"
    blob = git(source_repo["path"], "rev-parse", source_repo["head"] + ":README.md")
    with pytest.raises(SourceToolError) as error:
        SnapshotRepository(source_repo["path"], repo_id="r", head_sha=blob)
    assert error.value.code == "invalid_commit"
    repo = SnapshotRepository(source_repo["path"], repo_id="r", head_sha=source_repo["head"])
    with pytest.raises(SourceToolError) as error:
        repo.read_source("README.md", revision="base")
    assert error.value.code == "invalid_revision"


def test_symbol_ambiguity_and_qualified_definitions(source_repo: dict) -> None:
    repo = snapshot(source_repo)
    result = repo.query_symbol("persist", path_prefix="src/")
    assert {item["qualified_name"] for item in result["matches"]} == {"Store.persist", "Other.persist"}
    assert all(item["resolution"] == "syntactic" for item in result["matches"])
    qualified = repo.query_symbol("Store.persist", path_prefix="src/pipeline.py")
    assert len(qualified["matches"]) == 1
    assert qualified["matches"][0]["start_line"] == 3
    assert "return data + 'head'" in qualified["matches"][0]["code"]
    full = repo.query_symbol("src.pipeline.Store.persist", path_prefix="src/pipeline.py")
    assert full["matches"] == qualified["matches"]


def test_references_and_calls_include_unchanged_code_but_do_not_claim_receiver_resolution(source_repo: dict) -> None:
    repo = snapshot(source_repo)
    references = repo.query_symbol("Store.persist", kind="references", path_prefix="src")
    calls = repo.query_symbol("Store.persist", kind="calls", path_prefix="src")
    assert len(references["matches"]) == 3
    assert len(calls["matches"]) == 2
    assert {match["path"] for match in calls["matches"]} == {"src/pipeline.py", "src/unchanged.py"}
    assert all(match["name_only"] for match in references["matches"])
    assert references["coverage"]["semantic_resolution"] is False
    assert any("final name only" in warning for warning in calls["warnings"])


def test_literal_search_and_directory_boundary(source_repo: dict) -> None:
    repo = snapshot(source_repo)
    result = repo.search_repository("a.*b", path_prefix="README.md", context_lines=0)
    assert len(result["matches"]) == 1
    assert result["matches"][0]["matched_line"] == 1
    assert repo.search_repository("return", path_prefix="sr")["matches"] == []
    assert repo.search_repository("return", path_prefix="src/pipeline.py")["coverage"]["files_in_scope"] == 1


def test_result_limit_is_explicit_and_deterministic(source_repo: dict) -> None:
    repo = snapshot(source_repo)
    result = repo.query_symbol("persist", path_prefix="src", max_results=1)
    assert result["truncated"]
    assert result["coverage"]["matches_found"] == 2
    assert result["coverage"]["matches_returned"] == 1
    assert any("Result limit" in warning for warning in result["warnings"])
    assert result == repo.query_symbol("persist", path_prefix="src", max_results=1)


def test_skipped_binary_symlink_submodule_and_parse_errors_are_visible(source_repo: dict) -> None:
    repo = snapshot(source_repo)
    text = repo.search_repository("persist")
    reasons = text["coverage"]["skipped_reasons"]
    assert reasons["binary_or_non_utf8"] == 1
    assert reasons["unsupported_file_type"] == 2
    assert text["truncated"] and not text["coverage"]["complete"]
    assert "OUTSIDE_SECRET" not in str(text["matches"])
    symbols = repo.query_symbol("Store")
    assert symbols["coverage"]["syntax_error_count"] == 1
    assert symbols["coverage"]["excluded_non_python_files"] > 0
    assert symbols["coverage"]["skipped_reasons"]["python_parse_error"] == 1
    for path, code in [("binary.bin", "binary_or_non_utf8"), ("link.py", "unsupported_file_type"),
                       ("vendor/subproject", "unsupported_file_type"), ("empty.py", "empty_file")]:
        with pytest.raises(SourceToolError) as error:
            repo.read_source(path)
        assert error.value.code == code


def test_file_count_byte_size_and_inventory_limits_are_explicit(source_repo: dict) -> None:
    repo = snapshot(source_repo, max_file_bytes=10)
    assert repo.search_repository("persist")["coverage"]["skipped_reasons"]["file_size_limit"] > 0
    with pytest.raises(SourceToolError) as error:
        repo.read_source("src/pipeline.py")
    assert error.value.code == "file_size_limit"
    repo = snapshot(source_repo)
    repo.MAX_SCAN_FILES = 1
    result = repo.search_repository("persist", path_prefix="src")
    assert result["coverage"]["skipped_reasons"]["scan_file_limit"] == 1
    assert result["truncated"]
    repo = snapshot(source_repo)
    repo.MAX_SCAN_BYTES = 10
    result = repo.search_repository("persist", path_prefix="src")
    assert result["coverage"]["skipped_reasons"]["scan_byte_limit"] == 2
    assert result["coverage"]["bytes_scanned"] <= 10
    repo = snapshot(source_repo)
    repo.MAX_TREE_ENTRIES = 1
    result = repo.search_repository("persist")
    assert result["coverage"]["tree_entries_omitted"] > 0
    assert not result["coverage"]["complete"]


def test_definition_excerpt_clipping_and_real_source_line_numbers(source_repo: dict) -> None:
    path = source_repo["path"]
    (path / "long.py").write_text("@decorator\ndef large():\n" + "    value = 1\n" * 125)
    (path / "linebreaks.py").write_bytes("TEXT = 'a\u2028b'\r\n\fdef target():\r\n    return TEXT\r\n".encode())
    head = commit(path)
    repo = SnapshotRepository(path, repo_id="r", head_sha=head)
    result = repo.query_symbol("large", path_prefix="long.py")
    match = result["matches"][0]
    assert match["start_line"] == 1 and match["end_line"] == 120
    assert match["symbol_end_line"] == 127
    assert match["code_truncated"] and result["truncated"]
    result = repo.query_symbol("target", path_prefix="linebreaks.py")
    match = result["matches"][0]
    assert match["start_line"] == 2 and match["end_line"] == 3
    assert match["code"] == "\fdef target():\r\n    return TEXT\r\n"
    assert repo.read_source("linebreaks.py", start_line=2, end_line=2)["matches"][0]["code"] == "\fdef target():\r\n"


def test_source_ranges_validate_and_report_eof_clipping(source_repo: dict) -> None:
    repo = snapshot(source_repo)
    result = repo.read_source("src/pipeline.py", 8, 1000)
    assert result["truncated"] and result["warnings"]
    assert result["matches"][0]["end_line"] == 9
    for first, last in ((0, None), (True, None), (10, None), (4, 2)):
        with pytest.raises(SourceToolError):
            repo.read_source("src/pipeline.py", first, last)


def test_git_invocation_disables_shell_network_and_external_pager(source_repo: dict, monkeypatch) -> None:
    real_run = subprocess.run
    seen = []

    def spy(command, **kwargs):
        seen.append((command, kwargs))
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    snapshot(source_repo).read_source("src/unchanged.py")
    assert seen
    for command, kwargs in seen:
        assert kwargs["shell"] is False
        assert kwargs["timeout"] > 0
        assert kwargs["env"]["GIT_ALLOW_PROTOCOL"] == ""
        assert kwargs["env"]["GIT_NO_REPLACE_OBJECTS"] == "1"
        assert kwargs["env"]["GIT_NO_LAZY_FETCH"] == "1"
        assert "--no-pager" in command


def test_git_timeout_becomes_structured_error(source_repo: dict, monkeypatch) -> None:
    repo = snapshot(source_repo)

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(SourceToolError) as error:
        repo.search_repository("persist")
    assert error.value.code == "git_timeout"
