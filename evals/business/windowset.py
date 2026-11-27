#!/usr/bin/env python3
"""Build/check/export a real repository-window dataset; never call an LLM.

One shared Git bundle, one corpus, one window list. Diffs are derived at export,
not hand-picked or pre-chunked. Reference finding annotation is a separate step.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parents[1]
sys.path[:0] = [str(PROJECT), str(PROJECT / "src")]
SHA = re.compile(r"[0-9a-f]{40}\Z")
TASK = (
    "Review every integration in this fixed repository window, including all files and authors. "
    "Report specific findings worth reviewer attention, including conditional concerns. "
    "Describe the concern, relevant scenario and affected code; preserve lower-level findings "
    "and consolidate duplicates. Use only source history before the exclusive end cutoff. "
    "Do not require runtime reproduction, proof of a defect or confirmation of a repair."
)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def object_digest(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())


def write_new(path, value):
    """Never silently overwrite a frozen corpus, annotation or earlier export."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False)
        stream.write("\n")


def timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        raise ValueError(f"Expected whole-second UTC timestamp: {value!r}")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def utc(value):
    return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS="1",
               GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null",
                           "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
                           "-C", str(repo), *args], check=True, capture_output=True, env=env,
                          timeout=120).stdout


@contextmanager
def repository(config):
    bundle = PROJECT / config["source_bundle"]
    if digest(bundle.read_bytes()) != config["source_bundle_sha256"]:
        raise ValueError("Source bundle digest mismatch")
    with tempfile.TemporaryDirectory(prefix="tdtech-window-source-") as directory:
        repo = Path(directory) / "source.git"
        git(directory, "clone", "--quiet", "--bare", str(bundle), str(repo))
        yield repo


def validate_config(config):
    start, end = timestamp(config["collection_start"]), timestamp(config["collection_end"])
    if start >= end or not config["windows"]:
        raise ValueError("Empty collection/windows")
    ids = set()
    for window in config["windows"]:
        lo, hi = timestamp(window["start"]), timestamp(window["end"])
        if not start <= lo < hi <= end or window["split"] not in {"development", "holdout"}:
            raise ValueError("Invalid window interval/split")
        if not re.fullmatch(r"[a-z0-9-]+", window["id"]) or window["id"] in ids:
            raise ValueError("Duplicate or invalid window ID")
        ids.add(window["id"])
    for a in config["windows"]:
        for b in config["windows"]:
            if a["split"] != b["split"] and max(a["start"], b["start"]) < min(a["end"], b["end"]):
                raise ValueError("Development and holdout intervals overlap")
    return config


def history(repo, ref):
    # Full first-parent traversal: Git's --since can hide old-dated descendants.
    rows = git(repo, "log", ref, "--first-parent", "--reverse",
               "--format=%H%x09%P%x09%cI%x09%an%x09%ae%x09%s").decode().splitlines()
    result = []
    for row in rows:
        sha, parents, when, author, email, subject = row.split("\t", 5)
        match = re.search(r"^Merge pull request #(\d+)\b|\(#(\d+)\)$", subject)
        result.append({"commit": sha, "parents": parents.split(), "committed_at": utc(when),
                       "commit_author": {"name": author, "email": email}, "subject": subject,
                       "pr_number_hint": int(next(x for x in match.groups() if x)) if match else None})
    return result


def discover(config, repo):
    """Reuse complete production pagination; retain raw audit responses separately.

    The base filter is also enforced for its non-search fallback. No local PR
    number inferred from Git is accepted without matching a GitHub merged PR.
    """
    from github_ai_review.github_service import GitHubChangeService
    from github_ai_review.pr_discovery import CompletePRDiscovery

    service = GitHubChangeService(config["repository"], token=os.environ.get("GITHUB_TOKEN"))
    filters = {"repo": config["repository"], "status": "merged",
               "after": config["collection_start"][:10], "before": config["collection_end"][:10]}

    class BranchDiscovery(CompletePRDiscovery):
        def _matches(self, item):
            if not isinstance(item.get("base", {}).get("ref"), str):
                raise ValueError("PR list omitted base branch")
            return item["base"]["ref"] == config["branch"] and super()._matches(item)

    collector = BranchDiscovery(service.session, service.api_url, filters,
                                lambda f: service.build_search_query(f) + f" base:{config['branch']}")
    try:
        items = collector.run()
        # GitHub search can omit e.g. deleted-account PRs even with
        # incomplete_results=false. Cross-check the independent Git ledger.
        present = {item["number"] for item in items}
        hints = {row["pr_number_hint"] for row in history(repo, config["source_ref"])
                 if config["collection_start"] <= row["committed_at"] < config["collection_end"]}
        supplemental = []
        for number in sorted(hints - present - {None}):
            response = collector._get(f"{service.api_url}/repos/{config['repository']}/pulls/{number}", {})
            value = response.json()
            if value.get("number") != number or not collector._matches(value):
                raise ValueError(f"Git PR #{number} cannot be reconciled with GitHub")
            supplemental.append(value)
    finally:
        service.session.close()
    return {"collected_at": datetime.now(timezone.utc).isoformat(), "query": collector.query,
            "stats": collector.stats, "items": items, "supplemental_prs": supplemental,
            "reconciliation": "Search inventory plus individually verified Git PR hints; unmatched/ambiguous mappings fail closed."}


