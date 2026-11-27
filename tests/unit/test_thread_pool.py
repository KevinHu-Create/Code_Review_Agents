import threading
import time

import pytest

from github_ai_review.thread_pool import ThreadPoolTask, run_thread_pool_tasks


def test_task_sized_nested_fanout_has_no_hidden_pr_or_chunk_cap():
    barrier = threading.Barrier(12)

    def chunk():
        barrier.wait(timeout=5)
        return "ok"

    def pr():
        return run_thread_pool_tasks(
            tasks=[ThreadPoolTask(str(n), chunk) for n in range(4)], task_group="chunks",
            max_workers=0, max_retries=0, max_failed_tasks=0, retry_base_seconds=0,
        )

    result = run_thread_pool_tasks(
        tasks=[ThreadPoolTask(str(n), pr) for n in range(3)], task_group="prs",
        max_workers=0, max_retries=0, max_failed_tasks=0, retry_base_seconds=0,
    )
    assert result["success_count"] == 3
    assert result["controller"]["max_workers"] == 3
    for envelope in result["successes"]:
        assert envelope["result"]["success_count"] == 4
        assert envelope["result"]["controller"]["max_workers"] == 4


def test_negative_worker_count_is_not_silently_clamped():
    with pytest.raises(ValueError, match="nonnegative"):
        run_thread_pool_tasks(tasks=[], task_group="invalid", max_workers=-1,
            max_retries=0, max_failed_tasks=0, retry_base_seconds=0)


def test_thread_pool_retries_and_keeps_partial_success() -> None:
    attempts = {"flaky": 0, "bad": 0}

    def ok() -> str:
        return "ok"

    def flaky() -> str:
        attempts["flaky"] += 1
        if attempts["flaky"] == 1:
            raise TimeoutError("temporary")
        return "recovered"

    def bad() -> str:
        attempts["bad"] += 1
        raise RuntimeError("permanent")

    result = run_thread_pool_tasks(
        tasks=[
            ThreadPoolTask(task_id="ok", fn=ok),
            ThreadPoolTask(task_id="flaky", fn=flaky),
            ThreadPoolTask(task_id="bad", fn=bad),
        ],
        task_group="unit",
        max_workers=3,
        max_retries=1,
        max_failed_tasks=1,
        retry_base_seconds=0,
    )

    assert result["status"] == "partial"
    assert result["success_count"] == 2
    assert result["failed_count"] == 1
    assert result["threshold_exceeded"] is False
    assert result["attempt_count"] == 4
    assert result["retry_count"] == 1
    assert attempts["flaky"] == 2
    assert attempts["bad"] == 1
    assert [item["task_id"] for item in result["failures"]] == ["bad"]
    attempt_counts = {task_id: 0 for task_id in ("ok", "flaky", "bad")}
    for item in result["attempts"]:
        attempt_counts[item["task_id"]] += 1
    assert attempt_counts == {"ok": 1, "flaky": 2, "bad": 1}


def test_thread_pool_marks_threshold_exceeded() -> None:
    def fail() -> None:
        raise RuntimeError("nope")

    result = run_thread_pool_tasks(
        tasks=[ThreadPoolTask(task_id="a", fn=fail), ThreadPoolTask(task_id="b", fn=fail)],
        task_group="unit",
        max_workers=2,
        max_retries=0,
        max_failed_tasks=1,
        retry_base_seconds=0,
    )

    assert result["failed_count"] == 2
    assert result["threshold_exceeded"] is True


def test_controller_retry_does_not_hold_worker_slot() -> None:
    events: list[str] = []
    attempts = {"flaky": 0}

    def flaky() -> str:
        attempts["flaky"] += 1
        events.append(f"flaky-{attempts['flaky']}")
        if attempts["flaky"] == 1:
            raise TimeoutError("temporary")
        return "recovered"

    def ok() -> str:
        events.append("ok")
        return "ok"

    result = run_thread_pool_tasks(
        tasks=[
            ThreadPoolTask(task_id="flaky", fn=flaky),
            ThreadPoolTask(task_id="ok", fn=ok),
        ],
        task_group="unit",
        max_workers=1,
        max_retries=1,
        max_failed_tasks=1,
        retry_base_seconds=0,
    )

    assert result["success_count"] == 2
    assert result["retry_count"] == 1
    assert events == ["flaky-1", "ok", "flaky-2"]


