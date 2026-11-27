"""Task-sized or explicitly capped fan-out with controller-owned retry envelopes."""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from contextvars import copy_context
from heapq import heappop, heappush
from typing import Any, Callable, Mapping

from github_ai_review.side_effects import RetryableSideEffectError
from github_ai_review.admission import ATTEMPT_CLOCKS, AttemptClock
from github_ai_review.provider_transport import safe_provider_error

LOGGER = logging.getLogger(__name__)


class TaskFailedError(RuntimeError):
    """A controller exhausted this task's budget; preserve its retryability."""

    def __init__(self, error: dict[str, Any]) -> None:
        super().__init__(str(error.get("message") or error.get("type") or "Task failed"))
        self.error = dict(error)


@dataclass(frozen=True)
class ThreadPoolTask:
    """One tracked unit of thread-pool work."""

    task_id: str
    fn: Callable[[], Any]
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunningAttempt:
    """Controller-owned identity for one submitted attempt."""

    task_index: int
    attempt: int
    submitted_at: float
    deadline_at: float | None
    timed_out: bool = False
    clock: AttemptClock = field(default_factory=AttemptClock)

    def effective_deadline(self):
        return self.clock.deadline(self.deadline_at)


def run_thread_pool_tasks(
    *,
    tasks: list[ThreadPoolTask],
    task_group: str,
    max_workers: int,
    max_retries: int,
    max_failed_tasks: int,
    retry_base_seconds: float,
    attempt_timeout_seconds: float | None = None,
    recovered_envelopes: Mapping[str, Mapping[str, Any]] | None = None,
    envelope_sink: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run tasks with controller-level retry scheduling.

    ``max_workers=0`` admits the finite ready task set without an extra pool cap.
    Previously checkpointed success envelopes are accepted before submission.
    Newly finalized envelopes are sent to ``envelope_sink`` synchronously by
    this controller thread; worker threads never write orchestration state.
    """
    if type(max_workers) is not int or max_workers < 0:
        raise ValueError("max_workers must be nonnegative (0 = task-sized fan-out)")
    if not tasks:
        return _result(task_group=task_group, envelopes=[], max_failed_tasks=max_failed_tasks, attempts=[], controller={})

    worker_count = max_workers or len(tasks)
    timeout_seconds = _attempt_timeout_seconds(attempt_timeout_seconds)
    LOGGER.info("Starting %s fan-out: tasks=%s max_workers=%s", task_group, len(tasks), worker_count)
    envelopes: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    states: dict[int, dict[str, Any]] = {
        index: {
            "task": task,
            "attempts": 0,
            "status": "pending",
            "next_retry_at": None,
            "finalized": False,
            "accepted_attempt": None,
        }
        for index, task in enumerate(tasks)
    }
    recovered_by_id = dict(recovered_envelopes or {})
    for index, task in enumerate(tasks):
        recovered = recovered_by_id.get(task.task_id)
        if not recovered or recovered.get("status") != "success":
            continue
        envelope = dict(recovered)
        envelope.update(
            {
                "task_group": task_group,
                "task_id": task.task_id,
                "status": "success",
                "metadata": dict(task.metadata),
                "error": None,
                "recovered": True,
            }
        )
        envelope.setdefault("attempts", 0)
        envelopes.append(envelope)
        states[index].update(
            {
                "status": "success",
                "finalized": True,
                "accepted_attempt": "checkpoint",
            }
        )

    pending = deque(index for index, state in states.items() if not state["finalized"])
    retry_queue: list[tuple[float, int, int]] = []
    running: dict[Future[dict[str, Any]], RunningAttempt] = {}
    retry_sequence = 0
    aborted = False
    abort_reason: str | None = None
    detached_running = False
    emitted_envelope_count = len(envelopes)

    def flush_envelopes() -> None:
        nonlocal emitted_envelope_count
        if envelope_sink is not None:
            for envelope in envelopes[emitted_envelope_count:]:
                envelope_sink(envelope)
        emitted_envelope_count = len(envelopes)

    executor = ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix=task_group)
    try:
        while pending or retry_queue or running:
            now = time.monotonic()
            retry_sequence, detached = _mark_controller_timeouts(
                now=now,
                states=states,
                running=running,
                retry_queue=retry_queue,
                retry_sequence=retry_sequence,
                envelopes=envelopes,
                attempts=attempts,
                task_group=task_group,
                max_retries=max_retries,
                max_failed_tasks=max_failed_tasks,
                retry_base_seconds=retry_base_seconds,
            )
            flush_envelopes()
            detached_running = detached_running or detached
            if _failure_count(envelopes) > max_failed_tasks and not aborted:
                aborted = True
                abort_reason = "failure_threshold_exceeded"
                detached_running = (
                    _abort_unfinalized_tasks(
                        states=states,
                        pending=pending,
                        retry_queue=retry_queue,
                        running=running,
                        envelopes=envelopes,
                        attempts=attempts,
                        task_group=task_group,
                        reason=abort_reason,
                    )
                    or detached_running
                )
                flush_envelopes()
                break

            while retry_queue and retry_queue[0][0] <= now and not aborted:
                _, _, task_index = heappop(retry_queue)
                if not states[task_index]["finalized"] and states[task_index]["status"] == "retry_wait":
                    states[task_index]["status"] = "pending"
                    pending.append(task_index)

            while pending and _active_attempt_count(running) < worker_count and not aborted:
                task_index = pending.popleft()
                state = states[task_index]
                if state["finalized"]:
                    continue
                task = state["task"]
                state["attempts"] += 1
                attempt_number = int(state["attempts"])
                state["status"] = "running"
                submitted_at = time.monotonic()
                clock = AttemptClock()
                future = executor.submit(
                    copy_context().run,
                    _run_one_attempt,
                    task=task,
                    task_group=task_group,
                    attempt=attempt_number,
                    clock=clock,
                )
                running[future] = RunningAttempt(
                    task_index=task_index,
                    attempt=attempt_number,
                    submitted_at=submitted_at,
                    deadline_at=_deadline_at(submitted_at, timeout_seconds),
                    clock=clock,
                )
                LOGGER.info("%s task attempt submitted: %s attempt=%s", task_group, task.task_id, attempt_number)

            if not running:
                if aborted:
                    break
                if retry_queue:
                    delay = max(0.0, retry_queue[0][0] - time.monotonic())
                    time.sleep(delay)
                    continue
                break

            timeout = _next_wait_timeout(retry_queue=retry_queue, running=running, aborted=aborted)
            done, _ = wait(running.keys(), timeout=timeout, return_when=FIRST_COMPLETED)
            if not done:
                continue

            for future in done:
                attempt_ref = running.pop(future)
                task_index = attempt_ref.task_index
                attempt_number = attempt_ref.attempt
                state = states[task_index]
                task = states[task_index]["task"]
                try:
                    attempt_envelope = future.result()
                except Exception as exc:  # defensive: _run_one_attempt should catch normal task errors.
                    LOGGER.exception("Executor-level failure in %s task=%s", task_group, task.task_id)
                    attempt_envelope = _failed_attempt_envelope(
                        task=task,
                        task_group=task_group,
                        attempt=attempt_number,
                        error=_classify_error(exc, retryable=False),
                    )

                if state["finalized"] or aborted:
                    attempts.append(_discarded_attempt_envelope(task=task, task_group=task_group, attempt=attempt_number, reason="task_finalized_or_aborted"))
                    continue

                if attempt_ref.timed_out and attempt_envelope["status"] != "success":
                    attempts.append(_discarded_attempt_envelope(task=task, task_group=task_group, attempt=attempt_number, reason="timed_out_attempt_returned_without_success"))
                    continue

                attempts.append(attempt_envelope)

                if attempt_envelope["status"] == "success":
                    _finalize_success(
                        state=state,
                        envelope=attempt_envelope,
                        attempts_started=int(state["attempts"]),
                        envelopes=envelopes,
                    )
                    flush_envelopes()
                    detached_running = (
                        _abandon_task_attempts(
                            states=states,
                            running=running,
                            attempts=attempts,
                            task_index=task_index,
                            task_group=task_group,
                            reason="task_finalized",
                        )
                        or detached_running
                    )
                    LOGGER.info("%s task succeeded: %s attempt=%s", task_group, task.task_id, attempt_envelope["attempt"])
                    continue

                error = attempt_envelope.get("error") or {}
                can_retry = bool(error.get("retryable")) and _has_retry_budget(state, max_retries) and not aborted
                if can_retry:
                    state["status"] = "retry_wait"
                    retry_sequence += 1
                    ready_at = time.monotonic() + _backoff_seconds(int(state["attempts"]), retry_base_seconds)
                    state["next_retry_at"] = ready_at
                    heappush(retry_queue, (ready_at, retry_sequence, task_index))
                    LOGGER.warning(
                        "%s task attempt failed; scheduled retry: %s attempt=%s/%s error_type=%s",
                        task_group,
                        task.task_id,
                        attempt_envelope["attempt"],
                        max_retries + 1,
                        error.get("type"),
                    )
                    continue

                _finalize_failure(
                    state=state,
                    task_group=task_group,
                    attempts_started=int(state["attempts"]),
                    error=error,
                    envelopes=envelopes,
                )
                flush_envelopes()
                detached_running = (
                    _abandon_task_attempts(
                        states=states,
                        running=running,
                        attempts=attempts,
                        task_index=task_index,
                        task_group=task_group,
                        reason="task_final_failed",
                    )
                    or detached_running
                )
                LOGGER.warning(
                    "%s task stopped after retry budget or non-retryable error: %s attempts=%s error_type=%s retryable=%s",
                    task_group,
                    task.task_id,
                    state["attempts"],
                    error.get("type"),
                    error.get("retryable"),
                )

                if _failure_count(envelopes) > max_failed_tasks and not aborted:
                    aborted = True
                    abort_reason = "failure_threshold_exceeded"
                    LOGGER.warning(
                        "%s fan-out early abort: failed=%s max_failed_tasks=%s",
                        task_group,
                        _failure_count(envelopes),
                        max_failed_tasks,
                    )
                    detached_running = (
                        _abort_unfinalized_tasks(
                            states=states,
                            pending=pending,
                            retry_queue=retry_queue,
                            running=running,
                            envelopes=envelopes,
                            attempts=attempts,
                            task_group=task_group,
                            reason=abort_reason,
                        )
                        or detached_running
                    )
                    flush_envelopes()
                    break
    finally:
        executor.shutdown(wait=not detached_running, cancel_futures=True)

    envelopes.sort(key=lambda item: str(item.get("task_id") or ""))
    result = _result(
        task_group=task_group,
        envelopes=envelopes,
        max_failed_tasks=max_failed_tasks,
        attempts=attempts,
        controller={
            "max_workers": worker_count,
            "max_retries": max_retries,
            "retry_base_seconds": retry_base_seconds,
            "attempt_timeout_seconds": timeout_seconds,
            "early_abort": aborted,
            "abort_reason": abort_reason,
            "detached_running_attempts": detached_running,
            "recovered_successes": sum(1 for item in envelopes if item.get("recovered")),
        },
    )
    LOGGER.info(
        "Finished %s fan-in: success=%s failed=%s threshold_exceeded=%s",
        task_group,
        result["success_count"],
        result["failed_count"],
        result["threshold_exceeded"],
    )
    return result


def _run_one_attempt(
    *,
    task: ThreadPoolTask,
    task_group: str,
    attempt: int,
    clock: AttemptClock | None = None,
) -> dict[str, Any]:
    token = ATTEMPT_CLOCKS.set((*ATTEMPT_CLOCKS.get(), clock or AttemptClock()))
    try:
        result = task.fn()
        return {
            "task_group": task_group,
            "task_id": task.task_id,
            "status": "success",
            "attempt": attempt,
            "metadata": task.metadata,
            "result": result,
            "error": None,
        }
    except Exception as exc:
        return _failed_attempt_envelope(
            task=task,
            task_group=task_group,
            attempt=attempt,
            error=_classify_error(exc),
        )
    finally:
        ATTEMPT_CLOCKS.reset(token)


def _result(
    *,
    task_group: str,
    envelopes: list[dict[str, Any]],
    max_failed_tasks: int,
    attempts: list[dict[str, Any]],
    controller: dict[str, Any],
) -> dict[str, Any]:
    successes = [item for item in envelopes if item.get("status") == "success"]
    failures = [item for item in envelopes if item.get("status") == "failed"]
    aborted = [item for item in failures if (item.get("error") or {}).get("type") == "aborted"]
    retry_count = sum(
        max(0, int(item.get("attempts") or 0) - 1)
        for item in envelopes
        if not item.get("recovered")
    )
    timed_out = [item for item in attempts if item.get("status") == "timed_out"]
    abandoned = [item for item in attempts if item.get("status") == "abandoned"]
    discarded = [item for item in attempts if item.get("status") == "late_discarded"]
    return {
        "task_group": task_group,
        "status": "partial" if failures and successes else "failed" if failures else "success",
        "success_count": len(successes),
        "failed_count": len(failures),
        "aborted_count": len(aborted),
        "total_count": len(envelopes),
        "attempt_count": len(attempts),
        "retry_count": retry_count,
        "timed_out_attempt_count": len(timed_out),
        "abandoned_attempt_count": len(abandoned),
        "late_discarded_attempt_count": len(discarded),
        "max_failed_tasks": max_failed_tasks,
        "threshold_exceeded": len(failures) > max_failed_tasks,
        "successes": successes,
        "failures": failures,
        "attempts": [_public_attempt(item) for item in attempts],
        "controller": controller,
    }


def _success_envelope(
    *,
    task: ThreadPoolTask,
    attempts: int,
    result: Any,
    task_group: str,
) -> dict[str, Any]:
    return {
        "task_group": task_group,
        "task_id": task.task_id,
        "status": "success",
        "attempts": attempts,
        "metadata": task.metadata,
        "result": result,
        "error": None,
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


def _failed_attempt_envelope(
    *,
    task: ThreadPoolTask,
    task_group: str,
    attempt: int,
    error: dict[str, Any],
) -> dict[str, Any]:
    return {
        "task_group": task_group,
        "task_id": task.task_id,
        "status": "failed",
        "attempt": attempt,
        "metadata": task.metadata,
        "result": None,
        "error": error,
    }


def _controller_timeout_attempt_envelope(
    *,
    task: ThreadPoolTask,
    task_group: str,
    attempt: int,
    retryable: bool,
) -> dict[str, Any]:
    return {
        "task_group": task_group,
        "task_id": task.task_id,
        "status": "timed_out",
        "attempt": attempt,
        "metadata": task.metadata,
        "result": None,
        "error": _controller_error("controller_timeout", "Attempt did not finish before controller deadline", retryable=retryable),
        "synthetic": True,
    }


def _discarded_attempt_envelope(*, task: ThreadPoolTask, task_group: str, attempt: int, reason: str) -> dict[str, Any]:
    return {
        "task_group": task_group,
        "task_id": task.task_id,
        "status": "late_discarded",
        "attempt": attempt,
        "metadata": task.metadata,
        "result": None,
        "error": _controller_error("late_discarded", reason, retryable=False),
        "synthetic": True,
        "discard_reason": reason,
    }


def _abandoned_attempt_envelope(*, task: ThreadPoolTask, task_group: str, attempt: int, reason: str) -> dict[str, Any]:
    return {
        "task_group": task_group,
        "task_id": task.task_id,
        "status": "abandoned",
        "attempt": attempt,
        "metadata": task.metadata,
        "result": None,
        "error": _controller_error("abandoned", reason, retryable=False),
        "synthetic": True,
        "discard_reason": reason,
    }


def _controller_error(error_type: str, message: str, *, retryable: bool) -> dict[str, Any]:
    return {
        "type": error_type,
        "message": message,
        "retryable": retryable,
        "status_code": None,
        "source": "controller",
    }


def _mark_controller_timeouts(
    *,
    now: float,
    states: dict[int, dict[str, Any]],
    running: dict[Future[dict[str, Any]], RunningAttempt],
    retry_queue: list[tuple[float, int, int]],
    retry_sequence: int,
    envelopes: list[dict[str, Any]],
    attempts: list[dict[str, Any]],
    task_group: str,
    max_retries: int,
    max_failed_tasks: int,
    retry_base_seconds: float,
) -> tuple[int, bool]:
    detached = False
    for future, attempt_ref in list(running.items()):
        deadline = attempt_ref.effective_deadline()
        if attempt_ref.timed_out or deadline is None or deadline > now:
            continue
        state = states[attempt_ref.task_index]
        task = state["task"]
        if state["finalized"]:
            running.pop(future)
            attempts.append(_discarded_attempt_envelope(task=task, task_group=task_group, attempt=attempt_ref.attempt, reason="task_finalized_before_timeout"))
            detached = True
            continue

        attempt_ref.timed_out = True
        attempt_ref.clock.cancelled.set()
        can_retry = _has_retry_budget(state, max_retries)
        attempts.append(_controller_timeout_attempt_envelope(task=task, task_group=task_group, attempt=attempt_ref.attempt, retryable=can_retry))
        LOGGER.warning(
            "%s task attempt controller-timeout: %s attempt=%s retryable=%s",
            task_group,
            task.task_id,
            attempt_ref.attempt,
            can_retry,
        )
        if can_retry:
            state["status"] = "retry_wait"
            retry_sequence += 1
            ready_at = time.monotonic() + _backoff_seconds(int(state["attempts"]), retry_base_seconds)
            state["next_retry_at"] = ready_at
            heappush(retry_queue, (ready_at, retry_sequence, attempt_ref.task_index))
            continue

        _finalize_failure(
            state=state,
            task_group=task_group,
            attempts_started=int(state["attempts"]),
            error=_controller_error("controller_timeout", "Retry budget exhausted after controller timeout", retryable=False),
            envelopes=envelopes,
        )
        running.pop(future)
        detached = True
        detached = _abandon_task_attempts(
            states=states,
            running=running,
            attempts=attempts,
            task_index=attempt_ref.task_index,
            task_group=task_group,
            reason="controller_timeout_final_failed",
        ) or detached
        if _failure_count(envelopes) > max_failed_tasks:
            return retry_sequence, detached
    return retry_sequence, detached


def _finalize_success(
    *,
    state: dict[str, Any],
    envelope: dict[str, Any],
    attempts_started: int,
    envelopes: list[dict[str, Any]],
) -> bool:
    if state["finalized"]:
        return False
    state["finalized"] = True
    state["status"] = "success"
    state["accepted_attempt"] = envelope.get("attempt")
    task = state["task"]
    envelopes.append(
        _success_envelope(
            task=task,
            attempts=attempts_started,
            result=envelope["result"],
            task_group=str(envelope.get("task_group") or ""),
        )
    )
    return True


def _finalize_failure(
    *,
    state: dict[str, Any],
    task_group: str,
    attempts_started: int,
    error: dict[str, Any],
    envelopes: list[dict[str, Any]],
) -> bool:
    if state["finalized"]:
        return False
    state["finalized"] = True
    state["status"] = "failed"
    task = state["task"]
    envelopes.append(_failed_envelope(task=task, attempts=attempts_started, error=error, task_group=task_group))
    return True


def _abort_unfinalized_tasks(
    *,
    states: dict[int, dict[str, Any]],
    pending: deque[int],
    retry_queue: list[tuple[float, int, int]],
    running: dict[Future[dict[str, Any]], RunningAttempt],
    envelopes: list[dict[str, Any]],
    attempts: list[dict[str, Any]],
    task_group: str,
    reason: str,
) -> bool:
    pending.clear()
    retry_queue.clear()
    detached = False
    for task_index in sorted(states):
        state = states[task_index]
        if state["finalized"]:
            continue
        task = state["task"]
        _finalize_failure(
            state=state,
            task_group=task_group,
            attempts_started=int(state["attempts"]),
            error=_controller_error("aborted", reason, retryable=False),
            envelopes=envelopes,
        )

    for future, attempt_ref in list(running.items()):
        running.pop(future)
        attempt_ref.clock.cancelled.set()
        state = states[attempt_ref.task_index]
        task = state["task"]
        attempts.append(_abandoned_attempt_envelope(task=task, task_group=task_group, attempt=attempt_ref.attempt, reason=reason))
        if not future.cancel():
            detached = True
    return detached


def _abandon_task_attempts(
    *,
    states: dict[int, dict[str, Any]],
    running: dict[Future[dict[str, Any]], RunningAttempt],
    attempts: list[dict[str, Any]],
    task_index: int,
    task_group: str,
    reason: str,
) -> bool:
    detached = False
    for future, attempt_ref in list(running.items()):
        if attempt_ref.task_index != task_index:
            continue
        running.pop(future)
        attempt_ref.clock.cancelled.set()
        task = states[attempt_ref.task_index]["task"]
        attempts.append(_abandoned_attempt_envelope(task=task, task_group=task_group, attempt=attempt_ref.attempt, reason=reason))
        if not future.cancel():
            detached = True
    return detached


def _attempt_timeout_seconds(value: float | None) -> float | None:
    if value is None:
        return None
    timeout = float(value)
    return timeout if timeout > 0 else None


def _deadline_at(submitted_at: float, timeout_seconds: float | None) -> float | None:
    if timeout_seconds is None:
        return None
    return submitted_at + timeout_seconds


def _active_attempt_count(running: dict[Future[dict[str, Any]], RunningAttempt]) -> int:
    return sum(1 for attempt in running.values() if not attempt.timed_out)


def _next_wait_timeout(
    *,
    retry_queue: list[tuple[float, int, int]],
    running: dict[Future[dict[str, Any]], RunningAttempt],
    aborted: bool,
) -> float | None:
    if aborted:
        return 0.0
    wakeups: list[float] = []
    now = time.monotonic()
    if retry_queue:
        wakeups.append(retry_queue[0][0])
    for attempt in running.values():
        if not attempt.timed_out and attempt.deadline_at is not None:
            deadline = attempt.effective_deadline()
            wakeups.append(deadline if deadline is not None else now + .1)
    if not wakeups:
        return None
    return max(0.0, min(wakeups) - now)


def _has_retry_budget(state: dict[str, Any], max_retries: int) -> bool:
    return int(state.get("attempts") or 0) <= max_retries


def _failure_count(envelopes: list[dict[str, Any]]) -> int:
    return sum(1 for item in envelopes if item.get("status") == "failed")


def _public_attempt(attempt: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_group": attempt.get("task_group"),
        "task_id": attempt.get("task_id"),
        "attempt": attempt.get("attempt"),
        "status": attempt.get("status"),
        "metadata": attempt.get("metadata") or {},
        "error": attempt.get("error"),
        "synthetic": bool(attempt.get("synthetic")),
        "discard_reason": attempt.get("discard_reason"),
    }


def _classify_error(exc: Exception, retryable: bool | None = None) -> dict[str, Any]:
    if isinstance(exc, TaskFailedError):
        error = dict(exc.error)
        if retryable is not None:
            error["retryable"] = retryable
        return error
    if isinstance(exc, RetryableSideEffectError):
        error = exc.envelope_error()
        if retryable is not None:
            error["retryable"] = retryable
        return error
    status_code = _status_code(exc)
    error_type = _error_type(exc, status_code)
    if retryable is None:
        retryable = _is_retryable(exc, status_code)
    return {
        "type": error_type,
        "message": _truncate(safe_provider_error(exc)["message"] or exc.__class__.__name__),
        "retryable": retryable,
        "status_code": status_code,
        **({"provider_http": exc.provider_diagnostics} if getattr(exc, "provider_diagnostics", None) else {}),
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
    if name == "reviewlengthlimiterror":
        return "generation_length_limit"
    if "timeout" in name:
        return "timeout"
    if "ratelimit" in name or "rate_limit" in name:
        return "rate_limit"
    if "connection" in name:
        return "connection"
    return "exception"


def _is_retryable(exc: Exception, status_code: int | None) -> bool:
    if getattr(exc, "retryable", None) is False:
        return False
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
