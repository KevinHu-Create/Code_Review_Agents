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
  -> CSV, markdown, and JSON exports
```

The baseline data path generates reliable CSV reports and dry-run context packages. The AI review path can also run a narrow one-user/time-window report through OpenAI structured JSON outputs.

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

## Lightweight AI Review For One User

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
  --chunk-score-workers 4 \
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
  -> ReviewPlanNode: fan-out lightweight PR scoring for priority ranking
  -> fan-out PRReviewNode per candidate PR
       -> fetch PR files and patches
       -> MetadataTriageNode: fan-out lightweight chunk scoring from bounded diff signals
       -> ChunkReviewNode: review every generated patch chunk
       -> PRAggregationNode: aggregate chunks into one PR review
  -> UserWindowAggregationNode: aggregate PR reviews into one user/window report
  -> markdown + JSON exports
```

Default review model:

```text
gpt-4o
```

Override with `--review-model` or `OPENAI_MODEL`.

PR and chunk scores are priority signals:

```text
PR lightweight review LLM scores every candidate PR from 0.0 to 1.0
Pipeline reviews every fetched candidate PR; --limit bounds the candidate set.
Chunk lightweight review LLM scores every chunk from 0.0 to 1.0
Pipeline reviews every generated chunk; chunk-size and per-file caps handle oversized inputs.
No score threshold or top-K hard cutoff is applied after scoring. Ranked summaries are passed forward so aggregation can emphasize higher-scored candidates.
```

Repository context is bounded:

```text
README excerpt: --max-readme-chars
Repository tree: metadata only, no source file contents
```

## Data Semantics

The internal time window is `[after, before)`. GitHub issue search date ranges are inclusive, so the service converts `before` to the previous date when building the search query.

`owner` mirrors the TD Tech Gerrit pipeline naming, but maps to GitHub PR `author`.

## AI Review Design

The review workflow uses bounded thread-pool fan-out/fan-in in three places:

```text
many users (--review --all-users)
  -> fan-out one UserLLMReviewNode per discovered user

one user window
  -> fan-out one PRLightweightReviewNode per candidate PR
  -> PRReviewNode calls fan out for every candidate PR
  -> UserWindowAggregationNode fans in successful PR reports plus failed PR envelopes

one large PR
  -> fan-out one ChunkLightweightReviewNode per patch chunk
  -> every generated chunk receives full ChunkReviewNode review
  -> PRAggregationNode fans in chunk reviews plus failed chunk-score envelopes
```

Every LLM node has an agent prompt under `src/github_ai_review/prompts/` and a strict JSON schema in `review_schemas.py`. The JSON export preserves intermediate evidence under `review_plan` and `pr_reviews`, including ranked PR summaries, file summaries, ranked chunk summaries, chunk review outputs, and PR-level reports.

Threaded fan-out uses a controller-level retry scheduler. Each `Future` runs one attempt; the main thread receives attempt envelopes, schedules retry/backoff up to `--max-review-retries`, and marks final failed tasks in JSON and markdown coverage details. `--review-attempt-timeout-seconds` creates controller timeout envelopes when an attempt does not return. Retried attempts race with timed-out attempts, and the first valid success finalizes the task; later or abandoned attempts are ignored for business artifacts. Successful tasks still fan in when failures are within `--max-failed-review-tasks`; once final failures exceed that limit, pending/retry-wait tasks are aborted and running attempts are abandoned without waiting.

Recommendation consistency is enforced after LLM generation by `review_policy.py`. For example, `high` risk cannot be exported as `approve`, high-severity findings require `request_changes`, and the final user-window recommendation cannot be less strict than any PR-level recommendation.

Current chunking behavior:

- Normal hunk: one review chunk.
- Oversized hunk: split by diff lines into subchunks.
- Extreme file: cap chunks per file and emit an oversized warning.

## Repo Selection

See `docs/REPO_SELECTION.md` for public repository candidates suitable for user/month contribution analysis.