def test_controller_early_aborts_pending_tasks_after_threshold() -> None:
    events: list[str] = []

    def fail_a() -> None:
        events.append("a")
        raise RuntimeError("permanent")

    def fail_b() -> None:
        events.append("b")
        raise RuntimeError("should not run")

    result = run_thread_pool_tasks(
        tasks=[
            ThreadPoolTask(task_id="a", fn=fail_a),
            ThreadPoolTask(task_id="b", fn=fail_b),
            ThreadPoolTask(task_id="c", fn=fail_b),
        ],
        task_group="unit",
        max_workers=1,
        max_retries=0,
        max_failed_tasks=0,
        retry_base_seconds=0,
    )

    assert events == ["a"]
    assert result["failed_count"] == 3
    assert result["aborted_count"] == 2
    assert result["threshold_exceeded"] is True
    assert result["controller"]["early_abort"] is True
    assert [item["error"]["type"] for item in result["failures"]] == ["exception", "aborted", "aborted"]


def test_controller_timeout_retries_and_accepts_first_valid_late_result() -> None:
    attempts = {"slow": 0}

    def slow() -> str:
        attempts["slow"] += 1
        if attempts["slow"] == 1:
            time.sleep(0.015)
            return "first-late-success"
        time.sleep(0.06)
        return "second-success"

    result = run_thread_pool_tasks(
        tasks=[ThreadPoolTask(task_id="slow", fn=slow)],
        task_group="unit",
        max_workers=2,
        max_retries=1,
        max_failed_tasks=1,
        retry_base_seconds=0,
        attempt_timeout_seconds=0.01,
    )

    assert result["success_count"] == 1
    assert result["successes"][0]["result"] == "first-late-success"
    assert result["successes"][0]["attempts"] == 2
    assert result["timed_out_attempt_count"] == 1
    assert result["abandoned_attempt_count"] == 1
    assert result["controller"]["detached_running_attempts"] is True


def test_controller_timeout_without_retry_budget_final_fails() -> None:
    def slow() -> str:
        time.sleep(0.05)
        return "too-late"

    result = run_thread_pool_tasks(
        tasks=[ThreadPoolTask(task_id="slow", fn=slow)],
        task_group="unit",
        max_workers=1,
        max_retries=0,
        max_failed_tasks=1,
        retry_base_seconds=0,
        attempt_timeout_seconds=0.01,
    )

    assert result["success_count"] == 0
    assert result["failed_count"] == 1
    assert result["timed_out_attempt_count"] == 1
    assert result["failures"][0]["error"]["type"] == "controller_timeout"
    assert result["controller"]["detached_running_attempts"] is True


def test_controller_threshold_abort_abandons_running_attempts() -> None:
    slow_started = threading.Event()

    def slow() -> str:
        slow_started.set()
        time.sleep(0.05)
        return "too-late"

    def fail_after_slow_starts() -> None:
        slow_started.wait(timeout=0.1)
        raise RuntimeError("permanent")

    result = run_thread_pool_tasks(
        tasks=[
            ThreadPoolTask(task_id="slow", fn=slow),
            ThreadPoolTask(task_id="fail", fn=fail_after_slow_starts),
        ],
        task_group="unit",
        max_workers=2,
        max_retries=0,
        max_failed_tasks=0,
        retry_base_seconds=0,
    )

    assert result["failed_count"] == 2
    assert result["aborted_count"] == 1
    assert result["abandoned_attempt_count"] == 1
    assert result["threshold_exceeded"] is True
    assert result["controller"]["early_abort"] is True
    assert result["controller"]["detached_running_attempts"] is True


def test_controller_restores_success_and_only_runs_missing_tasks() -> None:
    executed: list[str] = []
    persisted: list[str] = []

    result = run_thread_pool_tasks(
        tasks=[
            ThreadPoolTask(task_id="done", fn=lambda: executed.append("done"), metadata={"input_digest": "a"}),
            ThreadPoolTask(task_id="missing", fn=lambda: executed.append("missing") or "new", metadata={"input_digest": "b"}),
        ],
        task_group="unit",
        max_workers=1,
        max_retries=0,
        max_failed_tasks=1,
        retry_base_seconds=0,
        recovered_envelopes={
            "done": {
                "task_group": "unit",
                "task_id": "done",
                "status": "success",
                "attempts": 1,
                "metadata": {"input_digest": "a"},
                "result": "old",
                "error": None,
            }
        },
        envelope_sink=lambda envelope: persisted.append(envelope["task_id"]),
    )

    assert executed == ["missing"]
    assert persisted == ["missing"]
    assert result["success_count"] == 2
    assert result["controller"]["recovered_successes"] == 1
    assert {item["task_id"]: item["result"] for item in result["successes"]} == {
        "done": "old",
        "missing": "new",
    }
