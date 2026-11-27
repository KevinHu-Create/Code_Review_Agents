# github-ai-review-pipeline

Standalone GitHub REST based framework for change analytics and AI code review.

This project is intentionally separate from `tdtech-gerrit-analytics-pipeline`, but it follows the same workflow shape:

```text
CLI config
  -> GitHub REST service
  -> GitHubAIReviewGraph.run()
  -> workflow nodes:
       SinglePRContextNode
       ContributionAnalysisNode
       ReviewPlanNode
       PRReviewNode
       Full chunk plan (no pre-scoring)
       ChunkReviewNode
       PRAggregationNode
       UserWindowAggregationNode
  -> workflow utilities:
       query params
       month windows
       summaries
       output paths
  -> markdown agent prompts:
       src/github_ai_review/prompts/*.md
  -> CSV, markdown, JSON, and run-trace exports
```

The baseline data path generates reliable CSV reports and dry-run context packages. The AI review path can also run a narrow one-user/time-window report through OpenAI Responses, NVIDIA-hosted Kimi K3, or official DeepSeek V4.1 Flash, with validated JSON output and a separate metrics trace.

The [latest retained evaluation](reports/latest/README.md) includes the original
four-month experiment artifacts, readable window reports, and provisional reviews.
March–May completed; June is partial, and official independent scoring remains
pending. Earlier generated reports are archived locally outside this repository.

## Install

```bash
cd github-ai-review-pipeline
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

For direct source-tree execution without installing:

```bash
PYTHONPATH=src python -m github_ai_review.main --help
```

Set `GITHUB_TOKEN` for private repos or higher rate limits:

```bash
export GITHUB_TOKEN="..."
```

Public repositories can be queried without a token, but rate limits are lower.

The default demo repository is `scrapy/scrapy`. Override it with `--repo` or `GITHUB_REPO`:

```bash
export GITHUB_REPO="python-poetry/poetry"
```

## Single PR Context

```bash
python -m github_ai_review.main \
  --repo psf/requests \
  --pr 7560 \
  --dry-run \
  --output-dir reports
```

Output:

```text
reports/contexts/psf_requests_pr_7560_context.md
```

## Single User by Month

```bash
python -m github_ai_review.main \
  --owner some-github-login \
  --month 2026-06 \
  --status merged \
  --output-dir reports
```

## All Users by Month

```bash
python -m github_ai_review.main \
  --month 2026-06 \
  --all-users \
  --status merged \
  --output-dir reports
```

This discovers PR authors in the period, then runs the same `process_single_user()` workflow per author.
Bot accounts are excluded from discovery by default. Use `--include-bots` if dependency or automation PRs should be included.

## AI Review For One User

Set `OPENAI_API_KEY` in `.env`, then run one narrow user/time-window report:

```bash
PYTHONPATH=src python -m github_ai_review.main \
  --review \
  --owner AdrianAtZyte \
  --after 2026-06-01 \
  --before 2026-06-08 \
  --user-review-workers 0 \
  --pr-review-workers 0 \
  --chunk-review-workers 0 \
  --max-review-retries 2 \
  --max-failed-review-tasks 2 \
  --review-attempt-timeout-seconds 120 \
  --max-chunk-chars 8000 \
  --output-dir reports
```

Checkpointing is enabled by default and uses PostgreSQL. Set
`CHECKPOINT_DATABASE_URL` in `.env` (see `.env.example`), or pass
`--checkpoint-database-url`. The database must already exist; schema and
versioned table migrations are created automatically on first review.
`--checkpoint-schema` defaults to `github_ai_review`, and
`--checkpoint-pool-size` bounds each user review's transactional connection pool
(default 8); active reader/effect guards also use dedicated session connections.
Connection strings are redacted in configuration logs and never exported
in review state.

The local workspace is connected to the existing Docker container
`multi-agentproject-postgres-1` (PostgreSQL 17) through `127.0.0.1:5432`, using
the dedicated `github_ai_review` database and schema. Its Compose file is
`/Users/kevinhu/Desktop/Multi-Agent Project/compose.yaml`. Credentials are
configured only in the ignored `.env`. The other project's `job_workflows`
database is independent.

A rerun of the same repo/owner/window resumes the stable thread and gives the
new attempt a fresh `run_id`. Use `--no-resume` to bypass earlier global
checkpoints and worker envelopes while recording the new run. Independently
frozen source/call inputs and the provider ledger remain authoritative; this
flag does not request a new business revision or a fresh external execution.
`--no-checkpoint` disables both checkpoint
and provider side-effect persistence. SQLite files and `--checkpoint-db` are
no longer used; existing SQLite files are not imported or deleted.

The review path runs:

```text
GitHub PR search
  -> ReviewPlanNode: fan-out deterministic PR planning for priority ranking
  -> fan-out PRReviewNode per candidate PR
       -> fetch PR files and patches
       -> build a complete chunk plan in generation order (no pre-scoring)
       -> ChunkReviewNode: review every generated patch chunk
       -> PRAggregationNode: aggregate chunks into one PR review
  -> UserWindowAggregationNode: aggregate PR reviews into one user/window report
  -> markdown + JSON + run trace exports
