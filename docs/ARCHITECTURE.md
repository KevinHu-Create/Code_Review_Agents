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
    MetadataTriageNode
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

MetadataTriageNode
  -> builds deterministic chunk priority summaries per patch chunk
  -> uses hunk header and bounded added/deleted/context line samples
  -> keeps every generated chunk for full patch review

ChunkReviewNode
  -> reviews one generated patch chunk

PRAggregationNode
  -> aggregates chunk reviews into one PR-level review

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

Full `ChunkReviewNode` calls are still serial inside each PR. The deterministic
chunk planning layer orders chunks by priority, while generated chunks are
reviewed unless chunk-size caps already excluded oversized inputs.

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
