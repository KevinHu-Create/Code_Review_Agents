"""Deterministic scope and execution coverage, independent of finding judgments."""


def fraction(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "value": numerator / denominator if denominator else None}


def measure_scope(input_data, event_artifacts, chunks_by_event):
    """Denominators come from frozen inputs/plan, never from successful outputs.

    File identity is (integration, path), not bare path. A file is covered only
    when all planned chunks succeeded and it was not truncated/non-text. PR
    coverage additionally requires its aggregate report. Presence is separate.
    """
    expected = {e["id"]: e for e in input_data["events"]}
    if len(expected) != len(input_data["events"]):
        raise ValueError("Duplicate frozen integration identity")
    actual = {a["event"]["id"]: a for a in event_artifacts}
    if len(actual) != len(event_artifacts) or not actual.keys() <= expected.keys():
        raise ValueError("Duplicate or unknown event artifact")
    if set(chunks_by_event) != set(expected):
        raise ValueError("Chunk plan must cover all frozen integrations")
    pr_total = pr_complete = pr_present = file_total = file_complete = 0
    generated = successful = 0
    missed_prs, missed_files, failed, omitted, unfinished = [], [], [], [], []
    truncated_paths, nontext_paths = [], []
    for eid, event in expected.items():
        artifact = actual.get(eid, {})
        coverage = artifact.get("coverage", {})
        chunks = chunks_by_event[eid]
        ids = {c["chunk_id"] for c in chunks}
        if len(ids) != len(chunks):
            raise ValueError("Duplicate planned chunk ID")
        paths = set(event["changed_paths"])
        if len(paths) != len(event["changed_paths"]):
            raise ValueError("Duplicate frozen file identity")
        if any(c["file"] not in paths for c in chunks):
            raise ValueError("Chunk path outside frozen integration")
        calls = [c for c in artifact.get("calls", []) if c["request"]["name"] == "chunk_review"]
        if any(c["status"] == "success" and c["response"]["chunk_id"] !=
               c["request"]["payload"]["chunk"]["chunk_id"] for c in calls):
            raise ValueError("Successful response refers to a different requested chunk")
        attempted = {c["request"]["payload"]["chunk"]["chunk_id"] for c in calls}
        done = {c["response"]["chunk_id"] for c in calls if c["status"] == "success"}
        if not (attempted | done) <= ids:
            raise ValueError("Executed chunk outside frozen plan")
        active = {c["request"]["payload"]["chunk"]["chunk_id"] for c in calls if c["status"] == "running"} - done
        # A terminal artifact supersedes historical running snapshots.
        terminal = artifact.get("status") in {"complete", "partial", "failed"}
        failed_ids = attempted - done - (set() if terminal else active)
        row = lambda cid: {"event_id": eid, "chunk_id": cid}
        failed.extend(row(cid) for cid in sorted(failed_ids))
        omitted.extend(row(cid) for cid in sorted(ids - attempted))
        unfinished.extend(row(cid) for cid in sorted(active) if not terminal)
        generated += len(ids)
        successful += len(done)
        complete_paths = set()
        for path in sorted(paths):
            planned = {c["chunk_id"] for c in chunks if c["file"] == path}
            truncated = path in coverage.get("truncated_paths", [])
            nontext = path in coverage.get("files_without_text_review", [])
            item = {"event_id": eid, "pr_number": (event.get("pr") or {}).get("number"), "path": path}
            if truncated:
                truncated_paths.append(item)
            if nontext:
                nontext_paths.append(item)
            if planned and planned <= done and not truncated and not nontext:
                complete_paths.add(path)
            else:
                missed_files.append({**item, "successful_chunks": len(planned & done),
                    "planned_chunks": len(planned), "truncated": truncated,
                    "no_text_review": nontext or not planned})
        file_total += len(paths)
        file_complete += len(complete_paths)
        if event.get("pr"):
            pr_total += 1
            has_report = (artifact.get("result") or {}).get("pr_report") is not None
            pr_present += int(has_report)
            complete = bool(has_report and complete_paths == paths)
            pr_complete += int(complete)
            if not complete:
                missed_prs.append({"event_id": eid, "pr_number": event["pr"]["number"],
                                   "report_present": has_report})
    return {"scope_coverage": {
        "pr_coverage": fraction(pr_complete, pr_total),
        "pr_report_presence": fraction(pr_present, pr_total),
        "file_coverage": fraction(file_complete, file_total),
        "file_identity": "integration_id + path; all planned chunks, no truncation",
        "missed_prs": missed_prs, "missed_files": missed_files,
        "direct_integration_count": sum(not e.get("pr") for e in expected.values())},
        "execution_coverage": {"chunk_completion": fraction(successful, generated),
            "failed_chunk_count": len(failed), "omitted_chunk_count": len(omitted),
            "unfinished_chunk_count": len(unfinished), "failed_chunks": failed,
            "omitted_chunks": omitted, "unfinished_chunks": unfinished,
            "truncated_files": truncated_paths, "files_without_text_review": nontext_paths,
            "omission_definition": "planned generated chunks never attempted; pre-generation truncation reported separately"}}
