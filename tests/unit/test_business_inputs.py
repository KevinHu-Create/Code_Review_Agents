"""Synthetic Git contracts for contender inputs; no target execution or APIs."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess

import pytest

from evals.business import inputs
from evals.business import windowset as ws


def commit(repo, at, subject):
    ws.git(repo, "add", "--all")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_DATE=at, GIT_COMMITTER_DATE=at,
               GIT_AUTHOR_NAME="Synthetic", GIT_AUTHOR_EMAIL="test@example.invalid",
               GIT_COMMITTER_NAME="Synthetic", GIT_COMMITTER_EMAIL="test@example.invalid")
    subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null",
                    "commit", "--quiet", "-m", subject], env=env, check=True)
    return ws.git(repo, "rev-parse", "HEAD").decode().strip()


@pytest.fixture
def frozen_source(tmp_path, monkeypatch, request):
    repo = tmp_path / "upstream"
    repo.mkdir()
    ws.git(repo, "init", "--quiet", "--initial-branch=master")
    for path, contents in {
        "README.md": "BASELINE README\n", "app.py": "value = 0\n",
        "remove.txt": "deleted content\n", "empty-removed.txt": "",
        "old-name.txt": "renamed content\n", "mode.sh": "echo example\n",
    }.items():
        (repo / path).write_text(contents, encoding="utf-8")
    (repo / "binary.bin").write_bytes(b"\0baseline")
    (repo / "directory").mkdir()
    for index in range(90):
        (repo / "directory" / f"context-{index:03d}.txt").write_text("unchanged source\n")
    commits = [commit(repo, "2024-02-20T12:00:00Z", "Baseline")]
    if getattr(request, "param", None) == "malformed_historical_email":
        raw = ws.git(repo, "cat-file", "commit", commits[0])
        malformed = raw.replace(b"<test@example.invalid>", b"<test@example.invalid", 1)
        result = subprocess.run(["git", "-C", str(repo), "hash-object", "--literally",
                                 "-t", "commit", "-w", "--stdin"], input=malformed,
                                check=True, capture_output=True)
        commits[0] = result.stdout.decode().strip()
        ws.git(repo, "update-ref", "refs/heads/master", commits[0])
    (repo / "app.py").write_text("value = 1\n")
    (repo / "remove.txt").unlink()
    (repo / "empty-removed.txt").unlink()
    (repo / "empty-added.txt").write_text("")
    (repo / "old-name.txt").rename(repo / "new-name.txt")
    (repo / "mode.sh").chmod(0o755)
    (repo / "binary.bin").write_bytes(b"\0changed")
    unusual_paths = ["--option.py", ":(glob)*", "tabs\tand\nnewlines.py", "brackets[1]*.py"]
    for path in unusual_paths:
        (repo / path).write_text(f"unique path {path!r}\ndiff --git a/fake b/fake\n", encoding="utf-8")
    commits.append(commit(repo, "2024-03-10T12:00:00Z", "First integration"))
    (repo / "app.py").write_text("value = 0\n")
    (repo / "README.md").write_text("MARCH CUTOFF README\n" + "x" * 5000)
    commits.append(commit(repo, "2024-03-20T12:00:00Z", "Restore app within the window"))
    (repo / "README.md").write_text("APRIL FUTURE README\n")
    (repo / "future-only.txt").write_text("future evidence\n")
    commits.append(commit(repo, "2024-04-10T12:00:00Z", "Later integration"))
    (repo / "holdout-only.txt").write_text("synthetic holdout\n")
    commits.append(commit(repo, "2024-08-10T12:00:00Z", "Synthetic holdout integration"))
    source_bundle = tmp_path / "all-source.bundle"
    ws.git(repo, "bundle", "create", str(source_bundle), "refs/heads/master")
    config = {
        "dataset_id": "synthetic-input-contracts", "repository": "example/synthetic",
        "branch": "master", "source_ref": "refs/heads/master",
        "source_bundle": "all-source.bundle", "source_bundle_sha256": ws.digest(source_bundle.read_bytes()),
        "collection_start": "2024-03-01T00:00:00Z", "collection_end": "2024-09-01T00:00:00Z",
        "windows": [
            {"id": "dev-mar", "split": "development", "start": "2024-03-01T00:00:00Z", "end": "2024-04-01T00:00:00Z"},
            {"id": "dev-apr", "split": "development", "start": "2024-04-01T00:00:00Z", "end": "2024-05-01T00:00:00Z"},
            {"id": "dev-mar-apr", "split": "development", "start": "2024-03-01T00:00:00Z", "end": "2024-05-01T00:00:00Z"},
            {"id": "holdout-aug", "split": "holdout", "start": "2024-08-01T00:00:00Z", "end": "2024-09-01T00:00:00Z"},
        ],
    }
    discovery = {"stats": {"complete": True, "total_count": 0}, "items": []}
    corpus = ws.make_corpus(config, repo, discovery)
    data = tmp_path / "frozen-data"
    data.mkdir()
    for name, value in (("windows.json", config), ("corpus.json", corpus), ("discovery.json", discovery)):
        ws.write_new(data / name, value)
    (data / "ANNOTATE.en.md").write_text("ANNOTATOR ONLY DO NOT EXPOSE\n")
    (data / "finding.schema.json").write_text('{"title": "ANNOTATOR ONLY"}\n')
    monkeypatch.setattr(ws, "ROOT", data)
    monkeypatch.setattr(ws, "PROJECT", tmp_path)
    return {"repo": repo, "config": config, "corpus": corpus, "commits": commits,
            "output": tmp_path / "prepared", "unusual_paths": unusual_paths}


def test_prepare_exports_only_raw_input_and_cutoff_bundle(frozen_source):
    output = frozen_source["output"]
    result = inputs.prepare_window("dev-mar", output)
    assert {path.name for path in output.iterdir()} == {"input.json", "source.bundle"}
    raw = ws.read_json(output / "input.json")
    assert len(raw["events"]) == 2
    assert raw["events"][0]["pr"] is None
    assert raw["events"][0]["subject"] == "First integration"
    assert result["input_sha256"] == raw["input_sha256"]
    assert result["labels_in_export"] is False
    assert "ANNOTATOR ONLY" not in (output / "input.json").read_text()
    before = (output / "input.json").read_bytes()
    with pytest.raises(FileExistsError):
        inputs.prepare_window("dev-mar", output)
    assert (output / "input.json").read_bytes() == before


def test_prepared_load_keeps_each_integration_and_uses_only_cutoff_context(frozen_source):
    inputs.prepare_window("dev-mar", frozen_source["output"])
    with inputs.load_prepared_window(frozen_source["output"]) as prepared:
        events = prepared.input_data["events"]
        assert [event["commit"] for event in events] == frozen_source["commits"][1:3]
        patches = [next(file for file in prepared.files_by_event[event["id"]] if file["filename"] == "app.py")["patch"]
                   for event in events]
        assert "+value = 1" in patches[0] and "-value = 1" in patches[1]
        assert ws.git(prepared.repo, "show", f"{events[0]['parent']}:app.py") == b"value = 0\n"
        assert ws.git(prepared.repo, "show", f"{events[-1]['commit']}:app.py") == b"value = 0\n"
        context = prepared.repo_context
        assert context["readme_excerpt"].startswith("MARCH CUTOFF README")
        assert len(context["readme_excerpt"]) == 4000 and context["readme_truncated"]
        assert len(context["tree_entries"]) == 80 and context["tree_truncated"]
        assert context["snapshot_commit"] == frozen_source["commits"][2]
        assert "future-only.txt" not in [entry["path"] for entry in context["tree_entries"]]
        assert prepared.input_policy["full_source_in_no_tools_prompt"] is False
        for future in frozen_source["commits"][3:]:
            with pytest.raises(subprocess.CalledProcessError):
                ws.git(prepared.repo, "cat-file", "-e", future)
        repo = prepared.repo
    assert not repo.exists()


def test_every_literal_path_has_metadata_even_without_text_hunks(frozen_source):
    event = frozen_source["corpus"]["events"][0]
    files = inputs.load_event_files(frozen_source["repo"], event)
    by_path = {file["filename"]: file for file in files}
    assert list(by_path) == event["changed_paths"]
    assert len({file["file_id"] for file in files}) == len(files)
    for path in frozen_source["unusual_paths"]:
        assert f"unique path {path!r}" in by_path[path]["patch"]
        assert by_path[path]["additions"] == 2
        assert by_path[path]["head_commit"] == event["commit"]
    assert by_path["old-name.txt"]["status"] == "removed"
    assert by_path["new-name.txt"]["status"] == "added"
    assert by_path["remove.txt"]["deletions"] == 1
    assert by_path["remove.txt"]["head_blob_sha"] is None
    binary = by_path["binary.bin"]
    assert binary["is_binary"] and not binary["line_counts_known"]
    assert binary["patch"] is None and not binary["reviewable"] and binary["warnings"]
    for path in ("empty-added.txt", "empty-removed.txt", "mode.sh"):
        assert by_path[path]["patch"]
        assert not by_path[path]["has_text_hunks"]
        assert by_path[path]["warnings"]
    assert by_path["mode.sh"]["base_mode"] == "100644"
    assert by_path["mode.sh"]["head_mode"] == "100755"


def rewrite_input(path, mutate):
    data = ws.read_json(path / "input.json")
    mutate(data)
    data["input_sha256"] = ws.object_digest({key: value for key, value in data.items() if key != "input_sha256"})
    (path / "input.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize("mutation", ["omit_event", "omit_path", "subject", "extra_label", "patch"])
def test_recomputed_packet_digest_cannot_hide_changed_inputs(frozen_source, mutation):
    output = frozen_source["output"]
    inputs.prepare_window("dev-mar", output)

    def mutate(data):
        if mutation == "omit_event":
            data["events"].pop()
        elif mutation == "omit_path":
            data["events"][0]["changed_paths"].pop()
        elif mutation == "subject":
            data["events"][0]["subject"] = "Mutable title instead of immutable Git subject"
        elif mutation == "extra_label":
            data["bugs"] = ["oracle label"]
        else:
            data["events"][0]["patch"] += "invented diff\n"

    rewrite_input(output, mutate)
    with pytest.raises(ValueError):
        with inputs.load_prepared_window(output):
            pytest.fail("Tampered contender inputs were accepted")


@pytest.mark.parametrize("target", ["input.json", "source.bundle"])
def test_packet_content_digest_detects_tampering(frozen_source, target):
    output = frozen_source["output"]
    inputs.prepare_window("dev-mar", output)
    if target == "input.json":
        data = ws.read_json(output / target)
        data["events"][0]["subject"] += " altered"
        (output / target).write_text(json.dumps(data))
    else:
        (output / target).write_bytes((output / target).read_bytes() + b"altered")
    with pytest.raises(ValueError, match="digest mismatch"):
        with inputs.load_prepared_window(output):
            pytest.fail("Altered artifact was accepted")


def test_loader_rejects_future_objects_even_when_only_cutoff_ref_is_advertised(frozen_source):
    output = frozen_source["output"]
    inputs.prepare_window("dev-mar", output)
    full_bundle = (ws.PROJECT / "all-source.bundle").read_bytes()
    old_ref = f"{frozen_source['commits'][-1]} refs/heads/master".encode()
    cutoff_ref = f"{frozen_source['commits'][2]} refs/heads/window-cutoff".encode()
    assert old_ref in full_bundle
    (output / "source.bundle").write_bytes(full_bundle.replace(old_ref, cutoff_ref, 1))
    rewrite_input(output, lambda data: data.update(source_bundle_sha256=ws.digest((output / "source.bundle").read_bytes())))
    with pytest.raises(ValueError, match="outside cutoff history"):
        with inputs.load_prepared_window(output):
            pytest.fail("Future objects leaked into the contender repository")


@pytest.mark.parametrize("frozen_source", ["malformed_historical_email"], indirect=True)
def test_cutoff_safe_history_does_not_require_fsck_clean_author_metadata(frozen_source):
    output = frozen_source["output"]
    inputs.prepare_window("dev-mar", output)
    with inputs.load_prepared_window(output) as prepared:
        with pytest.raises(subprocess.CalledProcessError) as failure:
            ws.git(prepared.repo, "fsck", "--full", "--no-reflogs", "--unreachable")
        assert b"badEmail" in failure.value.stderr
        assert len(prepared.input_data["events"]) == 2
        for future in frozen_source["commits"][3:]:
            with pytest.raises(subprocess.CalledProcessError):
                ws.git(prepared.repo, "cat-file", "-e", future)


def test_actual_first_parent_and_full_path_inventory_are_required(frozen_source):
    event = deepcopy(frozen_source["corpus"]["events"][1])
    event["parent"] = frozen_source["commits"][0]
    with pytest.raises(ValueError, match="actual first parent"):
        inputs.load_event_files(frozen_source["repo"], event)
    event = deepcopy(frozen_source["corpus"]["events"][0])
    event["changed_paths"].pop()
    with pytest.raises(ValueError, match="changed-path"):
        inputs.load_event_files(frozen_source["repo"], event)


def test_merge_diff_includes_integrated_resolution_against_actual_first_parent(tmp_path):
    repo = tmp_path / "merge-source"
    repo.mkdir()
    ws.git(repo, "init", "--quiet", "--initial-branch=master")
    (repo / "topic.txt").write_text("baseline\n")
    commit(repo, "2024-02-20T12:00:00Z", "Baseline")
    ws.git(repo, "checkout", "--quiet", "-b", "topic")
    (repo / "topic.txt").write_text("topic proposal\n")
    topic_commit = commit(repo, "2024-03-01T12:00:00Z", "Topic")
    ws.git(repo, "checkout", "--quiet", "master")
    (repo / "main.txt").write_text("already on master\n")
    first_parent = commit(repo, "2024-03-02T12:00:00Z", "Master change")
    ws.git(repo, "-c", "user.name=Synthetic", "-c", "user.email=test@example.invalid",
           "merge", "--no-commit", "--no-ff", "topic")
    (repo / "topic.txt").write_text("integration resolution\n")
    merged = commit(repo, "2024-03-03T12:00:00Z", "Merge with integration resolution")
    event = {
        "id": f"commit-{merged}", "parent": first_parent, "commit": merged,
        "changed_paths": ws.changed_paths(repo, first_parent, merged),
        "patch_sha256": ws.digest(ws.patch(repo, first_parent, merged)),
    }
    files = inputs.load_event_files(repo, event)
    assert [file["filename"] for file in files] == ["topic.txt"]
    assert "+integration resolution" in files[0]["patch"]
    assert "topic proposal" not in files[0]["patch"]
    event["parent"] = topic_commit
    with pytest.raises(ValueError, match="actual first parent"):
        inputs.load_event_files(repo, event)


def test_non_utf8_text_diff_is_explicitly_unreviewable(frozen_source):
    repo = frozen_source["repo"]
    parent = frozen_source["commits"][-1]
    (repo / "non-utf8.txt").write_bytes(b"non UTF-8 \xff\n")
    head = commit(repo, "2024-08-20T12:00:00Z", "Non-UTF-8 fixture")
    event = {"id": f"commit-{head}", "parent": parent, "commit": head,
             "changed_paths": ws.changed_paths(repo, parent, head),
             "patch_sha256": ws.digest(ws.patch(repo, parent, head))}
    file = inputs.load_event_files(repo, event)[0]
    assert file["filename"] == "non-utf8.txt"
    assert file["patch"] is None and not file["reviewable"]
    assert file["warnings"][0].startswith("Non-UTF-8")


def test_holdout_requires_explicit_opt_in_for_prepare_and_load(frozen_source):
    output = frozen_source["output"]
    with pytest.raises(ValueError, match="Holdout"):
        inputs.prepare_window("holdout-aug", output)
    assert not output.exists()
    inputs.prepare_window("holdout-aug", output, allow_holdout=True)
    with pytest.raises(ValueError, match="Holdout"):
        with inputs.load_prepared_window(output):
            pytest.fail("Synthetic holdout loaded without permission")
    with inputs.load_prepared_window(output, allow_holdout=True) as prepared:
        assert prepared.input_data["window"]["split"] == "holdout"


def test_output_cannot_overlap_frozen_inputs(frozen_source):
    with pytest.raises(ValueError, match="overlap"):
        inputs.prepare_window("dev-mar", ws.PROJECT / "evals" / "new-output")


def test_context_is_deterministic_across_temporary_clones(frozen_source):
    output = frozen_source["output"]
    inputs.prepare_window("dev-mar", output)
    with inputs.load_prepared_window(output) as first:
        first_context, first_files = first.repo_context, first.files_by_event
    with inputs.load_prepared_window(output) as second:
        assert second.repo_context == first_context
        assert second.files_by_event == first_files