def changed_paths(repo, parent, commit):
    # No rename heuristic can silently hide an old path: retain deletion+addition.
    raw = git(repo, "diff", "--name-only", "--no-renames", "-z", parent, commit, "--")
    return [value.decode("utf-8") for value in raw.split(b"\0") if value]


def patch(repo, parent, commit):
    return git(repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--binary",
               "--full-index", "--unified=3", parent, commit, "--")


def make_corpus(config, repo, discovery):
    validate_config(config)
    stats, items = discovery["stats"], discovery["items"]
    if stats.get("complete") is not True or stats.get("total_count") != len(items):
        raise ValueError("Incomplete discovery")
    combined = items + discovery.get("supplemental_prs", [])
    prs = {item["number"]: item for item in combined}
    if len(prs) != len(combined):
        raise ValueError("Duplicate PR in discovery")
    rows = history(repo, config["source_ref"])
    selected = [row for row in rows if config["collection_start"] <= row["committed_at"] < config["collection_end"]]
    if not selected:
        raise ValueError("No integrations in collection interval")
    events, linked = [], set()
    previous = selected[0]["parents"][0]
    prior_time = config["collection_start"]
    for row in selected:
        if not row["parents"] or row["parents"][0] != previous:
            raise ValueError("Time filtering broke the first-parent chain; manual boundary reconciliation required")
        pr = row["pr_number_hint"]
        item = prs.get(pr) if pr is not None else None
        if pr is not None and item is None:
            raise ValueError(f"Git PR #{pr} not in complete GitHub inventory")
        when = row["committed_at"]
        pr_metadata = None
        if item:
            if item.get("merge_commit_sha") is not None and item["merge_commit_sha"] != row["commit"]:
                raise ValueError("GitHub merge SHA disagrees with Git integration")
            if pr in linked:
                raise ValueError(f"Ambiguous repeated PR mapping: #{pr}")
            when = item.get("pull_request", {}).get("merged_at") or item.get("merged_at")
            if not config["collection_start"] <= when < config["collection_end"]:
                raise ValueError("PR merge outside collection interval")
            if abs((timestamp(when) - timestamp(row["committed_at"])).total_seconds()) > 300:
                raise ValueError(f"PR #{pr} merge time disagrees with Git integration; inspect mapping")
            author = item.get("user") or {}
            if not isinstance(author.get("login"), str) or type(author.get("id")) is not int:
                raise ValueError("PR author identity missing")
            pr_metadata = {"number": pr, "url": f"https://github.com/{config['repository']}/pull/{pr}",
                           "author": {"login": author["login"], "github_id": author["id"],
                                      "identity_status": "unresolved_deleted_account" if author["login"] == "ghost" else "known"},
                           "created_at": item["created_at"], "merged_at": when,
                           "mapping_basis": "github_merge_sha" if item.get("merge_commit_sha") else "unique_git_merge_or_squash_message_plus_github_merge_time"}
            linked.add(pr)
        if when < prior_time:
            raise ValueError("Integration times are not monotonic; cannot infer time-window snapshot")
        sha, parent = row["commit"], row["parents"][0]
        contributors = git(repo, "log", f"{parent}..{sha}", "--no-merges", "--format=%H%x09%an%x09%ae").decode().splitlines()
        events.append({"id": f"commit-{sha}", "commit": sha, "parent": parent, "integrated_at": when,
                       "timestamp_basis": "github_merged_at" if pr_metadata else "git_committer_time_proxy",
                       "subject": row["subject"], "pr": pr_metadata,
                       "commit_author": row["commit_author"],
                       "contributors": [dict(zip(("commit", "name", "email"), value.split("\t", 2))) for value in contributors],
                       "changed_paths": changed_paths(repo, parent, sha),
                       "patch_sha256": digest(patch(repo, parent, sha))})
        previous, prior_time = sha, when
    if linked != set(prs):
        raise ValueError(f"Unmapped merged PRs; do not publish partial corpus: {sorted(set(prs) - linked)}")
    corpus = {"schema_version": "1.0", "dataset_id": config["dataset_id"], "config_sha256": object_digest(config),
              "source_bundle_sha256": config["source_bundle_sha256"],
              "source_ref_sha": git(repo, "rev-parse", config["source_ref"]).decode().strip(),
              "discovery_sha256": object_digest(discovery), "discovery_count": len(prs),
              "search_omitted_prs": [p["number"] for p in discovery.get("supplemental_prs", [])],
              "baseline_commit": events[0]["parent"], "events": events}
    corpus["corpus_sha256"] = object_digest(corpus)
    return corpus


