# Evaluation Strategy

This project does not assume a large hand-labeled enterprise review dataset.
Evaluation starts with observable workflow quality, then gradually adds stronger
review-quality labels.

## Recovery correctness comes before review-quality scoring

[The recovery testing guide](TESTING.md) defines a separate, deterministic
reliability eval. It uses the real PR/chunk/checkpoint/controller path, independent
provider accounting, application SIGKILL, isolated PostgreSQL restart/connection
faults and an actual dropped COMMIT acknowledgement. Reports compare business
outputs with no-fault baselines and separate complete recovery trials from
negative integrity tests and explicit input-version probes. It does not use
LLM-as-judge, and ordinary unit-test pass counts are not recovery success rates.

Use `python -m pytest --isolated-postgres --recovery-eval -m reliability
--recovery-report reports/recovery/latest.json` as a single shell command.
For repeated seeded cases add `--recovery-repeats 3 --recovery-seed 20260916`.
Do not infer an unconditional production reliability percentage from this suite.

## Phase 1: Run-Level Reliability Metrics

Every review run exports `*_run_trace.json`. Use it as the first evaluation
surface:

```text
success_rate
total_prs, reviewed_prs, failed_prs
planned_chunks, reviewed_chunks, omitted_chunks
retry_count, timeout_count
total_latency_ms, github_latency_ms, llm_latency_ms
total_tokens, estimated_cost_usd
```

Goal: prove the pipeline is stable, bounded, and measurable before claiming
semantic review accuracy.

## Phase 2: Golden-Lite PR Set

Pick 5-10 public PRs from the same repository and freeze their inputs:

```text
small source change
large source change
test-only change
docs-only change
config/dependency change
bug fix with issue-linked description
refactor with broad file impact
```

For each PR, write only lightweight expected properties:

```text
must_review_files
expected_change_intent_keywords
expected_risk_categories
expected_test_signal
should_not_claim
```

This avoids pretending to know every correct finding while still checking that
the report covers important evidence and avoids obvious hallucinations.

## Phase 3: Report Quality Checks

Evaluate generated reports with deterministic checks first:

```text
coverage: reviewed PRs/chunks match trace metrics
evidence: findings reference changed files
consistency: high severity cannot export approve
grounding: reviewed_evidence is non-empty when PRs succeeded
no silent omission: warnings/failures appear in report coverage details
```

Then add optional LLM-as-judge only for subjective dimensions:

```text
change intent clarity
risk rationale specificity
test assessment usefulness
actionability of findings
```

LLM judge output should be treated as a soft signal, not the source of truth.

## Phase 4: Regression Comparison

When prompts, chunking, retrieval, or model settings change, compare against
the frozen PR set:

```text
risk coverage rate
evidence grounding rate
hallucination count
average latency
average token cost
task success rate
```

This creates an interview-ready story: each engineering change can be tied to
quality, cost, latency, or reliability movement.
