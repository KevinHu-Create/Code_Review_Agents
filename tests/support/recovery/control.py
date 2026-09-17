"""Synchronous barriers. A fault is triggered by an observed event, not sleep."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tests.support.recovery.protocol import append_event


class Control:
    def __init__(self, path: Path):
        self.path = path
        self.condition = threading.Condition()
        self.events = []
        self.block = lambda event: False
        self.released = False
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with owner.condition:
                    data.update(observed_at=time.monotonic(), sequence=len(owner.events))
                    append_event(owner.path, data)
                    owner.events.append(data)
                    owner.condition.notify_all()
                    while not owner.released and owner.block(data):
                        owner.condition.wait(timeout=1)
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{}')
                except (BrokenPipeError, ConnectionResetError):
                    pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def gate(self, predicate):
        with self.condition:
            self.block = predicate
            self.condition.notify_all()

    def wait(self, predicate, process=None, timeout=25):
        deadline = time.monotonic() + timeout
        with self.condition:
            while time.monotonic() < deadline:
                match = predicate(list(self.events))
                if match:
                    return match
                if process and process.poll() is not None:
                    raise AssertionError(f"Application exited ({process.returncode}) before the requested barrier")
                self.condition.wait(timeout=min(0.1, deadline-time.monotonic()))
        raise TimeoutError("Fault barrier deadline exceeded (trial failure, not a skipped sample)")

    def close(self):
        with self.condition:
            self.released = True
            self.condition.notify_all()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
