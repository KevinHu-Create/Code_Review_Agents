"""Bounded thread-pool fan-out helpers with retry envelopes."""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ThreadPoolTask:
    """One tracked unit of thread-pool work."""

    task_id: str
    fn: Callable[[], Any]
    metadata: dict[str, Any] = field(default_factory=dict)


def run_thread_pool_tasks(
    *,
    tasks: list[ThreadPoolTask],
    task_group: str,
    max_workers: int,
    max_retries: int,
    max_failed_tasks: int,
    retry_base_seconds: float,
) -> dict[str, Any]:
    """Run tasks with bounded fan-out and return success/failure envelopes."""
    if not tasks:
        return _result(task_group=task_group, envelopes=[], max_failed_tasks=max_failed_tasks)

    worker_count = max(1, min(max_workers, len(tasks)))
    LOGGER.info("Starting %s fan-out: tasks=%s max_workers=%s", task_group, len(tasks), worker_count)
    envelopes: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix=task_group) as executor:
        future_to_task = {
            executor.submit(
                _run_with_retry,
                task=task,
                task_group=task_group,
                max_retries=max_retries,
                retry_base_seconds=retry_base_seconds,
            ): task
            for task in tasks
        }

        for future in as_completed(future_to_task):
            task = future_to_task[future]
            try:
                envelope = future.result()
            except Exception as exc:  # defensive: _run_with_retry should catch normal task errors.
                LOGGER.exception("Executor-level failure in %s task=%s", task_group, task.task_id)
                envelope = _failed_envelope(
                    task=task,
                    attempts=0,
                    error=_classify_error(exc, retryable=False),
                    task_group=task_group,
                )
            envelopes.append(envelope)

    envelopes.sort(key=lambda item: str(item.get("task_id") or ""))
    result = _result(task_group=task_group, envelopes=envelopes, max_failed_tasks=max_failed_tasks)
    LOGGER.info(
        "Finished %s fan-in: success=%s failed=%s threshold_exceeded=%s",
        task_group,
        result["success_count"],
        result["failed_count"],
        result["threshold_exceeded"],
    )
    return result


def _run_with_retry(
    *,
    task: ThreadPoolTask,
    task_group: str,
    max_retries: int,
    retry_base_seconds: float,
) -> dict[str, Any]:
    max_attempts = max(1, max_retries + 1)
    for attempt in range(1, max_attempts + 1):
        try:
            result = task.fn()
            LOGGER.info("%s task succeeded: %s attempt=%s", task_group, task.task_id, attempt)
            return {
                "task_group": task_group,
                "task_id": task.task_id,
                "status": "success",
                "attempts": attempt,
                "metadata": task.metadata,
                "result": result,
                "error": None,
            }
        except Exception as exc:
            error = _classify_error(exc)
            LOGGER.warning(
                "%s task failed: %s attempt=%s/%s error_type=%s retryable=%s",
                task_group,
                task.task_id,
                attempt,
                max_attempts,
                error["type"],
                error["retryable"],
            )
            if attempt >= max_attempts or not error["retryable"]:
                return _failed_envelope(task=task, attempts=attempt, error=error, task_group=task_group)
            time.sleep(_backoff_seconds(attempt, retry_base_seconds))

    return _failed_envelope(
        task=task,
        attempts=max_attempts,
        error={"type": "unknown", "message": "Retry loop exhausted", "retryable": False},
        task_group=task_group,
    )


def _result(task_group: str, envelopes: list[dict[str, Any]], max_failed_tasks: int) -> dict[str, Any]:
    successes = [item for item in envelopes if item.get("status") == "success"]
    failures = [item for item in envelopes if item.get("status") == "failed"]
    return {
        "task_group": task_group,
        "status": "partial" if failures and successes else "failed" if failures else "success",
        "success_count": len(successes),
        "failed_count": len(failures),
        "total_count": len(envelopes),
        "max_failed_tasks": max_failed_tasks,
        "threshold_exceeded": len(failures) > max_failed_tasks,
        "successes": successes,
        "failures": failures,
    }


def _failed_envelope(
    *,
    task: ThreadPoolTask,
    attempts: int,
    error: dict[str, Any],
    task_group: str,
) -> dict[str, Any]:
    return {
        "task_group": task_group,
        "task_id": task.task_id,
        "status": "failed",
        "attempts": attempts,
        "metadata": task.metadata,
        "result": None,
        "error": error,
    }


def _classify_error(exc: Exception, retryable: bool | None = None) -> dict[str, Any]:
    status_code = _status_code(exc)
    error_type = _error_type(exc, status_code)
    if retryable is None:
        retryable = _is_retryable(exc, status_code)
    return {
        "type": error_type,
        "message": _truncate(str(exc) or exc.__class__.__name__),
        "retryable": retryable,
        "status_code": status_code,
    }


def _status_code(exc: Exception) -> int | None:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


def _error_type(exc: Exception, status_code: int | None) -> str:
    if status_code == 429:
        return "rate_limit"
    if status_code in {401, 403}:
        return "auth"
    if status_code == 404:
        return "not_found"
    if status_code in {408, 500, 502, 503, 504}:
        return "transient_http"
    if isinstance(exc, (TimeoutError,)):
        return "timeout"
    if isinstance(exc, json.JSONDecodeError):
        return "schema_or_json"
    name = exc.__class__.__name__.lower()
    if "timeout" in name:
        return "timeout"
    if "ratelimit" in name or "rate_limit" in name:
        return "rate_limit"
    if "connection" in name:
        return "connection"
    return "exception"


def _is_retryable(exc: Exception, status_code: int | None) -> bool:
    if status_code in {429, 408, 500, 502, 503, 504}:
        return True
    if status_code in {400, 401, 403, 404}:
        return False
    if isinstance(exc, (TimeoutError, json.JSONDecodeError)):
        return True
    name = exc.__class__.__name__.lower()
    return any(marker in name for marker in ("timeout", "ratelimit", "rate_limit", "connection"))


def _backoff_seconds(attempt: int, retry_base_seconds: float) -> float:
    return max(0.0, retry_base_seconds) * (2 ** max(attempt - 1, 0))


def _truncate(message: str, max_chars: int = 600) -> str:
    if len(message) <= max_chars:
        return message
    return f"{message[:max_chars]}..."
