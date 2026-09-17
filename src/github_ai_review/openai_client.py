"""OpenAI client wrapper for structured review outputs."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from openai import OpenAI

from github_ai_review.persistence import (
    SideEffectReservation,
    SideEffectStore,
    canonical_json,
    request_digest,
)
from github_ai_review.side_effects import (
    AcceptedCallback,
    ProviderCapabilities,
    ProviderOutcome,
    RetryableSideEffectError,
    SideEffectExecutor,
)
from github_ai_review.tracing import ReviewRunTrace, extract_usage


class OpenAIReviewClient:
    """Responses API client with optional durable side-effect handling."""

    def __init__(
        self,
        api_key: str | None,
        model: str,
        *,
        trace: ReviewRunTrace | None = None,
        input_cost_per_1m: float = 0.0,
        output_cost_per_1m: float = 0.0,
        side_effect_store: SideEffectStore | None = None,
        thread_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("OPENAI_API_KEY is required when --review is enabled")
        self.api_key = api_key
        # Each Future is one attempt; SDK retries must not bypass the controller.
        self.client = OpenAI(api_key=api_key, max_retries=0)
        self.model = model
        self.trace = trace
        self.input_cost_per_1m = input_cost_per_1m
        self.output_cost_per_1m = output_cost_per_1m
        self.side_effect_store = side_effect_store
        self.thread_id = thread_id
        self.run_id = run_id

    def set_trace(self, trace: ReviewRunTrace | None) -> None:
        self.trace = trace

    def configure_persistence(
        self,
        side_effect_store: SideEffectStore | None,
        *,
        thread_id: str | None,
        run_id: str | None,
    ) -> None:
        """Attach a durable side-effect ledger to subsequent calls."""
        self.side_effect_store = side_effect_store
        self.thread_id = thread_id
        self.run_id = run_id

    def clone_with_trace(self, trace: ReviewRunTrace | None) -> "OpenAIReviewClient":
        return OpenAIReviewClient(
            api_key=self.api_key,
            model=self.model,
            trace=trace,
            input_cost_per_1m=self.input_cost_per_1m,
            output_cost_per_1m=self.output_cost_per_1m,
            side_effect_store=self.side_effect_store,
            thread_id=self.thread_id,
            run_id=self.run_id,
        )

    def complete_json(
        self,
        *,
        name: str,
        schema: dict[str, Any],
        instructions: str,
        payload: dict[str, Any],
        max_output_tokens: int = 2000,
    ) -> dict[str, Any]:
        if self.side_effect_store and self.thread_id and self.run_id:
            return self._complete_json_durable(
                name=name,
                schema=schema,
                instructions=instructions,
                payload=payload,
                max_output_tokens=max_output_tokens,
            )

        started = time.perf_counter()
        try:
            response = self.client.responses.create(
                model=self.model,
                instructions=instructions,
                input=json.dumps(payload, ensure_ascii=False),
                text={
                    "format": {
                        "type": "json_schema",
                        "name": name,
                        "schema": schema,
                        "strict": True,
                    }
                },
                max_output_tokens=max_output_tokens,
                store=False,
            )
            usage = extract_usage(response)
            payload_json = json.loads(response.output_text)
            self._record_llm_event(
                name=name, status="success", started=started, usage=usage
            )
            return payload_json
        except Exception as exc:
            self._record_llm_event(
                name=name,
                status="error",
                started=started,
                usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                error={"type": type(exc).__name__, "message": str(exc)},
            )
            raise

    def _complete_json_durable(
        self,
        *,
        name: str,
        schema: dict[str, Any],
        instructions: str,
        payload: dict[str, Any],
        max_output_tokens: int,
    ) -> dict[str, Any]:
        assert self.side_effect_store is not None
        assert self.thread_id is not None
        assert self.run_id is not None
        started = time.perf_counter()
        semantic_request = {
            "model": self.model,
            "instructions": instructions,
            "input": payload,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": name,
                    "schema": schema,
                    "strict": True,
                }
            },
            "max_output_tokens": max_output_tokens,
            "store": True,
        }
        # Identity addresses a versioned node invocation. Provider keys are
        # separate correlation data; none are used as local lookup fallbacks.
        from github_ai_review.task_versions import CURRENT_INVOCATION
        invocation = CURRENT_INVOCATION.get()
        legacy_operation_key = f"{self.thread_id}:{_operation_identity(name=name, model=self.model, instructions=instructions, schema=schema, payload=payload)}"
        if invocation and invocation.thread_id != self.thread_id:
            raise RuntimeError("Invocation scope belongs to a different workflow thread")
        operation_key = invocation.operation_key(name) if invocation else legacy_operation_key
        reference_key = request_digest(operation_key)[:48]
        semantic_digest = request_digest(semantic_request)
        frozen_request = {
            **semantic_request,
            "input": canonical_json(payload),
            "metadata": {
                "client_reference": reference_key,
                "request_digest": semantic_digest[:48],
            },
        }
        business_fields = _provider_business_fields(
            name=name, model=self.model, payload=payload
        )
        task_id = invocation.task_id if invocation else _task_id(name=name, payload=payload)
        try:
            reservation = self.side_effect_store.reserve(
                provider="openai",
                operation="responses.create",
                operation_key=operation_key,
                idempotency_key="review-" + uuid.uuid4().hex,
                reference_key=reference_key,
                business_key=canonical_json(business_fields),
                business_fields=business_fields,
                frozen_request=frozen_request,
                request_digest_value=request_digest(frozen_request),
                thread_id=self.thread_id,
                run_id=self.run_id,
                task_id=task_id,
                legacy_operation_key=legacy_operation_key if invocation and invocation.revision == 1 else None,
            )
            result = SideEffectExecutor(self.side_effect_store).run(
                OpenAIResponsesAdapter(self.client),
                reservation,
                run_id=self.run_id,
                task_id=task_id,
            )
            self._record_llm_event(
                name=name,
                status="success",
                started=started,
                usage=result.usage,
                metadata=result.metadata,
            )
            return result.value
        except Exception as exc:
            self._record_llm_event(
                name=name,
                status="error",
                started=started,
                usage={},
                error=(
                    exc.envelope_error()
                    if isinstance(exc, RetryableSideEffectError)
                    else {
                        "type": type(exc).__name__,
                        "message": str(exc),
                    }
                ),
            )
            raise

    def _record_llm_event(
        self,
        *,
        name: str,
        status: str,
        started: float,
        usage: dict[str, int],
        error: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if not self.trace:
            return
        latency_ms = int(round((time.perf_counter() - started) * 1000))
        estimated_cost = self.trace.estimate_llm_cost(
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
        )
        self.trace.record_event(
            category="llm",
            name=name,
            status=status,
            latency_ms=latency_ms,
            metadata={"model": self.model, **dict(metadata or {})},
            usage=usage,
            estimated_cost_usd=estimated_cost,
            error=error,
        )


def _task_id(*, name: str, payload: dict[str, Any]) -> str:
    if name == "chunk_review":
        return str((payload.get("chunk") or {}).get("chunk_id") or name)
    if name == "pr_review_report":
        return f"pr-{(payload.get('pull_request') or {}).get('number')}:aggregate"
    if name == "user_code_review_report":
        return f"user-{payload.get('owner')}:aggregate"
    return name


def _operation_identity(
    *,
    name: str,
    model: str,
    instructions: str,
    schema: dict[str, Any],
    payload: dict[str, Any],
) -> str:
    if name == "chunk_review":
        pull_request = payload.get("pull_request") or {}
        scope = {
            "repo": pull_request.get("repo"),
            "number": pull_request.get("number"),
            "updated_at": pull_request.get("updated_at"),
            "chunk_id": (payload.get("chunk") or {}).get("chunk_id"),
        }
    elif name == "pr_review_report":
        pull_request = payload.get("pull_request") or {}
        scope = {
            "repo": pull_request.get("repo"),
            "number": pull_request.get("number"),
            "updated_at": pull_request.get("updated_at"),
        }
    elif name == "user_code_review_report":
        scope = {
            "repo": payload.get("repo"),
            "owner": payload.get("owner"),
            "after": payload.get("after"),
            "before": payload.get("before"),
        }
    else:
        scope = {"payload_digest": request_digest(payload)}
    # The evidence digest gives a semantic business operation a source
    # revision. The contract digest allows an intentional prompt/schema
    # upgrade to become a new operation instead of colliding with old output.
    scope["evidence_digest"] = request_digest(payload)
    contract_digest = request_digest({"instructions": instructions, "schema": schema})
    return f"{name}:{model}:{contract_digest}:{request_digest(scope)}"


def _provider_business_fields(
    *, name: str, model: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """Keep structured business identity, even when this endpoint cannot query it.

    These values are inside the Responses input, not a fictitious search API.
    A different provider adapter must map identity to its real query schema.
    """
    pr = payload.get("pull_request") or {}
    if name in {"chunk_review", "pr_review_report"}:
        fields = {
            "repo": pr.get("repo"),
            "number": pr.get("number"),
            "updated_at": pr.get("updated_at"),
        }
        if name == "chunk_review":
            fields["chunk_id"] = (payload.get("chunk") or {}).get("chunk_id")
    else:
        fields = {key: payload.get(key) for key in ("repo", "owner", "after", "before")}
    return {"review_type": name, "model": model, **fields}


class OpenAIResponsesAdapter:
    """Responses supports stored resource retrieval and diagnostic request IDs.

    No documented key-based lookup/replay contract is assumed. Metadata is
    correlation data, not evidence that Responses can search by those fields.
    """

    capabilities = ProviderCapabilities(
        resource_retrieval=True, diagnostic_tracking=True
    )

    def __init__(self, client: Any) -> None:
        self.client = client

    def execute(
        self,
        request: SideEffectReservation,
        diagnostic_id: str,
        accepted: AcceptedCallback,
    ) -> ProviderOutcome:
        response = self.client.responses.create(
            **request.frozen_request,
            extra_headers={"X-Client-Request-Id": diagnostic_id},
        )
        accepted(getattr(response, "id", None), getattr(response, "_request_id", None))
        return self._outcome(response)

    def retrieve(self, request: SideEffectReservation) -> ProviderOutcome:
        response = self.client.responses.retrieve(request.provider_response_id)
        if getattr(response, "id", None) != request.provider_response_id:
            return ProviderOutcome("conflict")
        return self._outcome(response)

    def replay_idempotency(
        self,
        request: SideEffectReservation,
        diagnostic_id: str,
        accepted: AcceptedCallback,
    ) -> ProviderOutcome:
        return ProviderOutcome("unsupported")

    def lookup_reference(self, request: SideEffectReservation) -> ProviderOutcome:
        return ProviderOutcome("unsupported")

    def lookup_business(self, request: SideEffectReservation) -> ProviderOutcome:
        return ProviderOutcome("unsupported")

    @staticmethod
    def _outcome(response: Any) -> ProviderOutcome:
        identity = {
            "provider_response_id": getattr(response, "id", None),
            "provider_request_id": getattr(response, "_request_id", None),
        }
        status = getattr(response, "status", "completed")
        if status in {"queued", "in_progress"}:
            return ProviderOutcome("pending", **identity)
        if status != "completed" or not getattr(response, "output_text", None):
            return ProviderOutcome("unavailable", **identity)
        result = json.loads(response.output_text)
        if not isinstance(result, dict):
            return ProviderOutcome("unavailable", **identity)
        return ProviderOutcome(
            "completed", result=result, usage=extract_usage(response), **identity
        )
