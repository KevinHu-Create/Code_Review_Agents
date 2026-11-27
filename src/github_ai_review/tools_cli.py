"""Offline tool registration and JSONL dispatch, independent of LLM providers."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from github_ai_review.review_tools import ReviewToolRegistry, ToolExecutionNode
from github_ai_review.source_tools import SnapshotRepository, SourceToolError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True, type=Path, help="Local Git checkout or bare repository")
    parser.add_argument("--repo-id", required=True, help="Repository identity for provenance")
    parser.add_argument("--head-sha", required=True, help="Immutable full head commit SHA")
    parser.add_argument("--base-sha", help="Immutable full diff-base SHA")
    parser.add_argument("--max-output-chars", type=int, default=16000)
    parser.add_argument("--max-calls", type=int, default=8)
    parser.add_argument("--workers", type=int, default=1)
    sub = parser.add_subparsers(dest="command", required=True)
    schemas = sub.add_parser("schemas", help="Print registered native function schemas")
    schemas.add_argument("--format", choices=["responses", "chat"], default="responses")
    call = sub.add_parser("call", help="Run one tool, without any model request")
    call.add_argument("name", choices=["read_source", "search_repository", "query_symbol"])
    call.add_argument("--arguments", required=True, help="JSON tool arguments")
    batch = sub.add_parser("batch", help="Read JSONL calls from stdin or a file; no model requests")
    batch.add_argument("--requests", type=Path)
    args = parser.parse_args(argv)
    try:
        repository = SnapshotRepository(args.repository, repo_id=args.repo_id,
                                        head_sha=args.head_sha, base_sha=args.base_sha)
        registry = ReviewToolRegistry(repository, max_output_chars=args.max_output_chars)
        if args.command == "schemas":
            result = registry.responses_tools() if args.format == "responses" else registry.chat_completions_tools()
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "call":
            result = registry.call(args.name, args.arguments, call_id="cli-1")
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "ok" else 1
        node = ToolExecutionNode(registry, max_calls=args.max_calls, max_workers=args.workers)
        stream = args.requests.open(encoding="utf-8") if args.requests else sys.stdin
        try:
            calls = []
            for line in stream:
                if not line.strip():
                    continue
                if len(line) > 16384 or len(calls) >= 64:
                    raise ValueError("JSONL input exceeds batch limits")
                calls.append(json.loads(line))
        finally:
            if args.requests:
                stream.close()
        results = node.execute(calls)
        for result in results:
            print(json.dumps(result, ensure_ascii=False))
        return 0 if all(item["status"] == "ok" for item in results) else 1
    except (SourceToolError, ValueError, OSError) as exc:
        print(json.dumps({"status": "error", "error": type(exc).__name__, "message": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
