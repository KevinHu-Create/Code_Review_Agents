# Architecture

This project is the GitHub REST analogue of the TD Tech Gerrit analytics pipeline.

## Current Scope

- Query merged/open/closed GitHub pull requests through REST.
- Normalize PR metadata.
- Fetch changed files and patch text.
- Enrich PRs with file and line statistics.
- Process a single user or all discovered users across month windows.
- Export deterministic CSV reports.
- Generate dry-run markdown context packages.
- Generate an LLM-backed review report for one user and one time window.
- Export per-run trace metrics for latency, token, cost, retry, timeout, and
  review coverage.

## Out of Scope

- Automated review comments on GitHub.
- Final human resource decisions.
- GraphQL provider.
- Gerrit provider.
- Local git blame or ownership inference.

## Layering

```text
main.py
  Parses args, configures logging, builds the service, and calls the graph.

config.py
  Owns argparse and safe config logging.

graph.py
  Top-level route-only graph. Chooses single-PR context generation or
  contribution analysis based on CLI args. The review route still delegates
  business logic to nodes.

nodes.py
  Executable business nodes. Owns single-PR context generation and
  user/month contribution processing. Also owns the one-user LLM review
  workflow:
    ReviewPlanNode
    PRReviewNode
    Full chunk plan (no pre-scoring)
    ChunkReviewNode
    PRAggregationNode
    UserWindowAggregationNode

state.py
  Canonical review-state namespaces and `merge_state`. Graph orchestration
  keeps node outputs as state patches under `input`, `context`, `plan`,
  `artifacts`, `execution`, `report`, and `outputs`.

tracing.py
  Thread-safe run trace and metrics recorder. Captures node, GitHub, and LLM
  events, then exports a deterministic `*_run_trace.json` file next to review
  artifacts.

openai_client.py
  Thin wrapper around OpenAI Responses API structured JSON outputs. Records
  LLM latency, token usage, and optional estimated cost when a trace is
  attached.

prompts/ and review_schemas.py
  Prompt loader and strict JSON schemas for active review LLM nodes:
  chunk review, PR aggregation, and user-window aggregation. Agent prompts
  live as markdown resources under `src/github_ai_review/prompts/`.

review_policy.py
  Deterministic consistency rules for risk, findings, and recommendation.
  This prevents valid JSON with invalid review semantics, such as high-risk
  changes marked as approve.

thread_pool.py
  Bounded thread-pool fan-out helper. Owns submit/wait orchestration,
  controller-level retry, error classification, failed-task envelopes,
  early abort, and failure-threshold summaries used by user and PR fan-out
  layers.

persistence.py
  PostgreSQL checkpoint saver and provider side-effect ledger. Owns frozen request
  canonicalization/digests, stable thread vs. per-attempt run identity,
  superstep channel blobs, in-flight task writes, and recovery lookups.
  Uses psycopg 3 pooled connections and versioned migrations from migrations/.

side_effects.py
  Provider capability contract and recovery executor. Runs resource retrieval,
  then idempotency/reference/business provider strategies. Returns retryable
  failures to the controller when output cannot be recovered; never schedules
  retries or sleeps inside a worker. OpenAI's concrete adapter lives in
  openai_client.py; other providers require concrete query implementations.

workflow_utils.py
  Pure helpers for query params, month windows, summaries, bot detection,
  and deterministic output paths.

github_service.py
  Owns GitHub REST search, PR file retrieval, normalization, and enrichment.
  Records GitHub operation latency when a trace is attached.

workflows.py
  Thin compatibility wrappers around nodes.py and workflow_utils.py.

context_builder.py
  Converts one PR plus file patches into a dry-run markdown context package.

exporters.py
  Atomic CSV and markdown writes.
```

## AI Review Flow

The AI layer consumes normalized changes, file summaries, bounded repository
context, and patch chunks. It does not load the whole repository into the LLM
context.

