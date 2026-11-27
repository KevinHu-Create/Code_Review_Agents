"""Synthetic contract tests, NOT annotated benchmark questions or model scores."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess

import pytest

from evals.business import windowset as ws


@pytest.fixture
def sample(tmp_path, request):
    repo = tmp_path / "repo"
    repo.mkdir()
    ws.git(repo, "init", "--quiet", "--initial-branch=master")
    fix_at = getattr(request, "param", "2024-04-10T12:00:00Z")
    commits = []
    for when, subject, text in [
        ("2024-02-20T12:00:00Z", "Baseline", "result = 0\n"),
        ("2024-03-10T12:00:00Z", "Introduce (#1)", "result = 1 / 0\n"),
        (fix_at, "Fix (#2)", "result = 1\n"),
        ("2024-08-10T12:00:00Z", "Later change (#3)", "result = 2\n"),
    ]:
        (repo / "a.py").write_text(text)
        (repo / "caller.py").write_text("from a import result\n")
        ws.git(repo, "add", ".")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when,
                   GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                   GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
        subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m", subject],
                       env=env, check=True)
        commits.append(ws.git(repo, "rev-parse", "HEAD").decode().strip())
    config = deepcopy(ws.read_json(ws.ROOT / "windows.json"))
    config["windows"] = [w for w in config["windows"] if w["id"] in {"dev-mar", "dev-apr", "dev-mar-apr", "holdout-aug"}]
    items = [{"number": n, "created_at": when, "user": {"id": n, "login": f"author-{n}"},
              "pull_request": {"merged_at": when}}
             for n, when in enumerate(("2024-03-10T12:00:00Z", fix_at, "2024-08-10T12:00:00Z"), 1)]
    discovery = {"stats": {"complete": True, "total_count": 3}, "items": items}
    corpus = ws.make_corpus(config, repo, discovery)
    return config, corpus, repo, discovery, commits



def test_window_boundaries_combined_union_and_author_metadata(sample):
    config, corpus, repo, discovery, _ = sample
    ws.validate_corpus(config, corpus, repo, discovery)
    mar = ws.window_input(config, corpus, "dev-mar")
    apr = ws.window_input(config, corpus, "dev-apr")
    combined = ws.window_input(config, corpus, "dev-mar-apr")
    assert combined["events"] == mar["events"] + apr["events"]
    assert apr["baseline_commit"] == mar["cutoff_commit"]
    assert len(combined["events"]) == 2
    assert combined["events"][0]["pr"]["author"]["login"] == "author-1"
    assert combined["events"][0]["contributors"][0]["name"] == "Test"


def test_half_open_boundaries(sample):
    config, corpus, _, _, _ = sample
    config["windows"][0]["end"] = "2024-03-10T12:00:00Z"
    assert ws.window_input(config, corpus, "dev-mar")["events"] == []
    config["windows"][0]["end"] = "2024-03-10T12:00:01Z"
    assert len(ws.window_input(config, corpus, "dev-mar")["events"]) == 1


@pytest.mark.parametrize("mutation", ["incomplete", "duplicate", "missing", "wrong_merge_sha"])
def test_bad_discovery_never_publishes_partial_corpus(sample, mutation):
    config, _, repo, discovery, _ = sample
    if mutation == "incomplete":
        discovery["stats"]["complete"] = False
    elif mutation == "duplicate":
        discovery["items"][1] = deepcopy(discovery["items"][0])
    elif mutation == "missing":
        discovery["items"].pop()
        discovery["stats"]["total_count"] -= 1
    else:
        discovery["items"][0]["merge_commit_sha"] = "f" * 40
    with pytest.raises(ValueError):
        ws.make_corpus(config, repo, discovery)


def test_supplemental_pr_not_silently_lost_and_ghost_not_counted_as_known_author(sample):
    config, _, repo, discovery, _ = sample
    missing = discovery["items"].pop(0)
    missing["user"] = {"login": "ghost", "id": 10137}
    discovery["supplemental_prs"] = [missing]
    discovery["stats"]["total_count"] -= 1
    corpus = ws.make_corpus(config, repo, discovery)
    assert corpus["discovery_count"] == 3 and corpus["search_omitted_prs"] == [1]
    result = ws.summary(config, corpus)["windows"][0]
    assert result["pr_authors"] == 0 and result["unresolved_author_prs"] == 1


def test_corpus_tampering_detected_even_with_recomputed_digest(sample):
    config, corpus, repo, discovery, _ = sample
    corpus["events"][0]["changed_paths"] = []
    corpus["corpus_sha256"] = ws.object_digest({k: v for k, v in corpus.items() if k != "corpus_sha256"})
    with pytest.raises(ValueError, match="differs"):
        ws.validate_corpus(config, corpus, repo, discovery)


def test_overlapping_splits_are_forbidden(sample):
    config, *_ = sample
    config["windows"][-1]["start"] = "2024-03-01T00:00:00Z"
    with pytest.raises(ValueError, match="overlap"):
        ws.validate_config(config)


def test_export_has_whole_diffs_and_past_source_but_no_future_objects(sample, tmp_path):
    config, corpus, repo, _, commits = sample
    output = tmp_path / "export"
    result = ws.export_window(config, corpus, repo, "dev-mar", output)
    item = ws.read_json(output / "input.json")
    assert result["labels_in_export"] is False
    assert "result = 1 / 0" in item["events"][0]["patch"]
    assert "chunks" not in json.dumps(item) and "bugs" not in item
    clone = tmp_path / "cutoff.git"
    ws.git(tmp_path, "clone", "--bare", "--quiet", str(output / "source.bundle"), str(clone))
    assert ws.git(clone, "show", f"{commits[0]}:caller.py") == b"from a import result\n"
    for future in commits[2:]:
        with pytest.raises(subprocess.CalledProcessError):
            ws.git(clone, "cat-file", "-e", future)
    assert ws.digest((output / "source.bundle").read_bytes()) == item["source_bundle_sha256"]
    with pytest.raises(FileExistsError):
        ws.export_window(config, corpus, repo, "dev-mar", output)


def test_holdout_needs_explicit_opt_in(sample, tmp_path):
    config, corpus, repo, _, _ = sample
    output = tmp_path / "holdout"
    with pytest.raises(ValueError, match="Holdout"):
        ws.export_window(config, corpus, repo, "holdout-aug", output)
    assert not output.exists()


@pytest.mark.parametrize("window_id", ["dev-mar", "dev-apr", "dev-mar-apr", "holdout-aug"])
def test_annotation_packet_has_only_its_question_and_no_future_source(sample, tmp_path, window_id):
    config, corpus, repo, _, commits = sample
    window = next(w for w in config["windows"] if w["id"] == window_id)
    result = ws.export_annotation(config, corpus, repo, window["split"], tmp_path / "annotation",
                                  allow_holdout=True, window_id=window_id)
    task = ws.read_json(tmp_path / "annotation/annotation-task.json")
    item = ws.read_json(tmp_path / "annotation/input.json")
    assert result["question_count"] == len(task["windows"]) == 1
    assert task["windows"] == [window] and item["window"] == window
    assert task["packet_contract"] == "single-window-source-cutoff-1"
    assert task["output"] == f"golden.findings.{window_id}.draft.json"
    assert task["purpose"] == "reference_annotation_only_not_a_contender_input"
    assert len(list((tmp_path / "annotation").glob("*.bundle"))) == 1
    assert all(window["start"] <= e["integrated_at"] < window["end"] for e in item["events"])
    assert task["input_sha256"] == item["input_sha256"] == ws.object_digest(
        {k: v for k, v in item.items() if k != "input_sha256"})
    assert task["source_bundle_sha256"] == ws.digest((tmp_path / "annotation/source.bundle").read_bytes())
    assert task["prompt_sha256"] == ws.digest((tmp_path / "annotation/ANNOTATE.en.md").read_bytes())
    clone = tmp_path / "annotation.git"
    ws.git(tmp_path, "clone", "--bare", "--quiet", str(tmp_path / "annotation/source.bundle"), str(clone))
    assert ws.git(clone, "show", f"{item['cutoff_commit']}:caller.py") == b"from a import result\n"
    for event in corpus["events"]:
        if event["integrated_at"] >= window["end"]:
            with pytest.raises(subprocess.CalledProcessError):
                ws.git(clone, "cat-file", "-e", event["commit"])


@pytest.mark.parametrize("window_id,split,allow,reason", [
    (None, "development", False, "requires --window"),
    ("holdout-aug", "development", True, "another split"),
    ("unknown", "development", False, "Unknown"),
    ("holdout-aug", "holdout", False, "--allow-holdout"),
])
def test_annotation_rejects_broad_or_wrong_scope_before_writing(sample, tmp_path, window_id, split, allow, reason):
    config, corpus, repo, _, _ = sample
    output = tmp_path / "refused"
    with pytest.raises(ValueError, match=reason):
        ws.export_annotation(config, corpus, repo, split, output, allow, window_id=window_id)
    assert not output.exists()


def test_write_new_preserves_existing_file(tmp_path):
    path = tmp_path / "input.json"
    ws.write_new(path, {"original": True})
    with pytest.raises(FileExistsError):
        ws.write_new(path, {"overwrite": True})
    assert ws.read_json(path) == {"original": True}


def test_current_real_inventory_is_nonempty_and_has_no_prefabricated_chunks():
    config, corpus = ws.read_json(ws.ROOT / "windows.json"), ws.read_json(ws.ROOT / "corpus.json")
    ws.validate_config(config)
    assert len(config["windows"]) == 10
    assert len(corpus["events"]) == 97 and corpus["discovery_count"] == 96
    assert corpus["search_omitted_prs"] == [6316]
    assert config["annotation"]["status"] == "pending"
    assert len(ws.window_input(config, corpus, "dev-mar-jun")["events"]) == 66
    assert not any("chunks" in event or "expected_bugs" in event for event in corpus["events"])
