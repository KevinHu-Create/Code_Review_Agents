"""Provider-side recovery strategies; scheduling belongs to the controller.

Adapters must scope lookups to the provider account, operation and source
revision, and validate that a returned result belongs to this request. A hash
stored locally is not a substitute for a provider query implementation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Protocol

from github_ai_review.persistence import (
    FrozenRequestMismatch,
    SideEffectReservation,
    SideEffectStore,
)
from github_ai_review.provider_transport import safe_provider_error


@dataclass(frozen=True)
class ProviderCapabilities:
    idempotency_replay: bool = False
    reference_lookup: bool = False
    business_lookup: bool = False
    resource_retrieval: bool = False
    diagnostic_tracking: bool = False


@dataclass(frozen=True)
class ProviderOutcome:
    status: Literal[
        "completed",
        "pending",
        "not_found",
        "unavailable",
        "unknown",
        "unsupported",
        "conflict",
    ]
    result: dict[str, Any] | None = None
    provider_response_id: str | None = None
    provider_request_id: str | None = None
    request_digest: str | None = None
    usage: dict[str, int] = field(default_factory=dict)


AcceptedCallback = Callable[[str | None, str | None], None]


class ProviderAdapter(Protocol):
    capabilities: ProviderCapabilities

    def execute(
        self,
        request: SideEffectReservation,
        diagnostic_id: str,
        accepted: AcceptedCallback,
    ) -> ProviderOutcome: ...

    def replay_idempotency(
        self,
        request: SideEffectReservation,
        diagnostic_id: str,
        accepted: AcceptedCallback,
    ) -> ProviderOutcome: ...

    def lookup_reference(self, request: SideEffectReservation) -> ProviderOutcome: ...

    def lookup_business(self, request: SideEffectReservation) -> ProviderOutcome: ...

    def retrieve(self, request: SideEffectReservation) -> ProviderOutcome: ...


class RetryableSideEffectError(RuntimeError):
    """An attempt lacks usable output; controller retries reconcile or resubmit."""

    def __init__(
        self,
        reason: str,
        *,
        effect_id: str,
        action: str = "reconcile",
        possible_duplicate: bool = False,
        recovery_path: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.effect_id = effect_id
        self.action = action
        self.possible_duplicate = possible_duplicate
        self.recovery_path = list(recovery_path or [])
        self.provider_diagnostics: dict[str, Any] | None = None

    def envelope_error(self) -> dict[str, Any]:
        return {
            "type": "side_effect_recovery",
            "message": self.reason,
            "retryable": True,
            "status_code": None,
            "source": "provider_recovery",
            "effect_id": self.effect_id,
            "next_action": self.action,
            "possible_duplicate": self.possible_duplicate,
            "recovery_path": self.recovery_path,
            **({"provider_http": self.provider_diagnostics} if self.provider_diagnostics else {}),
        }


@dataclass(frozen=True)
class EffectResult:
    value: dict[str, Any]
    metadata: dict[str, Any]
    usage: dict[str, int] = field(default_factory=dict)


class SideEffectExecutor:
    """One worker attempt: recover OR dispatch, never an internal retry loop."""

    def __init__(self, store: SideEffectStore) -> None:
        self.store = store

    def run(
        self,
        provider: ProviderAdapter,
        reservation: SideEffectReservation,
        *,
        run_id: str,
        task_id: str | None,
    ) -> EffectResult:
        effect_id = reservation.effect_id
        with self.store.execution_guard(effect_id) as acquired:
            if not acquired:
                raise RetryableSideEffectError(
                    "operation_in_flight", effect_id=effect_id
                )
            request = self.store.load(effect_id)
            if request.status == "succeeded" and request.response is not None:
                return EffectResult(
                    request.response, {"effect_id": effect_id, "replayed": True}
                )
            attempt_id = self.store.begin_attempt(
                effect_id, run_id=run_id, task_id=task_id
            )
            path: list[dict[str, Any]] = []
            possible_duplicate = (
                request.dispatch_count > 0 and request.retry_action == "resubmit"
            )

            def accepted(response_id: str | None, request_id: str | None) -> None:
                self.store.mark_provider_accepted(
                    effect_id,
                    provider_response_id=response_id,
                    provider_request_id=request_id,
                )
                self.store.record_attempt(
                    attempt_id,
                    status="provider_accepted",
                    provider_response_id=response_id,
                    provider_request_id=request_id,
                )

            def consume(outcome: ProviderOutcome, strategy: str) -> EffectResult | None:
                diagnostics = getattr(provider, "response_metadata", {}).get("provider_http")
                path.append({"strategy": strategy, "status": outcome.status,
                             **({"provider_http": diagnostics} if diagnostics else {})})
                self.store.record_attempt(
                    attempt_id, status="recovering", recovery_path=path
                )
                if outcome.status == "conflict" or (
                    outcome.request_digest is not None
                    and outcome.request_digest != request.request_digest
                ):
                    raise FrozenRequestMismatch(
                        "Provider result does not match the frozen operation"
                    )
                if outcome.provider_response_id or outcome.provider_request_id:
                    accepted(outcome.provider_response_id, outcome.provider_request_id)
                if outcome.status == "completed" and outcome.result is not None:
                    self.store.mark_succeeded(
                        effect_id,
                        outcome.result,
                        provider_response_id=outcome.provider_response_id,
                        provider_request_id=outcome.provider_request_id,
                    )
                    self.store.record_attempt(
                        attempt_id,
                        status="succeeded",
                        recovery_path=path,
                        possible_duplicate=possible_duplicate,
                    )
                    return EffectResult(
                        outcome.result,
                        {
                            "effect_id": effect_id,
                            "replayed": False,
                            "reconciled": strategy != "execute",
                            "recovery_path": path,
                            "possible_duplicate": possible_duplicate,
                        },
                        outcome.usage if strategy in {"execute", "idempotency"} else {},
                    )
                if outcome.status == "pending":
                    # Reschedule polling, not another create, while execution is known active.
                    raise RetryableSideEffectError(
                        "provider_pending",
                        effect_id=effect_id,
                        recovery_path=path,
                    )
                return None

            try:
                if request.dispatch_count == 0 or request.retry_action == "resubmit":
                    request = self.store.prepare_dispatch(
                        effect_id,
                        attempt_id,
                        possible_duplicate=possible_duplicate,
                    )
                    result = consume(
                        provider.execute(request, attempt_id, accepted), "execute"
                    )
                    if result is not None:
                        return result
                    raise RetryableSideEffectError(
                        "provider_result_unavailable",
                        effect_id=effect_id,
                        # Give recovery one chance before requesting a fresh execution.
                        recovery_path=path,
                        possible_duplicate=possible_duplicate,
                    )

                strategies: list[tuple[str, bool, Callable[[], ProviderOutcome]]] = []
                if request.provider_response_id:
                    strategies.append(
                        (
                            "resource",
                            provider.capabilities.resource_retrieval,
                            lambda: provider.retrieve(request),
                        )
                    )

                def replay() -> ProviderOutcome:
                    replay_request = self.store.prepare_dispatch(
                        effect_id, attempt_id, replay=True
                    )
                    return provider.replay_idempotency(
                        replay_request, attempt_id, accepted
                    )

                strategies.extend(
                    [
                        (
                            "idempotency",
                            provider.capabilities.idempotency_replay,
                            replay,
                        ),
                        (
                            "reference",
                            provider.capabilities.reference_lookup,
                            lambda: provider.lookup_reference(request),
                        ),
                        (
                            "business",
                            provider.capabilities.business_lookup,
                            lambda: provider.lookup_business(request),
                        ),
                    ]
                )
                for strategy, supported, query in strategies:
                    if not supported:
                        path.append({"strategy": strategy, "status": "unsupported"})
                        continue
                    try:
                        outcome = query()
                    except FrozenRequestMismatch:
                        raise
                    except Exception as exc:
                        if (getattr(exc, "status_code", None) in {400, 401, 403}
                                or getattr(exc, "retryable", None) is False):
                            raise
                        # A query error is not proof of nonexecution. Other read
                        # strategies may still retrieve the missing output.
                        path.append(
                            {
                                "strategy": strategy,
                                "status": "unknown",
                                "error_type": type(exc).__name__,
                                **({"provider_http": exc.provider_diagnostics}
                                   if getattr(exc, "provider_diagnostics", None) else {}),
                            }
                        )
                        self.store.record_attempt(
                            attempt_id, status="recovering", recovery_path=path
                        )
                        continue
                    result = consume(outcome, strategy)
                    if result is not None:
                        return result
                if provider.capabilities.diagnostic_tracking:
                    path.append({"strategy": "diagnostic", "status": "support_only"})
                # User policy: inability to recover output is retryable. The
                # controller must schedule a NEW attempt before resubmission.
                raise RetryableSideEffectError(
                    "provider_result_unrecoverable",
                    effect_id=effect_id,
                    action="resubmit",
                    possible_duplicate=True,
                    recovery_path=path,
                )
            except RetryableSideEffectError as exc:
                exc.provider_diagnostics = getattr(provider, "response_metadata", {}).get("provider_http")
                error = exc.envelope_error()
                self.store.mark_retry(effect_id, error, action=exc.action)
                self.store.record_attempt(
                    attempt_id,
                    status="retryable_failed",
                    recovery_path=path,
                    error=error,
                    possible_duplicate=exc.possible_duplicate,
                )
                raise
            except Exception as exc:
                error = safe_provider_error(exc)
                self.store.mark_unknown(effect_id, error)
                self.store.record_attempt(
                    attempt_id,
                    status="error",
                    recovery_path=path,
                    error=error,
                    provider_request_id=(error.get("provider_http", {}).get("provider_request_id")
                                         if "provider_http" in error else getattr(exc, "request_id", None)),
                )
                raise