```text
ReviewPlanNode
  -> searches PRs for one owner/window
  -> fans out deterministic PR planning per candidate
  -> fetches changed files and builds deterministic PR priority summaries
  -> keeps every fetched candidate PR for full review

PRReviewNode
  -> fetches changed files for one PR
  -> builds hunk/subchunk review chunks

Full chunk plan
  -> keeps every generated chunk in generation order, without scoring or ranking
  -> records selected chunk IDs, counts and input/chunking contracts

ChunkReviewNode
  -> reviews one generated patch chunk
  -> carries no sibling-chunk ranking or preliminary chunk weight

PRAggregationNode
  -> aggregates chunk reviews into one PR-level review
  -> uses actual findings and coverage/failure metadata, not chunk weights

UserWindowAggregationNode
  -> aggregates multiple PR-level reviews into one user/window report
```

After both aggregation nodes, `review_policy.py` normalizes recommendations.
The final user-window recommendation is at least as strict as the strictest
PR-level recommendation.

## Thread-Pool Fan-Out

The review path uses bounded thread-pool fan-out at three layers:

```text
UserLLMReviewBatchNode
  -> user-level fan-out for --review --all-users

UserLLMReviewNode
  -> PR deterministic planning fan-out
  -> candidate PR review fan-out
```

Each `Future` represents one attempt, not a whole retry loop. The main thread
keeps `pending`, `running`, `retry_wait`, and final task states, then schedules
retry/backoff when a failed attempt is retryable. Controller deadlines create
synthetic `controller_timeout` attempt envelopes when a submitted attempt does
not return in time. Retried attempts race with timed-out attempts; the first
valid success finalizes the task, and later/abandoned attempts are excluded from
business artifacts. If final failures exceed the configured threshold, pending
and retry-wait tasks are aborted, running attempts are abandoned, and the
controller does not wait for late results. Final envelopes include task id,
attempts, metadata, error type, retryability, and status code when available.
Fan-in stages pass successful results forward and preserve failed or aborted
tasks as coverage gaps in JSON and markdown.

`ChunkReviewNode` calls use the same controller/fail-envelope path as PR
fan-out. They remain serial by default (`--chunk-review-workers 1`) but can be
boundedly parallelized without changing persistence or recovery semantics.

## Checkpoint Persistence

The stable `thread_id` represents a repo/owner/window workflow. Every process
attempt gets a unique `run_id`. A frozen workflow request digest gates recovery
so configuration changes cannot accidentally consume incompatible global
state.

The PostgreSQL database is selected with `CHECKPOINT_DATABASE_URL` or
`--checkpoint-database-url`, independently of report output paths. The default
schema is `github_ai_review`; `checkpoint_migrations` tracks applied SQL
versions. Metadata, channel-version maps and frozen requests use JSONB;
serialized channel values, task envelopes and results use BYTEA. Timestamps
use TIMESTAMPTZ. Connections are returned after each short transaction, and
the user review closes its pool on success or exception.

Superstep allocation uses a transaction advisory lock scoped to schema,
thread, namespace and workflow digest. Completion uses a row lock and verifies
the original run/digest. Side-effect reservation locks the local invocation
identity, including keys with no existing row, before checking unique constraints
and row-locking matching records. Provider recovery keys are not local dedup
locks. Unrelated identities can
write concurrently. Checkpoint/blob writes commit atomically; final success
cannot be downgraded by a late task/provider failure. These database locks do
not confer exclusive ownership of an entire workflow or provider request.

```text
checkpoints
  recovery metadata, parent/superstep, next nodes, task ids,
  channel_versions, run_id, thread_id

checkpoint_blobs
  immutable global channel values at committed/in-progress supersteps

checkpoint_writes
  accepted success/failure envelopes inside an in-progress fan-out step
```

