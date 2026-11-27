"""Observe an explicitly armed legacy-run boundary fence; never kill a worker.

The fence itself guarantees no next-window inputs can be prepared. This process
only records the user-stop classification once the runner has safely exited.
No model calls, database access, evaluator imports, or frozen-result edits.
"""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import tempfile
import time


def read(path):
    return json.loads(path.read_text())


def atomic(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".stop-", delete=False) as f:
        json.dump(value, f, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
        temporary = f.name
    os.replace(temporary, path)


def classify(run):
    policy_path = run / "stop-after.json"
    policy = read(policy_path)
    if policy["state"] == "completed":
        return "completed"
    if policy["run_id"] != run.name:
        raise ValueError("Stop policy is bound to another run")
    fence = run / policy["fence_path"]
    if fence.parent != run or not fence.is_file() or fence.is_symlink():
        raise ValueError("Expected exact regular-file boundary fence")
    marker = read(fence)
    if marker.get("kind") != "user_requested_window_boundary_fence" or marker.get("run_id") != run.name:
        raise ValueError("Unexpected boundary fence")
    progress_path = run / "progress.json"
    progress = read(progress_path)
    if progress["status"] == "running":
        return "waiting"
    if progress["status"] != "stopped_on_error" or progress.get("error_type") != "NotADirectoryError":
        return "stopped_before_expected_boundary"
    complete = {w["window_id"] for w in progress["windows"] if w["status"] == "complete"}
    if complete != set(policy["required_completed_windows"]):
        return "stopped_before_expected_boundary"
    final = read(run / policy["stop_after"] / "result.json")
    if final.get("status") != "complete" or not final.get("execution_completed"):
        raise ValueError("Final monthly result is incomplete")
    if final != read(run / policy["stop_after"] / "execution.json"):
        raise ValueError("Final monthly result differs from execution artifact")
    with (run / ".run.lock").open("r") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "waiting_for_runner_exit"
        if read(progress_path) != progress:
            return "waiting"
        stopped_at = datetime.now(timezone.utc).isoformat()
        original = {"status": progress["status"], "error_type": progress.get("error_type")}
        progress.update(status="stopped_by_user", stopped_after_window=policy["stop_after"],
                        skipped_windows=policy["skipped_windows"], stopped_at=stopped_at,
                        stop_reason=policy["reason"], boundary_exit=original)
        progress.pop("error_type", None)
        atomic(progress_path, progress)
        policy.update(state="completed", stopped_at=stopped_at, boundary_exit=original,
                      frozen_monthly_results_preserved=True)
        atomic(policy_path, policy)
    return "completed"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    args = parser.parse_args()
    run = args.run_dir.resolve()
    print("Boundary stop observer active; current workers are untouched.", flush=True)
    while True:
        state = classify(run)
        if state not in {"waiting", "waiting_for_runner_exit"}:
            print(json.dumps({"state": state, "run_id": run.name}), flush=True)
            return 0 if state == "completed" else 1
        time.sleep(2)


if __name__ == "__main__":
    raise SystemExit(main())
