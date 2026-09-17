"""Local-only JSON protocol and fsync'd evidence log."""
from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.request import Request, urlopen


def post(url: str, body: dict, timeout: float = 45) -> dict:
    request = Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def append_event(path: Path, event: dict):
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_events(path: Path):
    if not path.exists():
        return []
    # A concurrent append may end mid-line; only completed records are evidence.
    return [json.loads(line) for line in path.read_text().splitlines(keepends=True) if line.endswith("\n")]