def validate_corpus(config, corpus, repo, discovery):
    # Regenerate from independent Git objects and complete discovery evidence.
    if corpus != make_corpus(config, repo, discovery):
        raise ValueError("Corpus differs from its frozen Git/GitHub evidence")
    return summary(config, corpus)


def window_input(config, corpus, window_id):
    window = next((w for w in config["windows"] if w["id"] == window_id), None)
    if window is None:
        raise ValueError(f"Unknown window: {window_id}")
    selected = [e for e in corpus["events"] if window["start"] <= e["integrated_at"] < window["end"]]
    prior = [e for e in corpus["events"] if e["integrated_at"] < window["start"]]
    baseline = prior[-1]["commit"] if prior else corpus["baseline_commit"]
    return {"dataset_id": config["dataset_id"], "corpus_sha256": corpus["corpus_sha256"],
            "repository": config["repository"], "branch": config["branch"], "window": window,
            "task": TASK, "baseline_commit": baseline,
            "cutoff_commit": selected[-1]["commit"] if selected else baseline, "events": selected}


def summary(config, corpus):
    windows = []
    for w in config["windows"]:
        events = window_input(config, corpus, w["id"])["events"]
        windows.append({**w, "prs": sum(e["pr"] is not None for e in events),
                        "direct_commits": sum(e["pr"] is None for e in events),
                        "pr_authors": len({e["pr"]["author"]["github_id"] for e in events if e["pr"] and e["pr"]["author"]["identity_status"] == "known"}),
                        "unresolved_author_prs": sum(e["pr"] is not None and e["pr"]["author"]["identity_status"] != "known" for e in events),
                        "changed_paths": len({p for e in events for p in e["changed_paths"]})})
    return {"dataset_id": config["dataset_id"], "corpus_sha256": corpus["corpus_sha256"],
            "unique_collection_prs": corpus["discovery_count"], "integration_events": len(corpus["events"]),
            "search_omitted_prs": corpus.get("search_omitted_prs", []),
            "windows": windows, "annotation_status": "pending_unless_separately_validated_frozen_gold"}


def export_window(config, corpus, repo, window_id, output, allow_holdout=False):
    item = window_input(config, corpus, window_id)
    if item["window"]["split"] == "holdout" and not allow_holdout:
        raise ValueError("Holdout export requires --allow-holdout; use a separate annotation session")
    output = Path(output).resolve()
    for protected in (PROJECT / "evals", PROJECT / "reports/recovery"):
        if output.is_relative_to(protected) or protected.is_relative_to(output):
            raise ValueError("Export cannot overlap frozen inputs or recovery reports")
    output.mkdir(parents=True, exist_ok=False)
    # Export exactly this reachable past, never copy the full future-containing bundle.
    ref = "refs/heads/window-cutoff"
    git(repo, "update-ref", ref, item["cutoff_commit"])
    git(repo, "bundle", "create", str(output / "source.bundle"), ref)
    item["source_bundle_sha256"] = digest((output / "source.bundle").read_bytes())
    item["events"] = [{**e, "patch": patch(repo, e["parent"], e["commit"]).decode("utf-8")}
                      for e in item["events"]]
    item["input_sha256"] = object_digest(item)
    write_new(output / "input.json", item)
    # Give Desktop one consistent task + schema, not another per-defect environment.
    for name in ("ANNOTATE.en.md", "finding.schema.json"):
        (output / name).write_bytes((ROOT / name).read_bytes())
    return {"window": window_id, "events": len(item["events"]), "output": str(output),
            "input_sha256": item["input_sha256"], "labels_in_export": False}


