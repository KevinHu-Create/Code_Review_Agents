"""Structured review clients for OpenAI, NVIDIA and DeepSeek."""

from __future__ import annotations

import json
import hashlib
import time
import uuid
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator, ValidationError
from openai import OpenAI

from github_ai_review.config import DEEPSEEK_MAX_OUTPUT_TOKENS, LLM_BASE_URLS, deepseek_output_contract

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
from github_ai_review.provider_transport import ProviderGate, ProviderTransport, shared_gate, safe_provider_error


class OpenAIReviewClient:
    """Provider-specific API calls behind the existing structured review contract."""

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
        provider: str = "openai",
        base_url: str | None = None,
        reasoning_effort: str | None = None,
        max_output_tokens: int | None = None,
        timeout_seconds: float = 300,
        max_concurrency: int = 0,
        requests_per_minute: float = 0,
        backoff_base_seconds: float = 2,
        backoff_max_seconds: float = 60,
        admission_gate: ProviderGate | None = None,
    ) -> None:
        if provider not in LLM_BASE_URLS:
            raise ValueError("Review provider must be openai, nvidia, or deepseek")
        if not api_key:
            raise ValueError(f"{provider.upper()}_API_KEY is required when --review is enabled")
        self.provider = provider
        self.api_mode = "responses" if provider == "openai" else "chat_completions"
        self.base_url = _validated_base_url(base_url or LLM_BASE_URLS[provider])
        if provider == "nvidia":
            reasoning_effort = reasoning_effort or "max"
            if reasoning_effort not in {"low", "high", "max"}:
                raise ValueError("NVIDIA Kimi K3 reasoning effort must be low, high, or max")
            max_output_tokens = 16384 if max_output_tokens is None else max_output_tokens
            if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= 65536:
                raise ValueError("NVIDIA Kimi K3 max_output_tokens must be between 1 and 65536")
        if provider == "deepseek":
            reasoning_effort = reasoning_effort or "high"
            if reasoning_effort not in {"none", "low", "high", "max"}:
                raise ValueError("DeepSeek reasoning effort must be none, low, high, or max")
            max_output_tokens = DEEPSEEK_MAX_OUTPUT_TOKENS if max_output_tokens is None else max_output_tokens
            if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= DEEPSEEK_MAX_OUTPUT_TOKENS:
                raise ValueError("DeepSeek max_output_tokens must be between 1 and 393216")
        if max_output_tokens is not None and (type(max_output_tokens) is not int or max_output_tokens < 1):
            raise ValueError("max_output_tokens must be a positive integer")
        if not isinstance(timeout_seconds, (int, float)) or not 0 < timeout_seconds < float("inf"):
            raise ValueError("timeout_seconds must be finite and positive")
        self.reasoning_effort = reasoning_effort
        self.max_output_tokens = max_output_tokens
        self.timeout_seconds = timeout_seconds
        self.api_key = api_key
        self.admission_gate = admission_gate or shared_gate(
            provider, self.base_url, api_key, max_concurrency=max_concurrency,
            requests_per_minute=requests_per_minute, backoff_base_seconds=backoff_base_seconds,
            backoff_max_seconds=backoff_max_seconds)
        # Each Future is one attempt; SDK retries must not bypass the controller.
        # Explicit endpoints prevent an ambient OPENAI_BASE_URL changing providers.
        self.client = OpenAI(api_key=api_key, base_url=self.base_url,
                             timeout=timeout_seconds, max_retries=0)
        self.model = model
        self.trace = trace
        self.input_cost_per_1m = input_cost_per_1m
        self.output_cost_per_1m = output_cost_per_1m
        self.side_effect_store = side_effect_store
        self.thread_id = thread_id
        self.run_id = run_id

    @property
    def identity_config(self) -> dict[str, Any]:
        """Nonlegacy provider identity for workflow, task and effect isolation."""
        if (self.provider == "openai" and self.base_url == "https://api.openai.com/v1"
                and self.reasoning_effort is None and self.max_output_tokens is None):
            return {}
        return {"provider": self.provider, "base_url": self.base_url,
                "api_mode": self.api_mode, "reasoning_effort": self.reasoning_effort,
                "max_output_tokens": self.max_output_tokens,
                **({"structured_output": deepseek_output_contract(self.base_url)}
                   if self.provider == "deepseek" else {})}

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
            provider=self.provider,
            base_url=self.base_url,
            reasoning_effort=self.reasoning_effort,
            max_output_tokens=self.max_output_tokens,
            timeout_seconds=self.timeout_seconds,
            admission_gate=self.admission_gate,
        )

    def _transport(self, *, base_url: str | None = None) -> ProviderTransport:
        from github_ai_review.task_versions import CURRENT_INVOCATION
        invocation = CURRENT_INVOCATION.get()
        context = {"thread_id": self.thread_id, "run_id": self.run_id,
                   "task_id": invocation.task_id if invocation else None,
                   "base_url": base_url or self.base_url}
        def emit(detail):
            if self.trace is not None:
                self.trace.record_event(category="provider_http", name=detail["operation"],
                    status="error" if detail["error_type"] else "success",
                    latency_ms=round(detail["http_latency_ms"]),
                    metadata=detail)
        return ProviderTransport(self.admission_gate, provider=self.provider, model=self.model,
                                 secret=self.api_key, emit=emit, context=context)

    def complete_json(
        self,
        *,
        name: str,
        schema: dict[str, Any],
        instructions: str,
        payload: dict[str, Any],
        max_output_tokens: int = 2000,
    ) -> dict[str, Any]:
        max_output_tokens = self.max_output_tokens or max_output_tokens
        Draft202012Validator.check_schema(schema)
        if self.side_effect_store and self.thread_id and self.run_id:
            return self._complete_json_durable(
                name=name,
                schema=schema,
                instructions=instructions,
                payload=payload,
                max_output_tokens=max_output_tokens,
            )

        started = time.perf_counter()
        adapter = None
        usage: dict[str, int] = {}
        metadata: dict[str, Any] = {}
        try:
            if self.api_mode == "chat_completions":
                adapter = self._chat_adapter(schema)
                outcome = adapter.create(self._chat_request(
                    schema=schema, instructions=instructions, payload=payload,
                    max_output_tokens=max_output_tokens))
                metadata = adapter.response_metadata
            else:
                request = self._responses_request(name=name, schema=schema,
                    instructions=instructions, payload=payload,
                    max_output_tokens=max_output_tokens, store=False)
                raw = self._transport().call("responses.create",
                    lambda: self.client.responses.with_raw_response.create(**request), metadata, body=request)
                response = raw.parse()
                metadata.update(_response_metadata(response))
                usage = extract_usage(response)
                outcome = OpenAIResponsesAdapter._outcome(response, schema)
            if self.provider == "nvidia" and outcome.status == "pending":
                raise ValueError("NVIDIA request remains pending (poll UUID: "
                    f"{outcome.provider_response_id}); nonpersistent review cannot retain "
                    "polling state. Enable checkpoints for resumable review.")
            if outcome.status != "completed" or outcome.result is None:
                raise ValueError("Provider did not return a completed JSON review")
            self._record_llm_event(
                name=name, status="success", started=started, usage=outcome.usage,
                metadata=metadata,
            )
            return outcome.result
        except Exception as exc:
            error = (_invalid_review_retry(exc, "nonpersistent-review")
                     if isinstance(exc, _InvalidReviewResponse) else exc)
            self._record_llm_event(
                name=name,
                status="error",
                started=started,
                usage=adapter.response_usage if adapter is not None else usage,
                metadata=adapter.response_metadata if adapter is not None else metadata,
                error=(error.envelope_error() if isinstance(error, RetryableSideEffectError)
                       else safe_provider_error(error)),
            )
            if error is not exc:
                raise error from None
            raise

    def _chat_request(self, *, schema: dict[str, Any], instructions: str,
                      payload: dict[str, Any], max_output_tokens: int) -> dict[str, Any]:
        # The hosted K3 endpoint documents these chat fields, but not
        # response_format. Schema prompting + local validation is an explicit
        # contract, not a claim of server-side constrained decoding or fallback.
        # https://docs.api.nvidia.com/nim/reference/moonshotai-kimi-k3-infer
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": instructions +
                 ("\n\nSubmit the final object via submit_review, matching this JSON Schema:\n"
                  if self.provider == "deepseek" else
                  "\n\nReturn only one JSON object matching this JSON Schema. "
                  "Do not include Markdown fences or prose outside the JSON object.\n") + canonical_json(schema)},
                {"role": "user", "content": canonical_json(payload)},
            ],
            "max_tokens": max_output_tokens,
            "temperature": 1.0,
            "reasoning_effort": self.reasoning_effort,
            "stream": False,
        }
        if self.provider == "deepseek":
            # Strict function arguments enforce structure at the provider. Auto
            # selection preserves thinking; named/required choices reject it.
            body.pop("temperature")  # Ineffective in thinking mode.
            body["thinking"] = {"type": "disabled" if self.reasoning_effort == "none" else "enabled"}
            body["tools"] = [{"type": "function", "function": {
                "name": "submit_review", "description": "Submit the complete final review. This is the only final-output channel; do not submit prose or a JSON content message.",
                "strict": True, "parameters": deepseek_strict_schema(schema)}}]
            body["messages"][0]["content"] += (
                "\nFor this API the output object MUST be the arguments of submit_review, "
                "not message content. Submit exactly one submit_review call, alone, when done. "
                "Do not omit any required field, add extra fields, or use values outside enums.")
        return body

    def _chat_adapter(self, schema: dict[str, Any]) -> "ChatCompletionsAdapter":
        if self.provider == "deepseek":
            endpoint = deepseek_output_contract(self.base_url)["endpoint"]
            return DeepSeekChatAdapter(self.client.with_options(base_url=endpoint), schema,
                                       self._transport(base_url=endpoint))
        return NVIDIAChatAdapter(self.client, schema, self._transport())

    def _responses_request(self, *, name: str, schema: dict[str, Any],
                           instructions: str, payload: dict[str, Any],
                           max_output_tokens: int, store: bool) -> dict[str, Any]:
        request = {
            "model": self.model, "instructions": instructions,
            "input": json.dumps(payload, ensure_ascii=False),
            "text": {"format": {"type": "json_schema", "name": name,
                                "schema": schema, "strict": True}},
            "max_output_tokens": max_output_tokens, "store": store,
        }
        if self.reasoning_effort is not None:
            request["reasoning"] = {"effort": self.reasoning_effort}
        return request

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
        if self.api_mode == "chat_completions":
            semantic_request = self._chat_request(schema=schema, instructions=instructions,
                payload=payload, max_output_tokens=max_output_tokens)
        else:
            semantic_request = self._responses_request(name=name, schema=schema,
                instructions=instructions, payload=payload,
                max_output_tokens=max_output_tokens, store=True)
            semantic_request["input"] = payload  # Preserve original OpenAI migration digests.
        # Identity addresses a versioned node invocation. Provider keys are
        # separate correlation data; none are used as local lookup fallbacks.
        from github_ai_review.task_versions import CURRENT_INVOCATION
        invocation = CURRENT_INVOCATION.get()
        legacy_operation_key = f"{self.thread_id}:{_operation_identity(name=name, model=self.model, instructions=instructions, schema=schema, payload=payload)}"
        if invocation and invocation.thread_id != self.thread_id:
            raise RuntimeError("Invocation scope belongs to a different workflow thread")
        operation_key = invocation.operation_key(name) if invocation else legacy_operation_key
        if self.identity_config:
            operation_key += ":provider-v1:" + request_digest({
                **self.identity_config, "effective_max_output_tokens": max_output_tokens})
        reference_key = request_digest(operation_key)[:48]
        semantic_digest = request_digest(semantic_request)
        frozen_request = semantic_request if self.api_mode == "chat_completions" else {
            **semantic_request, "input": canonical_json(payload),
            "metadata": {"client_reference": reference_key,
                         "request_digest": semantic_digest[:48]},
        }
        business_fields = _provider_business_fields(
            name=name, model=self.model, payload=payload
        )
        if self.identity_config:
            business_fields["provider_config"] = self.identity_config
        task_id = invocation.task_id if invocation else _task_id(name=name, payload=payload)
        adapter = (self._chat_adapter(schema) if self.api_mode == "chat_completions"
                   else OpenAIResponsesAdapter(self.client, self._transport()))
        try:
            reservation = self.side_effect_store.reserve(
                provider=self.provider,
                operation="chat.completions.create" if self.api_mode == "chat_completions" else "responses.create",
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
                legacy_operation_key=(legacy_operation_key if not self.identity_config
                                      and invocation and invocation.revision == 1 else None),
            )
            result = SideEffectExecutor(self.side_effect_store).run(
                adapter,
                reservation,
                run_id=self.run_id,
                task_id=task_id,
            )
            _validate_json_result(result.value, schema)
            self._record_llm_event(
                name=name,
                status="success",
                started=started,
                usage=(result.usage or adapter.response_usage if self.api_mode == "chat_completions"
                       else result.usage),
                metadata={**result.metadata, **adapter.response_metadata},
            )
            return result.value
        except Exception as exc:
            self._record_llm_event(
                name=name,
                status="error",
                started=started,
                usage=getattr(adapter, "response_usage", {}),
                metadata=adapter.response_metadata,
                error=(
                    exc.envelope_error()
                    if isinstance(exc, RetryableSideEffectError)
                    else safe_provider_error(exc)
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
            metadata={"model": self.model, "provider": self.provider,
                      "api_mode": self.api_mode, "base_url": self.base_url,
                      "reasoning_effort": self.reasoning_effort,
                      "max_output_tokens": self.max_output_tokens,
                      **dict(metadata or {})},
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


def _validated_base_url(value: str) -> str:
    parsed = urlsplit(value)
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("Provider base URL has an invalid port") from exc
    if (parsed.scheme not in {"https", "http"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or "?" in value or "#" in value or any(c.isspace() for c in value)):
        raise ValueError("Provider base URL must be an HTTP(S) URL without credentials, query, or fragment")
    return value.rstrip("/")


def _field(value: Any, key: str, default: Any = None) -> Any:
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


def _response_metadata(response: Any) -> dict[str, Any]:
    metadata = {key: value for key, value in {
        "response_model": _field(response, "model"),
        "remote_response_id": _field(response, "id"),
    }.items() if isinstance(value, str)}
    # Deliberately retain only bounded classifications and lengths, never
    # response/reasoning/refusal text or a raw provider body.
    status = _field(response, "status", "completed")
    metadata["response_status"] = status if status in (
        "completed", "queued", "in_progress", "incomplete", "failed", "cancelled"
    ) else "unknown"
    choices = _field(response, "choices")
    if isinstance(choices, list):
        metadata["choice_count"] = len(choices)
        choice = choices[0] if choices else None
        finish = _field(choice, "finish_reason")
        metadata["finish_reason"] = finish if finish in (
            "stop", "length", "content_filter", "tool_calls", "function_call",
            "insufficient_system_resource", "aborted", None
        ) else "unknown"
        message = _field(choice, "message")
        content = _field(message, "content")
        reasoning = _field(message, "reasoning_content") or _field(message, "reasoning")
        metadata["content_length"] = len(content) if isinstance(content, str) else 0
        metadata["reasoning_length"] = len(reasoning) if isinstance(reasoning, str) else 0
        metadata["has_refusal"] = bool(_field(message, "refusal"))
        metadata["has_tool_calls"] = bool(_field(message, "tool_calls") or _field(message, "function_call"))
        submissions = [_field(_field(call, "function"), "arguments")
                       for call in (_field(message, "tool_calls") or [])
                       if _field(_field(call, "function"), "name") == "submit_review"]
        if len(submissions) == 1 and isinstance(submissions[0], str):
            metadata["submission_length"] = len(submissions[0])
            metadata["submission_sha256"] = hashlib.sha256(submissions[0].encode()).hexdigest()
    else:
        content = _field(response, "output_text")
        metadata["content_length"] = len(content) if isinstance(content, str) else 0
    return metadata


class _InvalidReviewResponse(ValueError):
    """Completed but unusable output; messages contain no provider content."""


class _NonRetryableReviewResponse(ValueError):
    """Explicit refusal/unsupported tool invocation, not a transient parse error."""

    retryable = False


class ReviewLengthLimitError(_NonRetryableReviewResponse):
    """An unchanged frozen input/output allowance cannot resolve truncation."""


def _invalid_review_retry(exc: _InvalidReviewResponse, effect_id: str) -> RetryableSideEffectError:
    return RetryableSideEffectError(str(exc), effect_id=effect_id, action="resubmit",
                                    possible_duplicate=True)


def _validate_json_result(result: Any, schema: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise ValueError("Review response must be a JSON object")
    Draft202012Validator(schema).validate(result)
    return result


def _parse_json_result(text: Any, schema: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Review response is empty")
    def reject_constant(value: str) -> None:
        raise ValueError("Review response contains a non-JSON numeric constant")
    return _validate_json_result(json.loads(text, parse_constant=reject_constant), schema)


def _parse_chat_review(text: Any, schema: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise _InvalidReviewResponse("Review response is empty")
    try:
        return _parse_json_result(text, schema)
    except json.JSONDecodeError as exc:
        raise _InvalidReviewResponse(
            f"Review JSON syntax error at line {exc.lineno}, column {exc.colno}") from None
    except ValidationError as exc:
        # Schema locations are from our schema, not attacker-controlled values.
        path = "/".join(str(p) for p in exc.absolute_schema_path)[:256]
        raise _InvalidReviewResponse(
            f"Review schema violation: keyword={exc.validator}; schema_path={path}") from None
    except ValueError:
        raise _InvalidReviewResponse("Review must be a JSON object with finite numbers") from None


def deepseek_strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Compile the documented strict subset; retain full validation locally.

    String/array length and array uniqueness remain full local constraints;
    unknown constraints fail closed, not silently ignored.
    """
    allowed = {"type", "properties", "required", "additionalProperties", "items",
               "enum", "anyOf", "description", "pattern", "format", "minimum",
               "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
               "minItems", "maxItems", "uniqueItems", "minLength", "maxLength"}
    if set(schema) - allowed:
        raise ValueError("Unsupported DeepSeek strict schema keyword")
    schema_type = schema.get("type")
    if schema_type is not None and (not isinstance(schema_type, str)
            or schema_type not in {"object", "string", "number", "integer", "boolean", "array"}):
        raise ValueError("Unsupported DeepSeek strict schema type")
    if schema.get("type") == "object" and (
        set(schema.get("required", [])) != set(schema.get("properties", {}))
        or schema.get("additionalProperties") is not False
    ):
        raise ValueError("Strict review objects require every property and forbid extras")
    output = {}
    for key, value in schema.items():
        if key in {"minLength", "maxLength", "minItems", "maxItems", "uniqueItems"}:
            continue
        if key == "properties":
            value = {name: deepseek_strict_schema(child) for name, child in value.items()}
        elif key == "items":
            value = deepseek_strict_schema(value)
        elif key == "anyOf":
            value = [deepseek_strict_schema(child) for child in value]
        output[key] = value
    return output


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

    def __init__(self, client: Any, transport: ProviderTransport | None = None) -> None:
        self.client = client
        self.transport = transport
        self.response_metadata: dict[str, Any] = {}

    def execute(
        self,
        request: SideEffectReservation,
        diagnostic_id: str,
        accepted: AcceptedCallback,
    ) -> ProviderOutcome:
        if self.transport:
            raw = self.transport.call("responses.create",
                lambda: self.client.responses.with_raw_response.create(**request.frozen_request,
                    extra_headers={"X-Client-Request-Id": diagnostic_id}),
                self.response_metadata, body=request.frozen_request, local_attempt_id=diagnostic_id)
            response = raw.parse()
        else:  # Compatibility for independent adapter contract fakes.
            response = self.client.responses.create(**request.frozen_request,
                extra_headers={"X-Client-Request-Id": diagnostic_id})
        accepted(getattr(response, "id", None), getattr(response, "_request_id", None))
        self.response_metadata.update(_response_metadata(response))
        return self._outcome(response, request.frozen_request["text"]["format"]["schema"])

    def retrieve(self, request: SideEffectReservation) -> ProviderOutcome:
        if self.transport:
            raw = self.transport.call("responses.retrieve",
                lambda: self.client.responses.with_raw_response.retrieve(request.provider_response_id),
                self.response_metadata)
            response = raw.parse()
        else:
            response = self.client.responses.retrieve(request.provider_response_id)
        if getattr(response, "id", None) != request.provider_response_id:
            return ProviderOutcome("conflict")
        self.response_metadata.update(_response_metadata(response))
        return self._outcome(response, request.frozen_request["text"]["format"]["schema"])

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
    def _outcome(response: Any, schema: dict[str, Any] | None = None) -> ProviderOutcome:
        identity = {
            "provider_response_id": getattr(response, "id", None),
            "provider_request_id": getattr(response, "_request_id", None),
        }
        status = getattr(response, "status", "completed")
        if status in {"queued", "in_progress"}:
            return ProviderOutcome("pending", **identity)
        if status != "completed" or not getattr(response, "output_text", None):
            return ProviderOutcome("unavailable", **identity)
        for output in getattr(response, "output", None) or []:
            if any(_field(content, "type") == "refusal" for content in _field(output, "content", []) or []):
                raise ValueError("Provider refused the review request")
        result = _parse_json_result(response.output_text, schema or {})
        return ProviderOutcome(
            "completed", result=result, usage=extract_usage(response), **identity
        )


class ChatCompletionsAdapter:
    """One POST per attempt; no unsupported provider recovery guarantees."""

    capabilities = ProviderCapabilities()

    def __init__(self, client: Any, schema: dict[str, Any], transport: ProviderTransport | None = None) -> None:
        self.client = client
        self.transport = transport
        self.schema = schema
        self.response_metadata: dict[str, Any] = {}
        self.response_usage: dict[str, int] = {}

    def execute(self, request: SideEffectReservation, diagnostic_id: str,
                accepted: AcceptedCallback) -> ProviderOutcome:
        try:
            return self.create(request.frozen_request, accepted, local_attempt_id=diagnostic_id)
        except _InvalidReviewResponse as exc:
            raise _invalid_review_retry(exc, request.effect_id) from None

    def create(self, body: dict[str, Any],
               accepted: AcceptedCallback = lambda response_id, request_id: None,
               *, local_attempt_id: str | None = None) -> ProviderOutcome:
        # Persist the actual wire body. The SDK needs nonstandard thinking in
        # extra_body, which it flattens back into the same JSON at dispatch.
        kwargs = dict(body)
        if "thinking" in kwargs:
            kwargs["extra_body"] = {"thinking": kwargs.pop("thinking")}
        send = lambda: self.client.chat.completions.with_raw_response.create(**kwargs)
        raw = (self.transport.call("chat.completions.create", send, self.response_metadata,
                                   body=body, local_attempt_id=local_attempt_id)
               if self.transport else send())
        return self._raw_outcome(raw, accepted=accepted)

    def _raw_outcome(self, raw: Any, *,
                     accepted: AcceptedCallback = lambda response_id, request_id: None) -> ProviderOutcome:
        self.response_metadata["http_status_code"] = raw.status_code
        if raw.status_code != 200:
            raise _InvalidReviewResponse("Chat completion returned an unexpected HTTP status")
        self.response_metadata["response_status"] = "completed"
        header_id = raw.headers.get("x-request-id") or raw.headers.get("request-id")
        # A completion ID is diagnostic data, not a retrievable resource ID.
        accepted(None, header_id)
        try:
            response = raw.parse() if callable(getattr(raw, "parse", None)) else raw.json()
        except (ValueError, ValidationError):
            raise _InvalidReviewResponse("Chat completion body is not valid JSON") from None
        self.response_metadata.update(_response_metadata(response))
        self.response_usage = extract_usage(response)
        try:
            outcome = self.outcome(response, self.schema)
        except _InvalidReviewResponse as exc:
            # Only our sanitized diagnostic, never the invalid instance/reasoning.
            self.response_metadata["validation_error"] = str(exc)
            raise
        return replace(outcome, provider_request_id=header_id)

    @staticmethod
    def outcome(response: Any, schema: dict[str, Any]) -> ProviderOutcome:
        choices = _field(response, "choices")
        if not isinstance(choices, list) or len(choices) != 1:
            raise _InvalidReviewResponse("Chat completion must return exactly one completed review choice")
        choice = choices[0]
        message = _field(choice, "message")
        finish = _field(choice, "finish_reason")
        if (finish in ("content_filter", "tool_calls", "function_call")
                or _field(message, "refusal") or _field(message, "tool_calls")
                or _field(message, "function_call")):
            raise _NonRetryableReviewResponse("Chat completion returned a refusal or tool call instead of a JSON review")
        if finish == "length":
            raise ReviewLengthLimitError(
                "Output/context length limit reached; change the allowance or input in a new versioned run")
        if finish != "stop":
            raise _InvalidReviewResponse("Chat review was truncated or did not finish normally")
        result = _parse_chat_review(_field(message, "content"), schema)
        return ProviderOutcome("completed", result=result, usage=extract_usage(response))

    def retrieve(self, request: SideEffectReservation) -> ProviderOutcome:
        return ProviderOutcome("unsupported")

    def replay_idempotency(self, request: SideEffectReservation, diagnostic_id: str,
                           accepted: AcceptedCallback) -> ProviderOutcome:
        return ProviderOutcome("unsupported")

    def lookup_reference(self, request: SideEffectReservation) -> ProviderOutcome:
        return ProviderOutcome("unsupported")

    def lookup_business(self, request: SideEffectReservation) -> ProviderOutcome:
        return ProviderOutcome("unsupported")


class DeepSeekChatAdapter(ChatCompletionsAdapter):
    """Official DeepSeek chat; IDs are diagnostics, not a result-retrieval API.

    Completed local results replay. Unknown remote outcomes return to the
    controller for frozen-body resubmission with possible-duplicate tracking.
    No idempotency/reference/business lookup or NVIDIA polling is claimed.
    """

    @staticmethod
    def outcome(response: Any, schema: dict[str, Any]) -> ProviderOutcome:
        choices = _field(response, "choices")
        if not isinstance(choices, list) or len(choices) != 1:
            raise _InvalidReviewResponse("Expected exactly one review choice")
        choice, = choices
        message = _field(choice, "message")
        finish = _field(choice, "finish_reason")
        if finish == "length":
            raise ReviewLengthLimitError("Output/context length limit reached; start a versioned run with changed inputs")
        if _field(message, "refusal") or finish == "content_filter":
            raise _NonRetryableReviewResponse("Provider refused structured review")
        calls = _field(message, "tool_calls")
        if (finish != "tool_calls" or not isinstance(calls, list) or len(calls) != 1
                or _field(calls[0], "type") != "function"
                or _field(_field(calls[0], "function"), "name") != "submit_review"):
            raise _InvalidReviewResponse("Expected one standalone submit_review tool call; plain content is not accepted")
        result = _parse_chat_review(_field(_field(calls[0], "function"), "arguments"), schema)
        return ProviderOutcome("completed", result=result, usage=extract_usage(response))


class NVIDIAChatAdapter(ChatCompletionsAdapter):
    """Hosted K3 chat with UUID-based 202 polling, never completion-ID retrieval.

    Each attempt performs at most one HTTP operation. Controller retries poll
    known pending work; no SDK retries or key-based recovery are claimed.
    https://docs.api.nvidia.com/nim/reference/moonshotai-kimi-k3-statuspolling
    """

    capabilities = ProviderCapabilities(resource_retrieval=True)

    def retrieve(self, request: SideEffectReservation) -> ProviderOutcome:
        request_id = _poll_request_id(request.provider_response_id)
        if request_id is None:
            return ProviderOutcome("conflict")
        # SDK get keeps the same configured endpoint/auth/timeout/retry policy.
        # Raw status and headers are required to distinguish 202 from completion.
        try:
            send = lambda: self.client.get(f"/status/{request_id}", cast_to=httpx.Response)
            raw = (self.transport.call("chat.completions.poll", send, self.response_metadata)
                   if self.transport else send())
            try:
                return self._raw_outcome(raw, polling_id=request_id)
            finally:
                raw.close()
        except _InvalidReviewResponse as exc:
            # HTTP 200 has completed the pending invocation. A new controller
            # attempt must POST the same frozen body, not repoll this UUID.
            raise _invalid_review_retry(exc, request.effect_id) from None
        except Exception as exc:
            # A failed poll is not a failed invocation: keep the known UUID and
            # let the controller schedule another GET, never an accidental POST.
            status = getattr(exc, "status_code", None)
            name = type(exc).__name__.lower()
            if status in {408, 429, 500, 502, 503, 504} or any(
                    marker in name for marker in ("timeout", "connection")):
                return ProviderOutcome("pending", provider_response_id=request_id)
            raise

    def _raw_outcome(self, raw: Any, *, polling_id: str | None = None,
                     accepted: AcceptedCallback = lambda response_id, request_id: None) -> ProviderOutcome:
        self.response_metadata["http_status_code"] = raw.status_code
        header_id = raw.headers.get("NVCF-REQID")
        if raw.status_code == 202:
            self.response_metadata["response_status"] = "pending"
            request_id = _poll_request_id(header_id) or polling_id
            if request_id is None:
                raise ValueError("NVIDIA returned 202 without a valid NVCF-REQID polling UUID")
            if polling_id and header_id and _poll_request_id(header_id) != polling_id:
                return ProviderOutcome("conflict")
            accepted(request_id, header_id)
            return ProviderOutcome("pending", provider_response_id=request_id,
                                   provider_request_id=header_id)
        if raw.status_code != 200:
            raise ValueError("NVIDIA returned an unexpected completion HTTP status")
        self.response_metadata["response_status"] = "completed"
        accepted(polling_id, header_id)
        try:
            response = raw.parse() if callable(getattr(raw, "parse", None)) else raw.json()
        except (ValueError, ValidationError):
            raise _InvalidReviewResponse("NVIDIA completion body is not valid JSON") from None
        self.response_metadata.update(_response_metadata(response))
        # Usage and safe diagnostics are retained even if output validation fails.
        self.response_usage = extract_usage(response)
        outcome = self.outcome(response, self.schema)
        return replace(outcome, provider_response_id=polling_id, provider_request_id=header_id)

def _poll_request_id(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return None
    return str(parsed) if str(parsed) == value.lower() else None