The controller writes envelopes synchronously as tasks finalize; workers do
not mutate global orchestration state. On restart, only success envelopes with
matching task input digests are accepted. Failed/aborted/missing tasks are
resubmitted. Child chunk failures keep their PR recoverable rather than
incorrectly turning a partial PR result into a terminal success.

Checkpoint format 3 adds a descriptor checksum and checksums for new worker
writes. `load_latest` reads a repeatable-read snapshot and strictly validates
metadata, referenced blob identity/type, SHA-256 and JSON; it never fills a
missing channel with a default. A trusted descriptor with damaged blobs can
fall back along its parent chain to a completed, same-workflow checkpoint.
Every skipped transition needs an explicit safe replay contract, and all
declared frozen input channel digests must match the selected ancestor.
Unknown or non-replayable steps, missing parents, incompatible branches,
untrusted descriptors and exhausted ancestry fail closed. Legacy descriptors
remain readable when intact but cannot authorize or serve as fallback targets.

`ReplayPolicy` is a controller declaration, not a guess based on whether a
payload contains a timestamp. Freeze and hash business time/input channels when
replay is safe; otherwise leave the default blocked policy. The review workflow
declares frozen-input PR review, aggregation and repeatable file export safe.
Migration-004 controllers additionally replay context/planning through the
independent frozen-source registry, whose missing-input recovery enforces an
explicit business revision if content changes. Legacy live-read transitions
remain blocked. Untrusted checkpoint metadata is never bypassed by this policy.

After rollback the next checkpoint's parent is the validated recovery target,
while checksum-protected `recovery_write_sources` retain access to accepted writes on the
skipped branch, even after another restart. Write recovery traverses only this
ancestry/retained history and verifies envelope checksums/identity/input digests.
Side-effect ledgers are not rewound: frozen requests, provider keys, accepted
response ids and completed results survive computational rollback. Trace/state
diagnostics expose requested/restored ids and reasons; advancing a recovered
run rejects a changed checkpoint head and input generation. Shared reader leases
protect compaction; they do not grant exclusive controller ownership.

### Input revision controller

`task_versions.py` owns source recovery and durable call preparation.
`review_workflows` holds a monotonic generation. `review_task_heads` holds
checksum-protected current task/source revision, digest and dependency metadata;
`review_task_versions` holds frozen node inputs and verified call results.
Context/search/files are independent durable inputs, so loss of one global
checkpoint blob does not force a live GitHub read. Empty snapshots are valid.

Missing source bytes first use a verified checkpoint replica, then an allowed
refetch. The trusted old digest decides between in-place repair and a new source
revision. A workflow advisory lock plus expected-generation/revision check makes
concurrent refresh single-winner. One SQL transaction updates the source head,
supersedes dependent calls and publishes a new-generation recovery checkpoint
with pending task IDs. That checkpoint blocks business rollback to the old
generation. The root controller restores and rebuilds only from authoritative
sources/results. No provider input is reconstructed as part of source repair.

Call identity uses persisted task revision + call site + explicit operation
version, namespaced by thread and workflow contract, not request-body digest.
Call preparation commits the full node request before binding it via ContextVar
and invoking the provider. Unchanged dependencies reject payload drift; changed
source versions or controller-supplied upstream evidence allocate a new revision.
Aggregation strips attempt-specific diagnostics from LLM evidence while retaining
them in traces/failure envelopes. Full-input equality permits verified result
rebinding; matching a chunk patch alone does not. Exact-body legacy invocation
adoption preserves the original provider request, keys and recovery journal.

Generation checks occur in the same transactions as checkpoint/writes/result
publication. Local output writes also serialize briefly with generation changes.
Provider network operations remain outside transactions; external completion
after supersession may still exist in the independent side-effect ledger.

### Version collection

Collection currently uses the conservative full-workflow frontier: a completed
export, no failed PR/chunk/planning branches, valid current inputs/results, and
no live reader leases. A higher superstep alone is not proof of coverage.
The controller creates an independent, parentless checkpoint anchor, removes
old recovery/write references, then deletes scoped old checkpoints/writes,
unreferenced blobs and superseded task payloads in the same transaction. Reused
results already live in the new checkpoint/task record. Monotonic task heads
remain as small identity/digest metadata. Provider journals are excluded from GC.

