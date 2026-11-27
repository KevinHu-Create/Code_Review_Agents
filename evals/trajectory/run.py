#!/usr/bin/env python3
"""Summarize an existing model-trace.json. No provider or database access."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from evals.trajectory.report import summarize


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", required=True, type=Path)
    args = parser.parse_args(argv)
    print(json.dumps(summarize(json.loads(args.trace.read_text())), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
