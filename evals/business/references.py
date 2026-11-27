"""Versioned finding reference contract; confidence never controls eligibility."""
from datetime import datetime
from jsonschema import Draft202012Validator


def _object(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


_TEXT = {"type": "string", "minLength": 1}
_STRINGS = {"type": "array", "items": _TEXT, "uniqueItems": True}
FINDING_SCHEMA = _object({
    "finding_id": _TEXT, "title": _TEXT, "concern": _TEXT,
    "notes": {"type": "array", "items": _TEXT},
    "event_ids": _STRINGS, "paths": _STRINGS,
    "observations": {"type": "array", "minItems": 1, "items": _object({
        "at": _TEXT, "commit": _TEXT,
        "note": _TEXT})},
    "annotation_source": _TEXT,
})
REFERENCE_SCHEMA = _object({
    "schema_version": {"const": "finding-reference-1"}, "dataset_id": _TEXT,
    "split": {"enum": ["development", "holdout"]}, "status": {"const": "frozen"},
    "release_version": _TEXT, "release_sha256": _TEXT, "corpus_sha256": _TEXT,
    "provenance": {"type": "object"},
    "windows": {"type": "array", "minItems": 1, "items": _object({
        "window_id": _TEXT, "start": _TEXT, "end": _TEXT,
        "findings": {"type": "array", "items": FINDING_SCHEMA}})},
})


def validate_reference(gold):
    from evals.business.scoring import canonical_sha256
    Draft202012Validator(REFERENCE_SCHEMA).validate(gold)
    if gold["release_sha256"] != canonical_sha256({k: v for k, v in gold.items() if k != "release_sha256"}):
        raise ValueError("Reference release digest mismatch")
    windows = set()
    for window in gold["windows"]:
        if window["window_id"] in windows:
            raise ValueError("Duplicate reference window")
        windows.add(window["window_id"])
        start, end = (datetime.fromisoformat(window[k].replace("Z", "+00:00")) for k in ("start", "end"))
        if start.tzinfo is None or end.tzinfo is None or start >= end:
            raise ValueError("Invalid reference UTC window")
        ids = set()
        for finding in window["findings"]:
            if finding["finding_id"] in ids:
                raise ValueError("Duplicate reference finding")
            ids.add(finding["finding_id"])
            for observation in finding["observations"]:
                at = datetime.fromisoformat(observation["at"].replace("Z", "+00:00"))
                if at.tzinfo is None or at >= end:
                    raise ValueError("Reference contains evidence beyond window cutoff")
    return gold


def main(argv=None):
    import argparse
    import json
    from pathlib import Path
    from evals.business.scoring import canonical_sha256
    parser = argparse.ArgumentParser(description="Check or freeze a finding reference; no model calls")
    parser.add_argument("action", choices=["check", "freeze"])
    parser.add_argument("reference", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    value = json.loads(args.reference.read_text())
    if args.action == "freeze":
        if args.output is None or args.output.exists():
            parser.error("freeze requires a new --output path; never overwrite a reference")
        value["status"] = "frozen"
        value["release_sha256"] = canonical_sha256({k: v for k, v in value.items() if k != "release_sha256"})
    validate_reference(value)
    if args.action == "freeze":
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
    print(json.dumps({"release": value["release_version"], "status": "structurally_valid",
        "windows": {w["window_id"]: len(w["findings"]) for w in value["windows"]},
        "semantic_truth_certified": False}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
