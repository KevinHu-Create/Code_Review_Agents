"""OpenAI client wrapper for structured review outputs."""

from __future__ import annotations

import json
from typing import Any

from openai import OpenAI


class OpenAIReviewClient:
    """Thin wrapper around the Responses API for structured JSON outputs."""

    def __init__(self, api_key: str | None, model: str) -> None:
        if not api_key:
            raise ValueError("OPENAI_API_KEY is required when --review is enabled")
        self.client = OpenAI(api_key=api_key)
        self.model = model

    def complete_json(
        self,
        *,
        name: str,
        schema: dict[str, Any],
        instructions: str,
        payload: dict[str, Any],
        max_output_tokens: int = 2000,
    ) -> dict[str, Any]:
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
        return json.loads(response.output_text)