def export_annotation(config, corpus, repo, split, output, allow_holdout=False, *, window_id=None):
    """One actual question per packet; later-window source must not be supplied."""
    if window_id is None:
        raise ValueError("Annotation requires --window; a split-wide packet exposes later questions")
    selected = [w for w in config["windows"] if w["split"] == split and w["id"] == window_id]
    if len(selected) != 1:
        raise ValueError("Unknown annotation window or window belongs to another split")
    if split == "holdout" and not allow_holdout:
        raise ValueError("Holdout annotation requires --allow-holdout")
    result = export_window(config, corpus, repo, window_id, output, allow_holdout)
    exported = read_json(Path(output) / "input.json")
    # Keep the reviewer input immutable; write explicit annotator-only metadata.
    write_new(Path(output) / "annotation-task.json", {
        "purpose": "reference_annotation_only_not_a_contender_input",
        "packet_contract": "single-window-source-cutoff-1",
        "dataset_id": config["dataset_id"], "corpus_sha256": corpus["corpus_sha256"],
        "split": split, "windows": selected,
        "input_sha256": exported["input_sha256"],
        "source_bundle_sha256": exported["source_bundle_sha256"],
        "cutoff_commit": exported["cutoff_commit"],
        "isolation": "Fresh session; only this packet. No sibling packets, full upstream archive, or live fetching.",
        "prompt_sha256": digest((ROOT / "ANNOTATE.en.md").read_bytes()),
        "requested_model": config["annotation"]["requested_model"],
        "output": f"golden.findings.{window_id}.draft.json",
        "publication": "One-window draft; maintainer assembles and freezes the complete split separately."})
    return {**result, "purpose": "annotation_only", "question_count": len(selected)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "windows.json")
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("collect", help="Fetch public PR inventory and bind it to the shared Git source")
    collect.add_argument("--discovery", type=Path, help="Use saved discovery instead of the network")
    commands.add_parser("check", help="Rebuild and compare corpus from Git + raw discovery")
    commands.add_parser("list", help="Show actual window sizes, not quality scores")
    export = commands.add_parser("export", help="Export one cutoff-safe annotation/reviewer input")
    export.add_argument("window")
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--allow-holdout", action="store_true")
    annotate = commands.add_parser("annotation-pack", help="Export one cutoff-isolated question for annotation, no API call")
    annotate.add_argument("split", choices=("development", "holdout"))
    annotate.add_argument("--window", required=True, help="Exactly one real question ID, e.g. dev-mar")
    annotate.add_argument("--output", type=Path, required=True)
    annotate.add_argument("--allow-holdout", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = validate_config(read_json(args.config))
        base = args.config.parent
        if args.command == "collect":
            if (base / "corpus.json").exists() or ((base / "discovery.json").exists() and not args.discovery):
                raise ValueError("Collection already exists; never overwrite a frozen source release")
            with repository(config) as repo:
                discovery = read_json(args.discovery) if args.discovery else discover(config, repo)
                if not (base / "discovery.json").exists():
                    write_new(base / "discovery.json", discovery)
                elif read_json(base / "discovery.json") != discovery:
                    raise ValueError("Saved discovery differs; do not overwrite")
                corpus = make_corpus(config, repo, discovery)
            write_new(base / "corpus.json", corpus)
            result = summary(config, corpus)
        else:
            corpus, discovery = read_json(base / "corpus.json"), read_json(base / "discovery.json")
            if args.command == "list":
                result = summary(config, corpus)
            else:
                with repository(config) as repo:
                    result = validate_corpus(config, corpus, repo, discovery)
                    if args.command == "export":
                        result = export_window(config, corpus, repo, args.window, args.output, args.allow_holdout)
                    elif args.command == "annotation-pack":
                        result = export_annotation(config, corpus, repo, args.split, args.output, args.allow_holdout,
                                                   window_id=args.window)
        print(json.dumps(result, indent=2))
        return 0
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"Window dataset refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
