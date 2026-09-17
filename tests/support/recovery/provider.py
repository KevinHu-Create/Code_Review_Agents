"""Separate HTTP provider process. Its business ledger survives app/DB crashes."""
from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from github_ai_review.persistence import request_digest
from tests.support.recovery.protocol import append_event, post, read_events
from tests.support.recovery.workload import review_response


class Provider:
    def __init__(self, ledger: Path, mode: str, control: str):
        self.ledger, self.mode, self.control = ledger, mode, control
        self.lock = threading.Lock()
        self.records = [event for event in read_events(ledger) if event["kind"] == "execution"]

    def handle(self, method: str, request: dict):
        with self.lock:
            append_event(self.ledger, {"kind": "http", "method": method, "operation_key": request["operation_key"], "at": time.monotonic()})
            if method == "execute":
                matches = [item for item in self.records if item["idempotency_key"] == request["idempotency_key"]]
                if matches and self.mode == "idempotency":
                    record = matches[0]
                else:
                    record = {"kind": "execution", **request, "result": review_response(request["frozen_request"]),
                              "response_id": f"response-{len(self.records)+1}"}
                    append_event(self.ledger, record)  # Business commit before HTTP response.
                    self.records.append(record)
            else:
                supported = {"idempotency": {"idempotency"}, "reference": {"reference"},
                             "business": {"business"}, "status_only": {"reference"}}[self.mode]
                if method not in supported:
                    return {"status": "unsupported"}
                key = {"idempotency": "idempotency_key", "reference": "reference_key", "business": "business_fields"}[method]
                matches = [item for item in self.records if item[key] == request[key]]
                if len(matches) != 1:
                    return {"status": "not_found" if not matches else "conflict"}
                record = matches[0]
                if self.mode == "status_only":
                    return {"status": "completed", "result": None, "provider_request_id": record["response_id"]}
            if record["request_digest"] != request["request_digest"]:
                return {"status": "conflict"}
            response = {"status": "completed", "result": record["result"], "request_digest": record["request_digest"],
                        "provider_response_id": record["response_id"]}
        if method == "execute":
            post(self.control + "/event", {"point": "provider.executed", "task_id": request["task_id"],
                 "operation_key": request["operation_key"], "phase": request["phase"]})
        return response


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ledger", required=True)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--control", required=True)
    args = parser.parse_args()
    provider = Provider(Path(args.ledger), args.mode, args.control)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_POST(self):
            try:
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                response = provider.handle(self.path.strip("/"), request)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())
            except (BrokenPipeError, ConnectionResetError):
                pass  # App was intentionally killed while HTTP response was withheld.
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    print(json.dumps({"port": server.server_port}), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
