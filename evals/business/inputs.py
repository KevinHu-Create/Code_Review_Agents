"""Prepare complete, cutoff-safe repository windows without labels or network calls.

The trusted exporter may inspect the shared archive. Contender preparation reads
only its exported bundle. A no-tools contender receives integration patches and
bounded README/tree context, not the repository's complete source contents.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import shutil
import tempfile
from typing import Any, Iterator
from urllib.parse import quote

from evals.business import windowset as ws
from github_ai_review.repo_context import summarize_tree


MAX_README_CHARS = 4000
MAX_TREE_ENTRIES = 80
INPUT_POLICY = {
    "version": "frozen-window-inputs-v1",
    "diff_basis": "each_actual_first_parent_integration",
    "pr_text": "immutable_git_subject_only",
    "repository_context_snapshot": "window_cutoff",
    "readme_max_chars": MAX_README_CHARS,
    "tree_max_entries": MAX_TREE_ENTRIES,
    "no_tools_model_context": "integration patches plus bounded cutoff README and tree metadata",
    "full_source_in_no_tools_prompt": False,
    "source_access_if_enabled": "cutoff_safe_exported_bundle_only",
    "labels_in_input": False,
}


@dataclass(frozen=True)
class PreparedWindow:
    input_data: dict[str, Any]
    repo: Path
    files_by_event: dict[str, list[dict[str, Any]]]
    repo_context: dict[str, Any]
    warnings: list[str]
    input_policy: dict[str, Any]


def _frozen_definition() -> tuple[dict[str, Any], dict[str, Any]]:
    config = ws.validate_config(ws.read_json(ws.ROOT / "windows.json"))
    corpus = ws.read_json(ws.ROOT / "corpus.json")
    if corpus["config_sha256"] != ws.object_digest(config):
        raise ValueError("Corpus configuration digest mismatch")
    if corpus["corpus_sha256"] != ws.object_digest({k: v for k, v in corpus.items() if k != "corpus_sha256"}):
        raise ValueError("Corpus digest mismatch")
    return config, corpus


def _check_split(window: dict[str, Any], allow_holdout: bool) -> None:
    if window["split"] == "holdout" and not allow_holdout:
        raise ValueError("Holdout input requires explicit allow_holdout=True")


def prepare_window(window_id: str, output_dir: str | Path, allow_holdout: bool = False) -> dict[str, Any]:
    """Export only input.json/source.bundle; never overwrite an earlier packet."""
    config, corpus = _frozen_definition()
    view = ws.window_input(config, corpus, window_id)
    _check_split(view["window"], allow_holdout)
    output = Path(output_dir).resolve()
    if output.exists():
        raise FileExistsError(output)
    for protected in (ws.PROJECT / "evals", ws.PROJECT / "reports/recovery"):
        protected = protected.resolve()
        if output.is_relative_to(protected) or protected.is_relative_to(output):
            raise ValueError("Prepared input cannot overlap frozen inputs or recovery reports")
    with ws.repository(config) as repo, tempfile.TemporaryDirectory(prefix="tdtech-raw-window-") as directory:
        # Mechanical validation is trusted-side only, before the cutoff export.
        ws.validate_corpus(config, corpus, repo, ws.read_json(ws.ROOT / "discovery.json"))
        temporary_export = Path(directory) / "export"
        result = ws.export_window(config, corpus, repo, window_id, temporary_export, allow_holdout)
        output.mkdir(parents=True, exist_ok=False)
        # The authoring prompt/schema produced by the existing exporter stay in
        # this temporary trusted directory and never enter the contender packet.
        for name in ("input.json", "source.bundle"):
            shutil.copyfile(temporary_export / name, output / name)
    return {**result, "output": str(output), "input_policy": dict(INPUT_POLICY)}


def _commit(value: Any) -> str:
    if not isinstance(value, str) or not ws.SHA.fullmatch(value):
        raise ValueError("Expected a full Git commit SHA")
    return value


def load_event_files(repo: str | Path, event: dict[str, Any]) -> list[dict[str, Any]]:
    """Return every changed path using literal, individual first-parent diffs.

    Binary/non-UTF-8 patches are represented by metadata and explicit warnings;
    the complete original diff remains in the raw window archive. No Git diff
    header parsing is used to discover paths, and renames retain both paths.
    """
    parent, commit = _commit(event["parent"]), _commit(event["commit"])
    if ws.git(repo, "rev-parse", f"{commit}^1").decode().strip() != parent:
        raise ValueError("Integration parent is not the commit's actual first parent")
    paths = ws.changed_paths(repo, parent, commit)
    if paths != event["changed_paths"]:
        raise ValueError("Integration changed-path inventory differs from Git")
    raw_event_patch = ws.patch(repo, parent, commit)
    if ws.digest(raw_event_patch) != event["patch_sha256"]:
        raise ValueError("Integration patch digest differs from Git")
    if "patch" in event and event["patch"].encode("utf-8") != raw_event_patch:
        raise ValueError("Archived integration patch differs from Git")
    result = []
    for path in paths:
        options = ("--no-ext-diff", "--no-textconv", "--no-renames")
        raw = ws.git(repo, "--literal-pathspecs", "diff", *options, "--raw", "--no-abbrev", "-z",
                     parent, commit, "--", path)
        fields = raw.split(b"\0")
        if len(fields) != 3 or fields[-1] or fields[1].decode("utf-8") != path:
            raise ValueError("Expected exactly one literal path in per-file Git metadata")
        old_mode, new_mode, old_sha, new_sha, git_status = fields[0].decode("ascii").split()
        old_mode = old_mode.removeprefix(":")
        if git_status not in {"A", "D", "M", "T"}:
            raise ValueError("Unexpected status in no-renames integration diff")
        numstat = ws.git(repo, "--literal-pathspecs", "diff", *options, "--numstat", "-z",
                         parent, commit, "--", path).split(b"\0")
        if len(numstat) != 2 or numstat[-1]:
            raise ValueError("Expected one per-file line-count record")
        added, deleted, stat_path = numstat[0].split(b"\t", 2)
        if stat_path.decode("utf-8") != path:
            raise ValueError("Line-count path differs from the changed path")
        binary = added == b"-" or deleted == b"-"
        file_patch = ws.git(repo, "--literal-pathspecs", "diff", *options, "--binary", "--full-index",
                            "--unified=3", parent, commit, "--", path)
        warnings = []
        try:
            patch_text = file_patch.decode("utf-8")
        except UnicodeDecodeError:
            patch_text = None
            warnings.append("Non-UTF-8 diff has no textual review patch; raw bytes remain in the source bundle")
        if binary:
            patch_text = None
            warnings.append("Binary change has no textual review patch; complete binary diff is archived in input.json")
        has_text_hunks = bool(patch_text and any(line.startswith("@@ ") for line in patch_text.split("\n")))
        gitlink = "160000" in {old_mode, new_mode}
        if gitlink:
            warnings.append("Gitlink change exposes commit metadata only; submodule contents are not supplied")
        if patch_text is not None and not has_text_hunks:
            warnings.append("No text hunks: empty-file or mode-only change is represented by diff metadata")
        additions, deletions = (0, 0) if binary else (int(added), int(deleted))
        result.append({
            "filename": path, "status": {"A": "added", "D": "removed", "M": "modified", "T": "modified"}[git_status],
            "additions": additions, "deletions": deletions, "changes": additions + deletions,
            "patch": patch_text, "previous_filename": None,
            "file_id": f"{event['id']}:{quote(path, safe='')}", "event_id": event["id"],
            "base_commit": parent, "head_commit": commit, "git_status": git_status,
            "base_mode": old_mode, "head_mode": new_mode,
            "base_blob_sha": None if old_sha == "0" * 40 else old_sha,
            "head_blob_sha": None if new_sha == "0" * 40 else new_sha,
            "patch_sha256": ws.digest(file_patch), "patch_bytes": len(file_patch),
            "is_binary": binary, "line_counts_known": not binary,
            "has_text_hunks": has_text_hunks, "reviewable": patch_text is not None and not gitlink,
            "warnings": warnings,
        })
    return result


def _repo_context(repo: Path, cutoff: str) -> dict[str, Any]:
    records = ws.git(repo, "ls-tree", "-r", "-t", "-z", "--full-tree", cutoff).split(b"\0")
    entries = []
    for record in records:
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        mode, kind, sha = metadata.decode("ascii").split()
        entries.append({"path": raw_path.decode("utf-8"), "type": kind, "sha": sha, "mode": mode})
    entries.sort(key=lambda entry: entry["path"].encode("utf-8"))
    bounded = entries[:MAX_TREE_ENTRIES]
    context: dict[str, Any] = {
        "snapshot_commit": cutoff, "readme_excerpt": "", "readme_path": None,
        "readme_truncated": False, "tree_entries": bounded,
        "tree_summary": summarize_tree(bounded), "tree_total_entries": len(entries),
        "tree_truncated": len(entries) > len(bounded), "warnings": [],
    }
    if context["tree_truncated"]:
        context["warnings"].append(f"Tree context limited to {MAX_TREE_ENTRIES} of {len(entries)} entries")
    names = {"readme.md": 0, "readme.rst": 1, "readme.txt": 2, "readme": 3}
    candidates = [entry for entry in entries if entry["path"].lower() in names
                  and entry["mode"] in {"100644", "100755"}]
    if not candidates:
        context["warnings"].append("No regular root README found at the window cutoff")
        return context
    chosen = min(candidates, key=lambda entry: (names[entry["path"].lower()], entry["path"]))
    raw = ws.git(repo, "cat-file", "blob", chosen["sha"])
    context.update(readme_path=chosen["path"], readme_sha256=ws.digest(raw))
    try:
        readme = raw.decode("utf-8")
    except UnicodeDecodeError:
        context["warnings"].append("Cutoff README is not UTF-8 text; no excerpt supplied")
        return context
    if "\0" in readme:
        context["warnings"].append("Cutoff README contains binary data; no excerpt supplied")
        return context
    context["readme_excerpt"] = readme[:MAX_README_CHARS]
    context["readme_truncated"] = len(readme) > MAX_README_CHARS
    if context["readme_truncated"]:
        context["warnings"].append(f"README context limited to {MAX_README_CHARS} characters")
    return context


@contextmanager
def load_prepared_window(path: str | Path, *, allow_holdout: bool = False) -> Iterator[PreparedWindow]:
    """Verify a prepared packet and expose a temporary cutoff-only source clone."""
    path = Path(path).resolve()
    item = ws.read_json(path / "input.json")
    if item.get("input_sha256") != ws.object_digest({k: v for k, v in item.items() if k != "input_sha256"}):
        raise ValueError("Prepared input digest mismatch")
    config, corpus = _frozen_definition()
    expected = ws.window_input(config, corpus, item["window"]["id"])
    _check_split(expected["window"], allow_holdout)
    metadata = {k: v for k, v in item.items() if k not in {"input_sha256", "source_bundle_sha256"}}
    metadata["events"] = [{k: v for k, v in event.items() if k != "patch"} for event in item["events"]]
    if metadata != expected or any("patch" not in event for event in item["events"]):
        raise ValueError("Prepared input metadata differs from the frozen window")
    bundle = path / "source.bundle"
    if ws.digest(bundle.read_bytes()) != item["source_bundle_sha256"]:
        raise ValueError("Prepared source bundle digest mismatch")
    cutoff = _commit(item["cutoff_commit"])
    with tempfile.TemporaryDirectory(prefix="tdtech-prepared-window-") as directory:
        repo = Path(directory) / "source.git"
        ws.git(directory, "clone", "--quiet", "--bare", str(bundle), str(repo))
        refs = ws.git(repo, "for-each-ref", "--format=%(objectname) %(refname)").decode().splitlines()
        if refs != [f"{cutoff} refs/heads/window-cutoff"]:
            raise ValueError("Prepared bundle must expose only the exact window cutoff")
        # A forged/replaced bundle may have the right ref yet carry unreachable
        # future objects. Compare object reachability directly: git fsck also
        # rejects historical author-email formatting, unrelated to cutoff safety.
        reachable = set(ws.git(repo, "rev-list", "--objects", "--no-object-names", cutoff).splitlines())
        available = set(ws.git(repo, "cat-file", "--batch-all-objects",
                               "--batch-check=%(objectname)").splitlines())
        if available != reachable:
            raise ValueError("Prepared bundle contains objects outside cutoff history")
        files_by_event = {}
        warnings = []
        for event in item["events"]:
            ws.git(repo, "merge-base", "--is-ancestor", event["commit"], cutoff)
            files = load_event_files(repo, event)
            files_by_event[event["id"]] = files
            warnings.extend(f"{event['id']} {row['filename']!r}: {warning}"
                            for row in files for warning in row["warnings"])
        context = _repo_context(repo, cutoff)
        warnings.extend(context["warnings"])
        yield PreparedWindow(item, repo, files_by_event, context, warnings, dict(INPUT_POLICY))
