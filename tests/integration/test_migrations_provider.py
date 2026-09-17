import json
from importlib.resources import files
from types import SimpleNamespace

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from github_ai_review.openai_client import OpenAIReviewClient, _operation_identity
from github_ai_review.persistence import (
    CheckpointStore,
    FrozenRequestMismatch,
    SideEffectStore,
    canonical_json,
    request_digest,
)


@pytest.mark.parametrize("corrupted", [False, True])
def test_v1_provider_records_upgrade_without_losing_results(
    postgres_url, postgres_schema, corrupted
):
    arguments = dict(
        name="chunk_review",
        schema={"type": "object"},
        instructions="review",
        payload={"chunk": {"chunk_id": "chunk-3"}},
        max_output_tokens=100,
    )
    semantic = {
        "model": "test-model",
        "instructions": arguments["instructions"],
        "input": arguments["payload"],
        "text": {
            "format": {
                "type": "json_schema",
                "name": arguments["name"],
                "schema": arguments["schema"],
                "strict": True,
            }
        },
        "max_output_tokens": 100,
        "store": True,
    }
    reference = "thread:" + _operation_identity(
        name=arguments["name"],
        model="test-model",
        instructions=arguments["instructions"],
        schema=arguments["schema"],
        payload=arguments["payload"],
    )
    digest = "corrupted" if corrupted else request_digest(semantic)
    with psycopg.connect(postgres_url) as connection:
        connection.execute(
            sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(postgres_schema))
        )
        connection.execute(
            sql.SQL("SET search_path TO {}, pg_catalog").format(
                sql.Identifier(postgres_schema)
            )
        )
        connection.execute(
            files("github_ai_review")
            .joinpath("migrations/001_postgres.sql")
            .read_text(),
            prepare=False,
        )
        connection.execute(
            "CREATE TABLE checkpoint_migrations (version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT now())"
        )
        connection.execute("INSERT INTO checkpoint_migrations (version) VALUES (1)")
        connection.execute(
            """INSERT INTO side_effects (
            effect_id, provider, operation, idempotency_key, reference_key, business_key,
            frozen_request, request_digest, status, provider_response_id, response_blob,
            thread_id, run_id, task_id, created_at, updated_at)
            VALUES ('legacy', 'openai', 'responses.create', 'old-key', %s, 'old-business-hash',
                    %s, %s, 'succeeded', 'resp-legacy', %s, 'thread', 'old-run', 'chunk-3', now(), now())""",
            (
                reference,
                Jsonb(semantic),
                digest,
                json.dumps({"review": "legacy-result"}).encode(),
            ),
        )

    if corrupted:
        with pytest.raises(FrozenRequestMismatch):
            CheckpointStore(postgres_url, schema=postgres_schema)
        with psycopg.connect(postgres_url) as connection:
            versions = connection.execute(
                sql.SQL("SELECT version FROM {}.checkpoint_migrations").format(
                    sql.Identifier(postgres_schema)
                )
            ).fetchall()
        assert versions == [(1,)]
        return

    with CheckpointStore(postgres_url, schema=postgres_schema) as store:
        ledger = SideEffectStore(store)
        restored = ledger.load("legacy")
        expected_body = {
            **semantic,
            "input": canonical_json(semantic["input"]),
            "metadata": {
                "client_reference": request_digest(reference)[:48],
                "request_digest": digest[:48],
            },
        }
        assert restored.frozen_request == expected_body
        assert restored.request_digest == request_digest(expected_body)
        assert restored.provider_response_id == "resp-legacy"
        assert restored.reference_key == expected_body["metadata"]["client_reference"]
        client = OpenAIReviewClient(
            "sk-test",
            "test-model",
            side_effect_store=ledger,
            thread_id="thread",
            run_id="new-run",
        )
        client.client = SimpleNamespace()  # any accidental provider call fails
        assert client.complete_json(**arguments) == {"review": "legacy-result"}
        with store._connect() as connection:
            assert (
                connection.execute("SELECT count(*) AS n FROM side_effects").fetchone()[
                    "n"
                ]
                == 1
            )
