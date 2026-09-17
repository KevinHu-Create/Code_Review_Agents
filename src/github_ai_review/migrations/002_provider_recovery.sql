-- Local invocation identity is independent of the provider recovery keys.
ALTER TABLE side_effects ADD COLUMN operation_key TEXT;
UPDATE side_effects SET operation_key = reference_key;
ALTER TABLE side_effects ALTER COLUMN operation_key SET NOT NULL;
ALTER TABLE side_effects DROP CONSTRAINT side_effects_provider_idempotency_key_key;
ALTER TABLE side_effects DROP CONSTRAINT side_effects_provider_reference_key_key;
ALTER TABLE side_effects DROP CONSTRAINT side_effects_provider_business_key_key;
ALTER TABLE side_effects ADD CONSTRAINT side_effects_invocation_key
    UNIQUE (provider, operation, thread_id, operation_key);
ALTER TABLE side_effects ADD COLUMN business_fields JSONB NOT NULL DEFAULT '{}';
ALTER TABLE side_effects ADD COLUMN dispatch_count INTEGER NOT NULL DEFAULT 0;
-- Existing records may already have reached the provider, even when pending.
UPDATE side_effects SET dispatch_count = 1;
ALTER TABLE side_effects ADD COLUMN retry_action TEXT NOT NULL DEFAULT 'reconcile'
    CHECK (retry_action IN ('reconcile', 'resubmit'));

CREATE TABLE side_effect_attempts (
    attempt_id TEXT PRIMARY KEY,
    effect_id TEXT NOT NULL REFERENCES side_effects(effect_id),
    run_id TEXT NOT NULL,
    task_id TEXT,
    action TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'started',
    client_request_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    reference_key TEXT NOT NULL,
    provider_response_id TEXT,
    provider_request_id TEXT,
    possible_duplicate BOOLEAN NOT NULL DEFAULT FALSE,
    recovery_path JSONB NOT NULL DEFAULT '[]',
    error JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX side_effect_attempts_effect_idx
    ON side_effect_attempts(effect_id, created_at);
