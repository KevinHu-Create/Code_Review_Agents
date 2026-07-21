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
- Generate a lightweight LLM review report for one user and one time window.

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
    PRLightweightReviewNode
    PRReviewNode
    ChunkLightweightReviewNode
    MetadataTriageNode
    ChunkReviewNode
    PRAggregationNode
    UserWindowAggregationNode

openai_client.py
  Thin wrapper around OpenAI Responses API structured JSON outputs.

prompts/ and review_schemas.py
  Prompt loader and strict JSON schemas for triage, chunk review,
  PR aggregation, and user-window aggregation. Agent prompts live as markdown
  resources under `src/github_ai_review/prompts/`.

review_policy.py
  Deterministic consistency rules for risk, findings, and recommendation.
  This prevents valid JSON with invalid review semantics, such as high-risk
  changes marked as approve.

thread_pool.py
  Bounded thread-pool fan-out helper. Owns submit/as_completed orchestration,
  retry, error classification, failed-task envelopes, and failure-threshold
  summaries used by user, PR, and chunk scoring layers.

workflow_utils.py
  Pure helpers for query params, month windows, summaries, bot detection,
  and deterministic output paths.

github_service.py
  Owns GitHub REST search, PR file retrieval, normalization, and enrichment.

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
  -> fans out one lightweight PR priority score per candidate
  -> keeps every fetched candidate PR for full review

PRReviewNode
  -> fetches changed files for one PR
  -> builds hunk/subchunk review chunks

MetadataTriageNode
  -> fans out one lightweight chunk priority score per patch chunk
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
  -> PR lightweight scoring fan-out
  -> selected PR review fan-out

MetadataTriageNode
  -> chunk lightweight scoring fan-out inside one PR
```

Every threaded task returns a success or failed envelope. Failed envelopes
include task id, attempts, metadata, error type, retryability, and status code
when available. Fan-in stages pass successful results forward and preserve
failed tasks as coverage gaps in JSON and markdown.

Full `ChunkReviewNode` calls are still serial inside each PR. That keeps cost
and rate-limit risk lower while the lightweight chunk scoring layer identifies
which chunks should receive full patch loading.
