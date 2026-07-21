from github_ai_review.thread_pool import ThreadPoolTask, run_thread_pool_tasks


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
    assert attempts["flaky"] == 2
    assert attempts["bad"] == 1
    assert [item["task_id"] for item in result["failures"]] == ["bad"]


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
