-- Schema/search_path is set by CheckpointStore. All objects are project-local.
CREATE TABLE checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    run_id TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    superstep BIGINT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('in_progress', 'completed')),
    next_nodes JSONB NOT NULL,
    task_ids JSONB NOT NULL,
    metadata JSONB NOT NULL,
    channel_versions JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id),
    UNIQUE (thread_id, checkpoint_ns, request_digest, superstep)
);

CREATE INDEX checkpoints_recovery_idx
ON checkpoints(thread_id, checkpoint_ns, request_digest, superstep DESC);

CREATE TABLE checkpoint_blobs (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL,
    channel TEXT NOT NULL,
    version TEXT NOT NULL,
    type TEXT NOT NULL,
    blob BYTEA NOT NULL,
    run_id TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    superstep BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);

CREATE TABLE checkpoint_writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    task_id TEXT NOT NULL,
    task_path TEXT NOT NULL,
    idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    type TEXT NOT NULL,
    blob BYTEA NOT NULL,
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx),
    FOREIGN KEY (thread_id, checkpoint_ns, checkpoint_id)
        REFERENCES checkpoints(thread_id, checkpoint_ns, checkpoint_id)
);

CREATE INDEX checkpoint_writes_recovery_idx
ON checkpoint_writes(thread_id, checkpoint_ns, request_digest, channel, task_id, updated_at DESC)
WHERE status = 'success';

CREATE TABLE side_effects (
    effect_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    operation TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    reference_key TEXT NOT NULL,
    business_key TEXT NOT NULL,
    frozen_request JSONB NOT NULL,
    request_digest TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'provider_accepted', 'succeeded', 'unknown')),
    provider_response_id TEXT,
    provider_request_id TEXT,
    response_blob BYTEA,
    error JSONB,
    thread_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    task_id TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    UNIQUE (provider, idempotency_key),
    UNIQUE (provider, reference_key),
    UNIQUE (provider, business_key)
);
