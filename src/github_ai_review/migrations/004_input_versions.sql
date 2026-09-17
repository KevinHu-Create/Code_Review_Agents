-- Controller-owned input/task revisions. The checkpoint trio remains the
-- superstep journal; these tables hold independently recoverable node inputs.
CREATE TABLE review_workflows (
    thread_id TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    generation BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (thread_id, request_digest)
);
CREATE TABLE review_task_heads (
    thread_id TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('source', 'call')),
    revision BIGINT NOT NULL,
    input_digest TEXT NOT NULL,
    dependencies JSONB NOT NULL,
    descriptor_digest TEXT NOT NULL,
    PRIMARY KEY (thread_id, request_digest, task_id)
);
CREATE TABLE review_task_versions (
    thread_id TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    task_id TEXT NOT NULL,
    revision BIGINT NOT NULL,
    generation BIGINT NOT NULL,
    input_blob BYTEA,
    result_blob BYTEA,
    result_digest TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'superseded')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (thread_id, request_digest, task_id, revision),
    FOREIGN KEY (thread_id, request_digest, task_id)
        REFERENCES review_task_heads (thread_id, request_digest, task_id)
);
-- Verified adoption of a pre-versioning invocation, without rewriting its
-- original provider keys/body or losing its reconciliation history.
CREATE TABLE side_effect_invocations (
    provider TEXT NOT NULL,
    operation TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    effect_id TEXT NOT NULL REFERENCES side_effects(effect_id),
    request_digest TEXT NOT NULL,
    PRIMARY KEY (provider, operation, thread_id, operation_key)
);