```

Default review model:

```text
gpt-4o
```

Override with `--review-model` or `REVIEW_MODEL` (`OPENAI_MODEL` remains an
OpenAI-only fallback).

### DeepSeek V4.1 Flash (current local eval profile)

Use the official model ID `deepseek-flash` at `https://api.deepseek.com`.
The local ignored `.env.deepseek` file holds `DEEPSEEK_API_KEY`; never paste a
real key into tracked files or chat. Keep `LLM_API_KEY=` blank in this overlay
to avoid inheriting a generic key from the base `.env`. Shell variables still
take precedence. GitHub/PostgreSQL settings continue to come from `.env`.

The profile enables thinking explicitly with `LLM_REASONING_EFFORT=high` and
`LLM_MAX_OUTPUT_TOKENS=393216` (the provider's documented hard maximum, reasoning
plus final answer; not a target output length). The local profile removes the
lower project generation budget, uses a 1800-second network safety timeout and
disables the controller's whole-review deadline (`REVIEW_ATTEMPT_TIMEOUT_SECONDS=0`).
DeepSeek requests use the official `/beta/chat/completions` endpoint and a
`strict: true` `submit_review` function for final output, plus full local schema
validation. Plain-text/JSON content is not a fallback. Automatic tool selection
preserves thinking mode; the prompt requires a standalone final submission.
Source-enabled rounds register this alongside three strict read-only tools.
The endpoint and output contract are versioned in checkpoint identities. See the
[official model mapping](https://api-docs.deepseek.com/) and
[request contract](https://api-docs.deepseek.com/api/create-chat-completion/).

```bash
# Production CLI: select this overlay explicitly.
PYTHONPATH=src python -m github_ai_review.main --env-file .env.deepseek --help
# Development evaluator: this is also its current default overlay.
python evals/run.py evaluate business plan --window dev-mar \
  --env-file .env.deepseek --output-dir reports/business/deepseek-v41-flash-dev-mar
```

No NVIDIA quota is inherited: the current local profile uses a shared HTTP
concurrency ceiling of `10` and RPM `0` (unset), while shared error cooldown/backoff remains active. Configure RPM only from the
actual DeepSeek account quota. SDK retries stay disabled; controller retries
reuse the exact frozen wire body. The adapter claims no idempotency replay,
reference/business search or result retrieval contract. Completion IDs are
diagnostic only, never NVIDIA polling IDs. Local successes replay; uncertain
remote outcomes return to the controller for resubmission with duplicate-risk
tracking. Provider/model/settings participate in persisted call identity, so
DeepSeek never reuses Kimi responses as its own results. Start a new eval output
directory after switching providers. Price defaults remain unconfigured (`0`
does not mean free). The NVIDIA overlay is preserved for explicit switching.

For a frozen-window source-tool trial, add `--with-tools` to the business `run`
command. Chunk and PR review can retrieve small, version-pinned snippets; the
window aggregator continues to consume PR reports. Completed model rounds and
delivered evidence persist in PostgreSQL. There is no total model/tool-call
budget. See [tool contracts](docs/REVIEW_TOOLS.md). Length-limit responses are
non-retryable under the unchanged request; they require a new versioned input
or generation setting, not blind resubmission.

### NVIDIA-hosted Kimi K3

The NVIDIA hosted model ID is `moonshotai/kimi-k3`, using Chat Completions at
`https://integrate.api.nvidia.com/v1`. No local model deployment is required.
Put the following in the ignored `.env.nvidia` file; paste the key locally, not
into source code, chat, command history, or Git:

```dotenv
NVIDIA_API_KEY=
LLM_PROVIDER=nvidia
LLM_BASE_URL=https://integrate.api.nvidia.com/v1
REVIEW_MODEL=moonshotai/kimi-k3
LLM_REASONING_EFFORT=high
LLM_MAX_OUTPUT_TOKENS=16384
LLM_TIMEOUT_SECONDS=300
LLM_MAX_CONCURRENCY=0
LLM_REQUESTS_PER_MINUTE=40
LLM_BACKOFF_BASE_SECONDS=2
LLM_BACKOFF_MAX_SECONDS=60
REVIEW_ATTEMPT_TIMEOUT_SECONDS=360
```

Add `--env-file .env.nvidia` to a normal production review command. Configuration
precedence is CLI options, existing shell variables, the explicit environment
file, then the base `.env` (which can retain GitHub/PostgreSQL settings). A check
that prints CLI help without sending requests:

```bash
PYTHONPATH=src python -m github_ai_review.main --env-file .env.nvidia --help
```

The generation budget is an explicit project setting, not the provider's
maximum. NVIDIA documents `max_tokens` up to 65536 and reasoning effort
`low`, `high`, or `max`. Increase the budget if output is truncated; record any
change as a new experiment. Transport and controller timeouts are configurable,
not a guarantee of provider latency.

All review workers share a provider/account/endpoint HTTP admission gate within
one process (including cloned clients, different models, retries, and polling
GETs). The NVIDIA overlay uses this account's user-supplied **40 RPM** quota,
not a claimed universal provider limit: one start per 1.5 seconds when healthy,
without waiting for earlier requests to finish. There is no additional default
HTTP concurrency cap (`0` = uncapped), nor a default user/PR/chunk worker cap.
Generic configurations have no guessed RPM ceiling (`0` = quota unset); set
the account's actual quota explicitly. Starts are evenly paced without accumulated
burst credits. A 429 reduces the configured request rate (and concurrency if an
explicit positive ceiling was supplied), and extends a shared cooldown;
fresh work cannot bypass it. `Retry-After` seconds/HTTP-date, `retry-after-ms`,
and supported exhausted-quota reset hints are respected. Otherwise exponential
backoff with jitter applies, capped at 60 seconds; server hints are not capped.
After ten successful requests dispatched under the current throttle generation,
limits gradually recover toward the configured ceilings. Already-sent requests
cannot be recalled. SDK retries remain disabled; the controller still owns the
retry budget and frozen-request recovery rules. A 429 alone is not treated as
proof that no external operation ran.

Admission waiting is excluded from controller attempt deadlines, including
nested PR/chunk fan-outs. The SDK network timeout still applies after dispatch.
Abandoned queued attempts are cancelled before sending. Local result replay
does not enter the gate. Gate state is process-local and resets on restart:
multiple independent processes using the same credential need a shared external
quota coordinator (or must divide their rate budgets); this is not distributed
rate limiting, TPM accounting, or a guarantee of zero 429s.

`provider_http` structured log/trace events record operation, local attempt and
provider request IDs, HTTP status, allowlisted response headers (including rate
limits), safe error code/type, request digest/JSON byte size, queue waiting,
network latency, and the admission/backoff decision. Missing headers remain
missing rather than inferred. No Authorization/Cookie headers, raw error bodies,
prompt text, or reasoning text are logged. Terminal error envelopes and the
PostgreSQL side-effect attempt ledger retain the same diagnostics, including
failed polls; successful wire metadata is in each attempt's `recovery_path`.
Trace aggregates separate actual HTTP calls/429s/latency/waiting from logical
LLM calls, so local replay and reconciliation do not inflate the HTTP count.
Use `LLM_MAX_CONCURRENCY` / `LLM_REQUESTS_PER_MINUTE` (or their CLI flags) to tune
admission; keep independent experiment manifests when changing configuration.

The hosted request reference does not document `response_format`; this adapter
therefore supplies the output schema in the prompt and validates the final JSON
locally before accepting a result. It does not claim provider-enforced strict
JSON Schema. The NVIDIA protocol and recovery capabilities are kept separate
from OpenAI Responses; there is no assumed key-based lookup or idempotency
contract. See the [hosted request contract](https://docs.api.nvidia.com/nim/reference/moonshotai-kimi-k3-infer).

For documented HTTP 202 responses, the adapter saves the `NVCF-REQID` UUID
and lets controller-scheduled attempts poll `/v1/status/{requestId}`. An ordinary
chat completion ID is not a retrieval key. If no recoverable provider resource
is available after an uncertain dispatch, controller-managed resubmission uses
the frozen request and records possible duplication. This is not an
exactly-once guarantee. See the [polling contract](https://docs.api.nvidia.com/nim/reference/moonshotai-kimi-k3-statuspolling).

Provider, endpoint, model, and generation settings bind recovery identity.
Use a new explicit `--thread-id` and output directory for every independent
evaluation trial; reuse that trial's identity only to resume it. Credentials
are not persisted in request identities. Switching provider accounts also
requires a fresh trial identity. Configure the input/output token prices if
cost estimates are needed; the default zero price does not establish free use.

This configuration also supports the frozen development-window evaluator. Its
current/no-tools arm reuses production chunk and PR review, followed by an
explicit repository-window aggregation extension (not the production
author-window aggregator). See the [plan, run, resume and independent grading
workflow](evals/business/README.md#run-a-development-comparison).

PR planning retains its deterministic scheduling signals. Chunks are not scored:

```text
Rule-based PR planning scores every candidate PR from 0.0 to 1.0
Pipeline discovers every matching PR and reviews every candidate; no default PR-count cutoff.
Pipeline reviews every generated chunk in generation order, without pre-scoring or ranking.
Only individual chunk size is bounded; there is no per-file chunk-count cap.
Chunk requests contain the current patch and PR/repository/file context, never a sibling-chunk ranking or chunk priority.
PR aggregation uses actual chunk findings, planned counts, failures and warnings, not preliminary chunk weights.
```

### Stable chunk identities

Chunk task IDs retain the full repository-relative path, including `/` and `_`:
`pr-7:src/a_b.py:hunk-1` and `pr-7:src_a/b.py:hunk-1` are different tasks.
Special characters such as `:` and `%` are reversibly percent-encoded; paths are
not case-folded or Unicode-normalized. Optional `:part-N` identifies subchunks.
Input content changes remain the responsibility of request digests and explicit
input versions, not random or content-derived chunk IDs.

Missing file identities and duplicate chunk IDs are rejected before scheduling
chunk reviews, rather than silently overwriting a task. The workflow's frozen
contract includes `full-path-chunk-id-v2`: old checkpoints are retained but not
resumed as proof of complete coverage, because old IDs could silently omit a
file. The first upgraded run uses a new workflow identity and may repeat prior
reviews; subsequent runs resume the new checkpoints normally.

### Complete PR discovery

PR discovery defaults to **all PRs matching the repository, author, status and
date window**, including author discovery for `--all-users`. `per_page=100` is
fixed throughout pagination; it is a transfer batch size, not a total limit.

Queries with more than GitHub Search's 1,000-result cap are recursively split
into disjoint, whole-second `created:` intervals. Original author/status filters
and **merge-date** windows remain in force, including PRs created before their
merge window. A single second containing more than 1,000 matches falls back to
the repository PR-list endpoint and locally applies the same filters.

**Behavior change:** `--limit N` is now an optional positive **safety budget**,
not a sampling/truncation option. If the query has more than N matches, discovery
raises before publishing a search snapshot or starting PR reviews. Omit the flag
to fetch all matches; narrow the owner/date window to control review cost.
No LLM requests are made during discovery.

Each page, partition and final union is checked against reported counts and PR
identities. `incomplete_results`, malformed responses, duplicate identities,
short pages and detected count drift fail closed; partial results are never
returned as a successful source snapshot. Rate limits retry the same read using
`Retry-After`/reset headers (at most two retries per request, at most 120 seconds
per wait). Permission errors, exhausted retries and longer resets fail without
turning partial data into success. After resolving the error, rerun the same
workflow to retry discovery. Successful discovery emits a
`pr_discovery_complete` trace event with counts and split/list-request statistics.

GitHub search/listing is not a transactional snapshot, and search indexing can
lag. Count checks cannot detect every equal-count membership change. Freeze the
validated input set only after complete discovery; recovery reuses that set.
This is PR-discovery completeness, not a claim that bounded patch chunking has
no omissions.

The workflow's frozen contract includes `complete-pr-discovery-v2`. Old
checkpoints produced by the capped/buggy discovery path are kept, but cannot be
reused as proof of a complete PR set. The first run under the new contract starts
a new workflow identity (and may review previously reviewed PRs); later retries
reuse that new workflow's frozen inputs normally.

API contracts: [Search cap and incomplete results](https://docs.github.com/en/rest/search/search),
[timestamp search ranges](https://docs.github.com/en/search-github/getting-started-with-searching-on-github/understanding-the-search-syntax),
[repository PR listing](https://docs.github.com/en/rest/pulls/pulls#list-pull-requests).

Each review run also writes a deterministic trace file next to the review
artifacts:

```text
reports/reviews/github_<repo>_<owner>_<after>_to_<before>_ai_review.md
reports/reviews/github_<repo>_<owner>_<after>_to_<before>_ai_review.json
reports/reviews/github_<repo>_<owner>_<after>_to_<before>_ai_review_run_trace.json
```

The trace file contains readable engineering metrics:

```text
total_prs, reviewed_prs, failed_prs
planned_chunks, reviewed_chunks, omitted_chunks
total_latency_ms, github_latency_ms, llm_latency_ms
total_tokens, input_tokens, output_tokens, estimated_cost_usd
retry_count, timeout_count, success_rate
```

Cost estimation is optional because model pricing changes. Set
`OPENAI_INPUT_COST_PER_1M` and `OPENAI_OUTPUT_COST_PER_1M`, or pass
`--openai-input-cost-per-1m` and `--openai-output-cost-per-1m`.

Repository context is bounded:

```text
README excerpt: --max-readme-chars
Repository tree: metadata only, no source file contents
```

## Data Semantics

The internal time window is `[after, before)`. GitHub issue search date ranges are inclusive, so the service converts `before` to the previous date when building the search query.

`owner` mirrors the TD Tech Gerrit pipeline naming, but maps to GitHub PR `author`.

## AI Review Design

The review workflow uses bounded thread-pool fan-out/fan-in at user and PR planning/review boundaries:

```text
many users (--review --all-users)
  -> fan-out one UserLLMReviewNode per discovered user

one user window
  -> fan-out deterministic PR planning per candidate PR
  -> PRReviewNode fans out every candidate PR for full review
  -> UserWindowAggregationNode fans in successful PR reports plus failed PR envelopes

one large PR
  -> build the complete chunk plan in generation order
  -> every generated chunk receives full ChunkReviewNode review
  -> PRAggregationNode fans in chunk reviews plus chunking warnings
```

PR planning uses deterministic metadata, not an LLM filter. Chunk pre-scoring and ranking are removed: every supplied textual diff hunk enters the review plan, and oversized hunks continue splitting until every line is included. Only individual chunk size is bounded; concurrency controls dispatch, not how much code enters the plan. Task failures after their retry policy remain incomplete coverage, never completed reviews. There is no per-window total model-attempt budget.

Every active LLM node has an agent prompt under `src/github_ai_review/prompts/` and a strict JSON schema in `review_schemas.py`. The JSON export preserves intermediate evidence under `state`, `review_plan`, and `pr_reviews`, including ranked deterministic PR summaries, file summaries, a compact `chunk_plan` (selected IDs and coverage policy), chunk review outputs, and PR-level reports. `chunk_plan` replaces the old `triage_result`; no chunk scores or ranking records are persisted or sent to the model. The versioned review-input contract prevents checkpoints from the old ranked-input workflow from being reused as the new experiment. Existing reports are not rewritten; use a fresh eval output directory.

Threaded fan-out uses a controller-level retry scheduler. Each `Future` runs one attempt; the main thread receives attempt envelopes, persists the accepted envelope, schedules retry/backoff up to `--max-review-retries`, and marks final failed tasks in JSON and markdown coverage details. `--review-attempt-timeout-seconds` creates controller timeout envelopes when an attempt does not return. Retried attempts race with timed-out attempts, and the first valid success finalizes the task; later or abandoned attempts are ignored for business artifacts. Successful tasks still fan in when failures are within `--max-failed-review-tasks`; once final failures exceed that limit, pending/retry-wait tasks are aborted and running attempts are abandoned without waiting. User, PR and chunk worker options default to `0`: task-sized fan-out, with HTTP starts governed by the shared provider quota/backoff, not a small fixed worker pool. Positive worker values are explicit opt-in caps. Aggregations still wait for their prerequisite results.

## Durable Checkpoints and Side Effects

PostgreSQL uses three checkpoint tables inside the configured schema:

```text
checkpoints
  Superstep recovery metadata: parent checkpoint, run/thread ids, next nodes,
  task ids, status, JSONB metadata and channel-version pointers.

checkpoint_blobs
  Immutable BYTEA channel values at a superstep boundary, keyed by channel
  and version. Every row retains run id, thread id, request digest, and
  superstep.

checkpoint_writes
  Controller-accepted BYTEA task envelopes written while PR/chunk fan-out is in
  flight. These records make successful parts reusable before the whole
  superstep commits.
```

`checkpoint_migrations` tracks schema versions. The initial migration is
`src/github_ai_review/migrations/001_postgres.sql`. Checkpoint metadata and
blobs commit together; failures roll back the entire transaction. Independent
workers use separate pooled connections. Transaction-scoped advisory locks
protect superstep allocation for the same thread/workflow and the local
side-effect invocation identity. These are
short database transactions; provider network calls run outside them.
Success records cannot be overwritten by a late failure.

Recovery validates both the frozen workflow digest and each task's input
digest. Completed PR/chunk tasks fan in from the checkpoint; failed, aborted,
missing, or input-changed tasks are the only tasks submitted again. A PR with
failed child chunks remains partial output for the current report, but is not
treated as a terminal recovery success, so the next run retries only those
failed chunks.

### Integrity checks and safe checkpoint fallback

Migration `003_checkpoint_integrity.sql` adds a SHA-256 checkpoint descriptor
digest (including channel pointers, parent, task metadata and replay policy)
and a digest for newly accepted worker writes. Recovery verifies every referenced
blob's existence, type, workflow/superstep, SHA-256 and JSON encoding in a
consistent database snapshot. Missing/corrupt state is never replaced with `{}`
or `None`, and channels from different checkpoints are never combined.

If a blob is missing or corrupt, recovery follows **parent links**, not merely
the previous timestamp, to a complete compatible checkpoint. Every crossed
transition must have an explicit `ReplayPolicy.safe(...)` contract, and its
frozen input channel digests must match the recovery target. Unknown contracts,
unfrozen live inputs, broken ancestry, untrusted metadata, or no complete safe
ancestor produce a `CheckpointRecoveryError`; they never silently start a new
workflow. A frozen timestamp can be reused; recomputing a business-significant
current timestamp is not transparent replay.

Version-aware review controllers can also replay context/planning from their
independently committed source registry (migration 004). Missing source data
must pass the repair/version-switch protocol below, not an untracked live read.
Older checkpoints retain their original policy: live context/planning and PRs
without frozen files cannot automatically be crossed. Intact legacy checkpoints remain readable,
but no historical replay permission or metadata integrity evidence is invented
for them, so legacy records cannot authorize or serve as automatic fallback.

Fallback creates a new branch from the selected ancestor and durably retains
the skipped branch as a source of valid worker writes. Original writes and
side-effect records/keys/results are not rolled back. Subsequent
restarts still recover those writes; unrelated sibling branches are excluded.
The checkpoint head and current input generation are checked before advancing
a version-aware run. Reader leases protect lifecycle cleanup; they are not
exclusive workflow execution ownership or an external exactly-once guarantee.

`state.execution.checkpoint.recovery` and a `checkpoint/restore` trace event
record the requested/restored checkpoint ids and skipped checkpoints/reasons.

### Frozen inputs, explicit revisions and lifecycle

Migration `004_input_versions.sql` adds `review_workflows`, `review_task_heads`
and `review_task_versions` alongside (not instead of) the checkpoint trio.
They record the active generation, checksum-protected source/task descriptors,
immutable input revisions, pending calls and reusable results.

- Repository context, search results and PR files commit before dependent
  review calls. A complete SQL snapshot (including an empty file list) never
  triggers another GitHub read. A validated checkpoint replica can repair a
  missing input blob locally.
- Otherwise, permitted source reads are compared against the **trusted original
  digest**. Identical content repairs the same revision. Changed content commits
  a new source revision, superseded dependent calls, pending-task manifest and
  `input_version_update` checkpoint in **one transaction**. The controller reloads
  this generation; it cannot roll back across that business-version boundary.
  Untrusted/missing original descriptors and forbidden refetch fail closed.
- LLM invocation identity is `(thread, workflow contract, logical task_id,
  persisted input_revision, call_site, explicit operation_version)`. SHA-256
  validates content; it does not choose a new invocation when a worker drifts.
  Changed controller-owned source dependencies or upstream completion evidence
  explicitly allocate the next task revision. Same dependencies plus different
  call input raise `FrozenRequestMismatch`. Context-local bindings isolate
  parallel chunk/PR workers sharing an LLM client.
- Old worker writes, global checkpoints and task results are generation/revision
  fenced. Unchanged results can be copied/rebound only when the **entire** call
  input matches, including file summaries, repository context and model/contract.
  Low-level unscoped client calls retain legacy identity compatibility; graph
  calls are scoped. Exact matching legacy provider bodies can be adopted through
  `side_effect_invocations`, preserving original keys and frozen wire bodies.
- Cleanup waits conservatively for a completed export with no failed branches,
  complete active inputs/results, and no live controller/worker reader leases.
  It atomically creates a self-contained parentless checkpoint before deleting
  obsolete checkpoint blobs/writes and superseded task-version payloads. Only
  minimal monotonic task heads remain; old versions cannot be recreated by a
  stale worker. This is coverage-driven, not a wall-clock TTL. Partial workflows
  retain history until recovery completes; there is no automatic abandonment TTL.
  Provider effects/attempts/aliases have **independent retention** and are not
  deleted, especially when an external operation remains unresolved.

Network calls do not hold database transactions. Reader leases and side-effect
guards share one multiplexed autocommit session per checkpoint store, in addition
to its bounded short-transaction pool. Waiting/running chunks no longer each
allocate a PostgreSQL connection. Shared reader leases are reference-counted;
local exclusive ownership prevents PostgreSQL session reentrancy from allowing
duplicate execution. A lost lock session is an error, never silently reconnected
while old guards remain active. Brief local report publication
is serialized with version changes. Source snapshots do not claim that multiple
GitHub API pages form a provider-side atomic snapshot.

### Provider recovery

Provider recovery is implemented in `side_effects.py`, with an OpenAI adapter
in `openai_client.py`. The identities have separate responsibilities:

- `operation_key`: addresses a local, versioned node invocation across runs.
- `request_digest`: SHA-256 integrity check of the frozen API request body;
  it says nothing about whether the provider executed the request.
- `idempotency_key`: provider-native replay/recovery, only when supported.
- `reference_key`: provider-queryable client reference or a mapped provider ID.
- `business_key` / `business_fields`: business identity and structured provider
  query fields, not three interchangeable local cache indexes.

Before dispatch, the entire API body (including serialized input and metadata)
is persisted in `side_effects`; sends use that stored body. Per-attempt diagnostic
headers are separate. A local completed result can be reused immediately.
Otherwise a known provider resource ID is retrieved first, followed by the
provider-side strategy chain:

```text
idempotency_key -> reference_key -> business_key
```

Adapters declare support per endpoint and implement actual queries. Unsupported
strategies are skipped; a completed usable result ends recovery. Adapters must
scope queries to the provider account, operation and source revision and reject
ambiguous/mismatched results. Do not enable a capability just because a header
or metadata field can be sent.

Recovery outcomes use the existing controller retry queue:

- Still running: retry reconciliation/polling, without another create.
- Status only, missing content, query failure, or diagnostic-only support:
  return a retryable failure with `next_action=resubmit`. The NEXT scheduled
  attempt resends the frozen body. No hidden POST happens in a lookup exception
  handler. This can repeat external execution/billing (`possible_duplicate`).
- Digest/result-identity conflict: fail closed; do not reuse another result.

This is an at-least-once policy for result-unrecoverable review requests, not an
exactly-once guarantee. Native idempotent replay retains its execution key;
deliberate fresh execution rotates that key, retaining the old key and provider
IDs in `side_effect_attempts`. A provider adapter must handle its own reference
uniqueness rules for fresh execution. Recovery attempts consume the normal
`--max-review-retries` budget/backoff. Exhausted tasks retain `retryable=true`
for later resume; successful PR/chunk writes are not rerun. User-window
aggregation also uses the same controller scheduler. SDK retries are disabled.

OpenAI Responses currently enables stored `response_id` retrieval and diagnostic
`X-Client-Request-Id` tracking, not unverified key-based lookup/idempotency.
Request IDs are saved for support investigation; they are not result handles.
See the official [retrieve API](https://developers.openai.com/api/reference/python/resources/responses/methods/retrieve)
and [request ID documentation](https://developers.openai.com/api/reference/overview#debugging-requests).

Migration `002_provider_recovery.sql` separates local identity from provider
keys and adds the append-per-attempt journal. Legacy records are preserved;
legacy OpenAI semantic requests are converted to their original wire bodies
with verified digests. Each active effect holds a nonblocking advisory lock on
the store's multiplexed autocommit session (no open transaction during provider
I/O and no connection per effect). This prevents live local duplicates and releases on process crash;
network partitions can still cause external overlap. This is not a whole-run lock.

Recommendation consistency is enforced after LLM generation by `review_policy.py`. For example, `high` risk cannot be exported as `approve`, high-severity findings require `request_changes`, and the final user-window recommendation cannot be less strict than any PR-level recommendation.

Current chunking behavior:

- Normal hunk: one review chunk.
- Oversized hunk: split by diff lines into subchunks.
- Extreme file: retain every hunk/subchunk and queue the additional tasks; never cap their count.

`--max-chunk-chars` remains the per-chunk character limit (default 12,000).
The truncating `--max-file-chunks` and `--max-subchunks-per-hunk` options have
been removed; old commands using them fail explicitly instead of silently
discarding work. The `lossless-size-bounded-v1` policy is part of workflow and
evaluation identity, so a completed historical capped plan cannot hide omitted
work on resume. Ordinary full-path chunk IDs remain stable. The separate
`--max-patch-chars` limit only bounds the dry-run Markdown preview, not the
production model review plan.

## PostgreSQL Verification

Unit tests run with `pytest -q`. Database tests require explicit opt-in and
use a unique disposable schema per test. To run the full suite against the
configured local database without placing credentials in command arguments:

```bash
PYTHONPATH=src python - <<'PY'
import os
import pytest
from github_ai_review.config import load_env_file
load_env_file()
os.environ["TEST_CHECKPOINT_DATABASE_URL"] = os.environ["CHECKPOINT_DATABASE_URL"]
raise SystemExit(pytest.main(["-q"]))
PY
```

Coverage includes concurrent initialization, superstep allocation, independent
writers, invocation-ledger races, provider-key fallback, transaction rollback and partial chunk recovery.
`tests/integration/test_input_versions.py` and `tests/integration/test_workflow_versions.py` add
same/different-input recovery, atomic switch rollback, concurrent refresh,
input-before-dispatch barriers, invocation drift, process exit, late-worker fences,
reader-aware GC and two-PR recovery. These deterministic tests do not establish
a production reliability percentage or provider-side exactly-once behavior.

Tests are now separated into `tests/unit`, `tests/integration`, and
`tests/reliability`; shared fakes live in `tests/support`. See
[the testing guide](docs/TESTING.md) for the retained/merged test inventory,
fault matrix, evidence schema and interpretation limits. The process-level eval
uses a dedicated Docker PostgreSQL container and independent simulated provider:

```bash
python -m pytest -q -m unit
python -m pytest -q --isolated-postgres -m 'not reliability'
python -m pytest -q --isolated-postgres --recovery-eval -m reliability \
  --recovery-report reports/recovery/latest.json
```

The last command generates JSON, Markdown and raw fault evidence. It does not
restart the configured shared PostgreSQL service or call paid LLM APIs.

## Repo Selection

Read-only source tools are available through `github-ai-review-tools` (or
`python -m github_ai_review.tools_cli`). They register `read_source`,
`search_repository` and `query_symbol` against pinned local Git snapshots, with
native function-call schemas and bounded dispatch. Run the offline Scrapy
retrieval evaluation with
`PYTHONPATH=src python evals/tools/scrapy_v1/run_eval.py`.
See [tool usage and boundaries](docs/REVIEW_TOOLS.md). This first version measures
tool retrieval; it does not yet enable autonomous tool selection in `--review`
or establish any model's defect-detection accuracy.

See `docs/REPO_SELECTION.md` for public repository candidates suitable for user/month contribution analysis.

See [the evaluation guide](docs/EVALUATION.md) and
[business scoring protocol](evals/business/README.md). Evaluation has four
independent blocks: System, Tools, Trajectory and Business. Business measures
reference finding coverage plus PR/file/chunk coverage; uncertainty does not
exclude a finding, and confirmed repairs are not a scoring requirement.

```sh
python evals/run.py list
python evals/run.py check all
python evals/run.py evaluate tools --output-dir reports/tools/run-001
```

Implementation checks and golden validation do not establish model quality.
Business E2E uses [real Scrapy 2024 time windows](evals/business/README.md).
Development reference `findings-development-v2` is published: four new independent
drafts (March, April, May and March–April) plus three explicitly authorized,
unchanged June-cutoff windows (June, May–June and March–June). All window/finding
content is preserved; no semantic merging or supplementation was performed.
The old full reference, work directory and redundant packets are recoverably
archived outside current eval. Planning needs no model calls; running/scoring
binds the new reference digest.
Only current chunking/no-tools execution is implemented; holdout, tool-enabled
and other ablation arms are not enabled. System recovery reports and independent
fixed-query tool fixtures remain separate and unchanged.

```sh
python evals/run.py evaluate business plan --window dev-mar \
  --output-dir reports/business/kimi-k3-mar-plan-001
python evals/run.py evaluate business run --window dev-mar \
  --env-file .env.deepseek --reference evals/business/golden.findings.development.json \
  --pr-workers 0 --chunk-workers 0 --llm-concurrency 0 --llm-requests-per-minute 40 \
  --output-dir reports/business/kimi-k3-mar-run-001
```

Use separate new plan/run directories. Planning makes no provider calls; running
requires the provider key and `CHECKPOINT_DATABASE_URL`. March currently plans
257 baseline calls (242 chunks, 14 PRs, one window aggregation) at default
chunking settings. There is no per-window total attempt limit. Persisted
`attempt-count.json` records logical invocations, including retries and local
replay checks, for diagnostics only; it never prevents another call. Actual HTTP
calls (including polling) are recorded separately by provider transport. The
former `--max-model-attempts` option has been removed. Per-task retry limits,
provider admission and 429 backoff remain in effect. Costs remain unknown
without configured prices. Repeat the identical run command with
`--resume` to continue; use `judge-packet` in a fresh independent reviewer session
and then `score` for quality metrics. A generated report alone is not a quality
measurement. See the [complete workflow and scoring
contract](evals/business/README.md#run-a-development-comparison).

The business runner defaults to task-sized PR/chunk fan-out (`0`), with no
additional HTTP in-flight ceiling. At 40 RPM, slow requests can overlap while
new starts remain 1.5 seconds apart. Only provider quota and error backoff pace
healthy ready work; no additional evaluator semaphore or total-call budget is
imposed. Hardware capacity, source/database work and real graph dependencies
still affect measured throughput; this is not a guaranteed completion time.
Completed
PR envelopes are persisted by the controller immediately; final aggregation
uses frozen chronological order. These scheduling settings are bound to each
run and cannot silently replace an existing serial trial's settings.
