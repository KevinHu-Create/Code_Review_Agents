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
       MetadataTriageNode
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

The baseline data path generates reliable CSV reports and dry-run context packages. The AI review path can also run a narrow one-user/time-window report through OpenAI structured JSON outputs and a separate metrics trace.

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
  --limit 100 \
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
  --limit 5 \
  --user-review-workers 2 \
  --pr-review-workers 2 \
  --max-review-retries 2 \
  --max-failed-review-tasks 2 \
  --review-attempt-timeout-seconds 120 \
  --max-chunk-chars 8000 \
  --max-file-chunks 8 \
  --output-dir reports
```

The review path runs:

```text
GitHub PR search
  -> ReviewPlanNode: fan-out deterministic PR planning for priority ranking
  -> fan-out PRReviewNode per candidate PR
       -> fetch PR files and patches
       -> MetadataTriageNode: deterministic chunk priority from bounded diff signals
       -> ChunkReviewNode: review every generated patch chunk
       -> PRAggregationNode: aggregate chunks into one PR review
  -> UserWindowAggregationNode: aggregate PR reviews into one user/window report
  -> markdown + JSON + run trace exports
```

Default review model:

```text
gpt-4o
```

Override with `--review-model` or `OPENAI_MODEL`.

PR and chunk scores are deterministic priority signals:

```text
Rule-based PR planning scores every candidate PR from 0.0 to 1.0
Pipeline reviews every fetched candidate PR; --limit bounds the candidate set.
Rule-based chunk planning scores every generated chunk from 0.0 to 1.0
Pipeline reviews every generated chunk; chunk-size and per-file caps handle oversized inputs.
No score threshold or top-K hard cutoff is applied after scoring. Ranked summaries are passed forward so aggregation can emphasize higher-scored candidates.
```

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
  -> build deterministic chunk priority summaries
  -> every generated chunk receives full ChunkReviewNode review
  -> PRAggregationNode fans in chunk reviews plus chunking warnings
```

The lightweight PR/chunk priority stages are deterministic references, not LLM filters. They rank PRs/chunks so later prompts know what to focus on, but every fetched PR and every generated chunk is still reviewed unless a hard chunk-size cap already omitted oversized input.

Every active LLM node has an agent prompt under `src/github_ai_review/prompts/` and a strict JSON schema in `review_schemas.py`. The JSON export preserves intermediate evidence under `state`, `review_plan`, and `pr_reviews`, including ranked deterministic PR summaries, file summaries, ranked deterministic chunk summaries, chunk review outputs, and PR-level reports.

Threaded fan-out uses a controller-level retry scheduler. Each `Future` runs one attempt; the main thread receives attempt envelopes, schedules retry/backoff up to `--max-review-retries`, and marks final failed tasks in JSON and markdown coverage details. `--review-attempt-timeout-seconds` creates controller timeout envelopes when an attempt does not return. Retried attempts race with timed-out attempts, and the first valid success finalizes the task; later or abandoned attempts are ignored for business artifacts. Successful tasks still fan in when failures are within `--max-failed-review-tasks`; once final failures exceed that limit, pending/retry-wait tasks are aborted and running attempts are abandoned without waiting.

Recommendation consistency is enforced after LLM generation by `review_policy.py`. For example, `high` risk cannot be exported as `approve`, high-severity findings require `request_changes`, and the final user-window recommendation cannot be less strict than any PR-level recommendation.

Current chunking behavior:

- Normal hunk: one review chunk.
- Oversized hunk: split by diff lines into subchunks.
- Extreme file: cap chunks per file and emit an oversized warning.

## Repo Selection

See `docs/REPO_SELECTION.md` for public repository candidates suitable for user/month contribution analysis.

See `docs/EVALUATION.md` for the metrics and golden-lite evaluation strategy.
