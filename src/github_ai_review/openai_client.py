"""OpenAI client wrapper for structured review outputs."""

from __future__ import annotations

import json
import time
from typing import Any

from openai import OpenAI

from github_ai_review.tracing import ReviewRunTrace, extract_usage


class OpenAIReviewClient:
    """Thin wrapper around the Responses API for structured JSON outputs."""

    def __init__(
        self,
        api_key: str | None,
        model: str,
        *,
        trace: ReviewRunTrace | None = None,
        input_cost_per_1m: float = 0.0,
        output_cost_per_1m: float = 0.0,
    ) -> None:
        if not api_key:
            raise ValueError("OPENAI_API_KEY is required when --review is enabled")
        self.api_key = api_key
        self.client = OpenAI(api_key=api_key)
        self.model = model
        self.trace = trace
        self.input_cost_per_1m = input_cost_per_1m
        self.output_cost_per_1m = output_cost_per_1m

    def set_trace(self, trace: ReviewRunTrace | None) -> None:
        self.trace = trace

    def clone_with_trace(self, trace: ReviewRunTrace | None) -> "OpenAIReviewClient":
        return OpenAIReviewClient(
            api_key=self.api_key,
            model=self.model,
            trace=trace,
            input_cost_per_1m=self.input_cost_per_1m,
            output_cost_per_1m=self.output_cost_per_1m,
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
            self._record_llm_event(name=name, status="success", started=started, usage=usage)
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

    def _record_llm_event(
        self,
        *,
        name: str,
        status: str,
        started: float,
        usage: dict[str, int],
        error: dict[str, Any] | None = None,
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
            metadata={"model": self.model},
            usage=usage,
            estimated_cost_usd=estimated_cost,
            error=error,
        )
