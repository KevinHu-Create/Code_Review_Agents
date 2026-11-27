#!/usr/bin/env python3
"""One entry point, four blocks. list/check never trigger model calls."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from evals.catalog import DOMAINS, check_owners


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["list", "check", "evaluate"])
    parser.add_argument("domain", choices=[*DOMAINS, "all"], nargs="?")
    args, rest = parser.parse_known_args(argv)
    if args.action == "list":
        if rest:
            parser.error("list accepts no runner flags")
        print(json.dumps(DOMAINS, indent=2))
        return 0
    if not args.domain:
        parser.error("domain required")
    if args.action == "check":
        paths = [p for p, owner in check_owners().items() if args.domain in {owner, "all"}]
        if rest:
            parser.error("check accepts no runner flags")
        return subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", *paths], cwd=PROJECT).returncode
    if args.domain == "all":
        parser.error("evaluate each domain separately; there is no combined quality score")
    if args.domain == "business" and rest[:1] == ["assess"]:
        return subprocess.run([sys.executable, "-B", "evals/business/assessment.py", *rest[1:]], cwd=PROJECT).returncode
    commands = {
        "system": ["-m", "pytest", "--isolated-postgres", "--recovery-eval", "-m", "reliability",
                   "--recovery-report", "reports/recovery/latest.json"],
        "tools": ["evals/tools/scrapy_v1/run_eval.py"],
        "trajectory": ["evals/trajectory/run.py"],
        "business": ["evals/business/end_to_end.py"],
    }
    return subprocess.run([sys.executable, "-B", *commands[args.domain], *rest], cwd=PROJECT).returncode


if __name__ == "__main__":
    raise SystemExit(main())
