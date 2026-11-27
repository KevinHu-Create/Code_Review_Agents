"""Read-only loopback observer for an existing business evaluation run.

No evaluator imports, database connections, provider requests, or run-file writes.
Only allowlisted summary fields leave this process; raw prompts/headers do not.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit

ASSETS = Path(__file__).parent / "dist"


def read_json(path):
    return json.loads(path.read_text())


def safe_id(value):
    return isinstance(value, str) and value and all(c.isalnum() or c in "-_" for c in value)


def summarize_window(directory, window_id):
    result = {"id": window_id, "state": "not_started", "chunks_planned": None,
              "chunks_returned": 0, "chunks_saved": 0, "integrations_planned": None,
              "integrations_saved": 0, "files_planned": None, "window_report": False,
              "input_tokens": 0, "output_tokens": 0, "http_calls": 0,
              "http_errors": 0, "rate_limits": 0, "model_errors": 0,
              "tool_calls": 0, "tool_errors": 0, "budget_stops": 0,
              "last_event": None, "recent": [], "rounds": [], "error_types": {}}
    if not directory.exists():
        return result
    result["state"] = "preparing"
    input_path = directory / "input.json"
    if input_path.exists():
        inputs = read_json(input_path)
        result["integrations_planned"] = len(inputs["events"])
        result["files_planned"] = len({p for e in inputs["events"] for p in e["changed_paths"]})
    planned, saved = set(), set()
    artifact_count = 0
    for path in sorted(directory.glob("event-*.json")):
        artifact = read_json(path)
        artifact_count += 1
        planned.update(c["chunk_id"] for c in artifact.get("coverage", {}).get("chunk_plan", []))
        for call in artifact.get("calls", []):
            response = call.get("response")
            if call.get("status") == "success" and isinstance(response, dict) and response.get("chunk_id"):
                saved.add(response["chunk_id"])
        if artifact.get("execution_completed") and artifact.get("status") in {"complete", "success", "completed"}:
            result["integrations_saved"] += 1
    if artifact_count and artifact_count == result["integrations_planned"]:
        result["chunks_planned"] = len(planned)
    result["chunks_saved"] = len(saved)
    trace_path = directory / "model-trace.json"
    if trace_path.exists():
        trace = read_json(trace_path)
        result["state"] = "running"
        aggregate = trace.get("aggregate", {})
        for target, source in {"input_tokens": "input_tokens", "output_tokens": "output_tokens",
                               "http_calls": "provider_http_call_count", "http_errors": "provider_http_error_count",
                               "rate_limits": "provider_http_429_count", "model_errors": "llm_error_count"}.items():
            result[target] = aggregate.get(source, 0)
        complete, tools, stops, rounds = set(), {}, set(), {}
        error_types = Counter()
        for event in trace.get("events", []):
            meta = event.get("metadata", {})
            category = event.get("category")
            task = meta.get("task_id") or meta.get("provider_http", {}).get("task_id") or ""
            result["last_event"] = event.get("timestamp", result["last_event"])
            if category == "llm":
                if event.get("status") == "success" and meta.get("review_complete") and event.get("name") == "chunk_review":
                    complete.add(task)
                if not meta.get("replayed"):
                    rounds[task] = rounds.get(task, 0) + 1
                if event.get("status") == "error":
                    error_types["model:" + str((event.get("error") or {}).get("type", "unknown"))] += 1
            elif category == "tool":
                key = (meta.get("session"), meta.get("round"), meta.get("request", {}).get("call_id"))
                tools[key] = meta.get("response", {})
            elif category == "retrieval_control" and meta.get("stop_reason") == "retrieval_round_budget":
                stops.add(task)
            if category in {"llm", "tool", "provider_http", "retrieval_control"}:
                label = "final submitted" if meta.get("review_complete") else str(event.get("name", category))
                result["recent"].append({"at": event.get("timestamp"), "category": category,
                                         "name": label[:100], "task": str(task)[:220],
                                         "status": str(event.get("status", ""))[:30]})
        result["recent"] = result["recent"][-25:][::-1]
        result["chunks_returned"] = len(complete)
        result["tool_calls"] = len(tools)
        for response in tools.values():
            if response.get("status") == "error":
                result["tool_errors"] += 1
                error_types["tool:" + str((response.get("error") or {}).get("code", "unknown"))] += 1
        result["budget_stops"] = len(stops)
        result["error_types"] = dict(error_types)
        result["rounds"] = [{"task": k, "calls": v, "submitted": k in complete}
                            for k, v in sorted(rounds.items(), key=lambda kv: kv[1], reverse=True)[:10]]
    final_path = directory / "result.json"
    if final_path.exists():
        final = read_json(final_path)
        result["state"] = final.get("status", "unknown")
        result["window_report"] = final.get("report") is not None
    return result


class Observer:
    def __init__(self, run):
        self.run = run.resolve()
        self.lock = threading.Lock()
        self.last_refresh = 0.0
        self.cached = None
        self.window_cache = {}

    def snapshot(self):
        with self.lock:
            if self.cached and time.monotonic() - self.last_refresh < 5:
                return self.cached
            try:
                progress = read_json(self.run / "progress.json")
                manifest = read_json(self.run / "run.json")
                config = manifest["configuration"]
                windows, warnings = [], []
                for name in progress["selected_windows"]:
                    if not safe_id(name):
                        raise ValueError("Invalid window identifier")
                    directory = self.run / name
                    if directory.resolve().parent != self.run:
                        raise ValueError("Window outside run directory")
                    paths = [directory / n for n in ("input.json", "model-trace.json", "result.json")]
                    paths.extend(sorted(directory.glob("event-*.json")))
                    signature = tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in paths if p.exists())
                    previous = self.window_cache.get(name)
                    try:
                        if previous and previous[0] == signature:
                            summary = previous[1]
                        else:
                            summary = summarize_window(directory, name)
                            self.window_cache[name] = (signature, summary)
                    except (OSError, ValueError, KeyError, TypeError):
                        if not previous:
                            raise
                        summary = previous[1]
                        warnings.append(name + ": last good snapshot retained; read will retry")
                    windows.append(summary)
                self.cached = {"run": self.run.name, "status": progress["status"],
                               "updated_at": datetime.now(timezone.utc).isoformat(),
                               "model": config["model"]["model"],
                               "reasoning": config["model"].get("reasoning_effort"),
                               "concurrency": config.get("max_llm_concurrency"),
                               "windows": windows, "warnings": warnings, "stale": bool(warnings)}
            except (OSError, ValueError, KeyError, TypeError):
                if self.cached is None:
                    raise
                self.cached = {**self.cached, "stale": True, "warnings": ["Read unavailable; displaying last good snapshot"]}
            self.last_refresh = time.monotonic()
            return self.cached


def make_handler(observer):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            port = self.server.server_port
            path = urlsplit(self.path).path
            if self.headers.get("Host") not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
                self.send_error(403)
                return
            origin = self.headers.get("Origin")
            if path == "/api/status" and origin and origin not in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}:
                self.send_error(403)
                return
            if path == "/api/status" and self.headers.get("Sec-Fetch-Site") == "cross-site":
                self.send_error(403)
                return
            if path == "/api/status":
                try:
                    body = json.dumps(observer.snapshot(), ensure_ascii=False).encode()
                except (OSError, ValueError, KeyError, TypeError):
                    self.send_error(503, "Snapshot not yet available")
                    return
                mime = "application/json; charset=utf-8"
            elif path in {"/", "/app.js", "/style.css"}:
                name, mime = {"/": ("index.html", "text/html; charset=utf-8"),
                              "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                              "/style.css": ("style.css", "text/css; charset=utf-8")}[path]
                body = (ASSETS / name).read_bytes()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    observer = Observer(args.run_dir)
    observer.snapshot()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(observer))
    print(f"Read-only evaluation dashboard: http://127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