Session reader locks release on process death; they use dedicated autocommit
connections beyond the transaction pool. Partial workflows retain history until
coverage completes (no abandonment TTL). This is not exclusive controller
leadership, a provider-side snapshot of GitHub pagination, or exactly-once HTTP.

The `side_effects` ledger is addressed by `(provider, operation, thread_id,
operation_key)`. Its SHA-256 digest verifies the frozen request body. Provider
keys are NOT alternative local lookup indexes. Reference mappings, structured
business query fields, provider IDs and per-attempt diagnostic IDs support
external reconciliation. Adapters validate result identity and uniqueness.

Recovery uses an available resource ID, then provider idempotency replay,
reference lookup and business lookup, skipping unsupported capabilities. A
completed result is stored and returned. Pending operations produce a retryable
envelope requesting reconciliation. Without retrievable content (including
status-only or diagnostic-only providers), the worker persists a resubmit
directive and returns a retryable envelope. The controller's next scheduled
attempt resends the persisted body, with possible duplicate execution explicitly
recorded. There is no create call hidden in a lookup exception handler.

Fresh execution uses a new idempotency key; native replay uses the existing one.
`side_effect_attempts` retains previous keys, resource/request IDs, recovery
paths and duplicate-risk flags, including dispatch intent before network I/O.
A dedicated autocommit session advisory lock prevents simultaneous local
execution of one effect and releases on crash. There is no DB transaction held
across provider calls. This does not guarantee external exactly-once execution.

The same controller retry budget/backoff handles ordinary transient errors,
provider recovery errors, and user-window aggregation. Budget exhaustion does
not erase retryability; subsequent workflow resume can retry the task while
completed sibling writes remain reusable. OpenAI SDK retries are disabled.
OpenAI only enables stored response-ID retrieval and diagnostic request IDs;
diagnostic IDs do not imply automatic status queries or result retrieval.

## Review State

The review workflow uses state patches at orchestration boundaries. A node or
fan-in stage returns a small patch, and the graph merges it into the global
state:

```text
input      CLI/query metadata and normalized report metadata
context    bounded repository context such as README excerpt and repo tree
plan       public review plan, ranked PR summaries, selected PR metadata
artifacts  successful business artifacts such as PR reviews or user results
execution  thread-pool summaries, failed envelopes, coverage gaps
report     final user-window report
outputs    deterministic output file paths
```

Worker envelopes remain execution records. Fan-in unwraps successful envelopes
into `artifacts` and writes failures/timeouts/aborts into `execution`; the next
business node consumes artifacts, not raw thread-pool envelopes.

## Run Trace Metrics

Each review run writes a separate trace JSON file with the same deterministic
base name as the markdown and review JSON artifacts:

```text
github_<repo>_<owner>_<after>_to_<before>_ai_review_run_trace.json
github_<repo>_all_users_<after>_to_<before>_ai_review_batch_run_trace.json
```

The trace has two levels:

```text
metrics
  Business-facing dashboard counters:
    total_prs, reviewed_prs, failed_prs
    planned_chunks, reviewed_chunks, omitted_chunks
    retry_count, timeout_count, success_rate
    total_latency_ms, github_latency_ms, llm_latency_ms
    total_tokens, input_tokens, output_tokens, estimated_cost_usd

events
  Log-like records for node/github/llm operations:
    timestamp, category, name, status, latency_ms, metadata, usage, error
```

Token cost is intentionally configurable instead of hard-coded. Set
`OPENAI_INPUT_COST_PER_1M` and `OPENAI_OUTPUT_COST_PER_1M`, or use the matching
CLI flags, to make `estimated_cost_usd` non-zero.
