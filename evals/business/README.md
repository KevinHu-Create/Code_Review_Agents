# Business evaluation: findings in frozen repository windows

The objective is **Reference Finding Coverage**, not defect certification.
A finding is a specific code-review concern worth attention, including a
conditional correctness, security, compatibility, operational, testing or
maintenance concern. No runtime reproduction or known repair is required.
Free-text caveats never remove a reference from scoring.

## Current state and boundaries

Current chunk/PR review no longer computes or sends preliminary chunk scores
or sibling-chunk rankings. Every generated chunk is reviewed; aggregation uses
the actual findings and coverage/failure metadata. Execution/run contracts are
versioned for this input change: start a fresh output directory rather than
resuming an old ranked-input trial. Source windows and golden findings are
unchanged, so reannotation is not required. Existing trial artifacts are kept.

**Development reference `findings-development-v2` is published** in
[golden.findings.development.json](golden.findings.development.json).
It selects four new independent drafts and three explicitly authorized old
June-cutoff windows, without modifying any window or finding content:

| Window | Findings | Returned draft |
| --- | ---: | --- |
| March | 22 | [dev-mar](golden.findings.dev-mar.draft.json) |
| April | 24 | [dev-apr](golden.findings.dev-apr.draft.json) |
| May | 36 | [dev-may](golden.findings.dev-may.draft.json) |
| June | 30 | Unchanged retained June-cutoff window |
| March–April | 47 | [dev-mar-apr](golden.findings.dev-mar-apr.draft.json) |
| May–June | 54 | Unchanged retained June-cutoff window |
| March–June | 80 | Unchanged retained June-cutoff window |

The four source drafts are preserved byte-for-byte, with `status=draft` and
empty release hashes as delivered. Only the assembled release has a new frozen
release identity/digest. No old findings were imported into those four windows;
there was no cross-window supplementation, semantic deduplication or wording
edit. The three reused windows all end at exclusive `2024-07-01T00:00:00Z`, so
the disclosed June exposure does not cross their cutoff. They are retained
reviews, not newly independent annotation sessions.

The retired full reference, working annotations, and redundant development
packets were moved out of current eval into a recoverable archive. The release
records their original provenance and the exact sources selected per window.
The 293 window-finding records overlap and are not 293 independent bugs.
Wider-window labels have not been forced to include every independently found
narrow-window concern. Scope/hash/source/cutoff checks and byte/object equality
results are in `reports/business/reference-audit.json`; these are not proof of
exhaustive semantic quality. No paid model run or scoring was performed.

The unchanged source inputs are `windows.json`, `discovery.json`, `corpus.json`
and the shared `../data/scrapy.bundle`. Development is Scrapy master,
March–June 2024: four monthly, two two-month and one combined UTC half-open
window. August–October supplies three reserved monthly holdout windows.
Overlapping windows are not independent samples.

Reference annotations bind repository windows, not the chunker. Changing the
chunking strategy does not require reannotation or altering golden files.
The current `lossless-size-bounded-v1` plan bounds each chunk to 12,000 characters
by default, with no per-hunk/per-file count truncation. Regenerate plans and use
a new run identity for this strategy; do not mix it into historical capped runs.
At the frozen source version, monthly chunk counts are 242 / 80 / 405 / 640,
and the three combined counts are 322 / 1,045 / 1,367. No count-truncation
warnings remain. Reference IDs, concerns and release digest are unchanged.

System recovery tests/reports and independent Tools fixtures remain separate.
Trajectory owns attempts, retries, latency and resource-use diagnostics.
Neither a unit-test pass nor an execution coverage rate establishes finding quality.

### Targeted development diagnostics

`python -m evals.business.targeted --source <completed-run>/dev-mar
--output-dir <fresh-diagnostic-directory> --chunk-id <exact-chunk-id>` replays
only selected recorded chunk payloads with current prompts and pinned source
tools. Repeat `--chunk-id` for additional chunks. Golden labels and previous
answers are not sent to the chunk model. The source run remains unchanged.
`--aggregate` also re-runs the affected PR aggregations: selected chunk outputs
are new, while sibling chunk outputs come from the baseline. This mixed-version
input is explicitly recorded and is not a new complete-window result. Failed
selected chunks block their PR diagnostic instead of falling back to old answers.
There is no window aggregation or full-window semantic score. Use this only for
development diagnosis, then run a fresh full window to measure overall quality.
`--resume` requires identical source, selection, code and model configuration.

## Complete Business metric contract

**Semantic** below means an independent reviewer decides the match; subsequent
ID counting and arithmetic are deterministic. **Deterministic** needs no judge.

### Finding Quality

| Metric / output field | Definition | Method |
| --- | --- | --- |
| Reference Finding Coverage (`reference_finding_coverage`) | Distinct matched reference IDs / all reference records in this window | Semantic + arithmetic |
| Reference Finding Count (`reference_finding_count`) | All reference records in this window; no eligibility labels | Deterministic |
| Candidate Finding Count (`candidate_finding_count`) | Raw finding records at the selected report level | Deterministic |
| Matched Reference Findings (`matched_reference_findings`) | Reference IDs hit at least once | Semantic |
| Unmatched Reference Findings (`unmatched_reference_findings`) | Reference IDs never hit after all candidate decisions finish | Semantic |
| Unmatched Candidate Findings (`unmatched_candidate_findings`) | Candidate IDs explicitly judged to match no reference | Semantic |

Match the concern/mechanism, scenario and affected behavior, not just a file or
keyword. Wording, confidence and bug/risk terminology need not agree.
Many candidates hitting one reference earn one hit. One candidate can cover
multiple references only with a separate rationale for each. Candidate count
is not semantically deduplicated. Unmatched candidates are **not false positives**;
they may be useful concerns absent from the reference. There is no precision,
recall, F1, Grounding Rate, Calibration Rate, Severity Accuracy,
Recommendation Accuracy, repair score or weighted combined score.

Grading-progress fields are diagnostics, not additional quality metrics:
`pending_candidate_findings`, `pending_reference_findings`,
`decided_candidate_count`, and `score_status`. A pending match decision is
not a label for an uncertain code concern. Until adjudication finishes,
coverage `value` is null and `pending_lower_bound` is the already matched
reference count / all references. A zero denominator is null, never 100%.

### Scope Coverage

| Metric / output field | Numerator / denominator or listing rule | Method |
| --- | --- | --- |
| PR Coverage (`pr_coverage`) | PRs with a report AND every changed path fully reviewed / all frozen PRs | Deterministic |
| PR Report Presence (`pr_report_presence`) | PRs with an aggregate report / all frozen PRs | Deterministic |
| File Coverage (`file_coverage`) | Fully reviewed (integration ID, path) pairs / all frozen changed-path pairs | Deterministic |
| Missed PRs (`missed_prs`) | Every PR not fully covered, with report-presence flag | Deterministic |
| Missed Files (`missed_files`) | Every uncovered pair, with successful/planned chunks and truncation/non-text flags | Deterministic |
| Direct Integration Count (`direct_integration_count`) | Integrations without PR metadata; inventory diagnostic | Deterministic |

A file is fully reviewed only if it has a nonempty chunk plan, every planned
chunk succeeded, and it is neither truncated nor without text review.
Success means a valid returned review, even with zero findings; it does not
certify that the model noticed everything. A repeated path in two integrations
counts twice. Direct commits remain in file/chunk scope but not the PR denominator.
Missing/failed outputs cannot shrink denominators. Rates with no input are null.

### Execution Coverage

| Metric / output field | Numerator / denominator or listing rule | Method |
| --- | --- | --- |
| Chunk Completion (`chunk_completion`) | Distinct planned chunk IDs with a successful response / all planned generated chunks | Deterministic |
| Failed Chunk Count / list (`failed_chunk_count`, `failed_chunks`) | Attempted chunks with no success and no still-active attempt; terminal incomplete attempts are failed | Deterministic |
| Omitted Chunk Count / list (`omitted_chunk_count`, `omitted_chunks`) | Planned generated chunks never attempted | Deterministic |
| Unfinished Chunk Count / list (`unfinished_chunk_count`, `unfinished_chunks`) | Still-active chunks with no success, in a nonterminal artifact | Deterministic |
| Truncated Files (`truncated_files`) | Files explicitly cut short by the context/chunk plan | Deterministic |
| Files Without Text Review (`files_without_text_review`) | Files marked non-text/unreviewable by the input preparation | Deterministic |

Retries do not multiply completed chunks. Chunk identity is scoped to the
integration. Success + failed + omitted + unfinished partitions the generated
plan. Pre-generation truncation is listed by file; its ungenerated chunk count
is unknown and is **not invented**. Consequently 100% Chunk Completion alone
does not imply full File/PR Coverage.

## Fresh annotation

Use [ANNOTATE.en.md](ANNOTATE.en.md) and `finding.schema.json`.
Every finding contains `finding_id`, `title`, `concern`, free-text `notes`,
`event_ids`, `paths`, `observations` (time, commit, note), and
`annotation_source`. There are no eligibility categories or mandatory
line-by-line evidence annotations. Provenance, cutoff and digest checks bind
the version; they do not certify that every concern is a proven defect.

```sh
python evals/business/windowset.py annotation-pack development --window dev-mar --output reports/business/annotation-windows/dev-mar
python evals/business/windowset.py annotation-pack holdout --window holdout-aug --allow-holdout --output reports/business/annotation-windows/holdout-aug
# For a future authorized release, use an unused output path:
python -m evals.business.references freeze complete-development.draft.json --output NEW-REFERENCE.json
python -m evals.business.references check evals/business/golden.findings.development.json
```

Each annotation packet contains exactly one real question, its own filtered
input.json and a Git bundle rooted at that question's cutoff. A split-wide
packet is no longer accepted by the annotation exporter. Both monthly and
combined questions get independent packets; none are per-defect/chunk puzzles.
Use a fresh session and clean clone for each question, with only that packet
available. Directory separation alone is not a sandbox: do not give the session
access to sibling packets or the complete upstream archive.

Annotators return one-window drafts named by annotation-task.json. Preserve
these source drafts unchanged. After all independent passes, a separately
authorized assembly may produce the complete split (seven development windows
or three holdout windows) for freezing. A one-window draft is not a complete
split golden. Do not supplement a new draft with retired annotations, and do
not silently reconcile or rewrite the independently returned findings.
The current release's three unchanged retained windows are the explicit
exception authorized for whole-window reuse, not permission to mix their
findings into new drafts.

The source-only annotator must be independent of contestant outputs and must
honestly identify model-generated labels. Use only history before the question's
exclusive cutoff; an August repair is irrelevant to March matching.
Publication records reviewed scope and possible omissions in `provenance`.
The runner requires the exact development windows and corpus digest. It refuses
model runs or scoring when no new frozen reference is available.

## Run a development comparison

The single domain entry point is `python evals/run.py list`.
Planning needs no reference or model calls; running does.

```sh
python evals/run.py evaluate business plan --window dev-mar --output-dir reports/business/new-plan
python evals/run.py evaluate business run --window dev-mar --env-file .env.deepseek --reference evals/business/golden.findings.development.json --output-dir reports/business/new-run
```

Current chunking supports the no-tools baseline and a DeepSeek `--with-tools`
arm for chunk and PR review. Holdout, full/no-chunk and fixed-length arms are not
enabled. Tools use the exported source bundle, pinned separately to each
integration's parent/commit; they cannot read future commits or golden labels.
Window aggregation consumes actual PR reports, not a second full-source review.
For a staged rollout, select `--window development --gate-first-window`:
March runs first and the other six windows start only after all planned chunks,
PRs, files and the window aggregate have completed. An incomplete first window
stops the run; `--resume` retains accepted successes. This gate checks execution
coverage, not semantic finding quality. All seven windows remain in one frozen
manifest, so March is not run twice or copied between incompatible runs.
Running uses the configured provider and PostgreSQL. There is no per-window
total model-attempt budget: `attempt-count.json` is a persistent diagnostic
counter, not an execution limit. Per-task retries and the provider's shared
admission/backoff policy still apply. No expensive run is implicitly restarted
by maintenance; changed run contracts require a separate run directory.
PR/chunk fan-out defaults to task-sized execution (`--pr-workers 0`,
`--chunk-workers 0`), without an extra fixed HTTP cap (`LLM_MAX_CONCURRENCY=0`).
The evaluator now defaults to `.env.deepseek`: official DeepSeek V4.1 Flash
(`deepseek-flash`), thinking enabled at `high`. It keeps the same context and
full chunk coverage. The current local profile caps shared HTTP concurrency at
10, with no assumed RPM quota. A provider switch requires a new output directory; old Kimi results are
not reused as DeepSeek outputs. Use `--env-file .env.nvidia` to switch back.

The current DeepSeek profile sends `max_tokens=393216`, the provider hard
maximum, rather than the previous 16384 project budget. Each chunk may use at most
10 source-retrieval rounds, plus final submission; a round may batch multiple tools.
The cap is reconstructed on SQL replay and does not apply to PR aggregation.
Source deliveries remain bounded (200 lines/read, 5 search matches, 8000 serialized
characters/result). Oversized reads are automatically clipped, with visible actual
ranges and a continuation position after character clipping. Budget exhaustion
closes retrieval and retains findings/limitations rather than failing the chunk. Identical
queries reuse evidence already in the conversation. HTTP has a 1800-second safety
timeout; whole-review controller deadlines are disabled for multi-round review.
Changing tools or generation settings requires a separate run directory: do not
mix previous no-tools results into this experiment. `model_attempts` counts outer
review invocations, while provider HTTP trace counts every actual model round.

The preserved NVIDIA overlay uses the account's user-supplied 40 RPM: healthy starts
are 1.5 seconds apart and do not wait for previous responses. Shared 429/error
cooldown still applies to fresh work, retries and polls. Real dependencies and
machine resources still matter; no constant wall-clock ETA is guaranteed.
The evaluation-only window aggregator preserves specific conditional findings.

## Independent adjudication and offline assessment

For a new run, `evaluate business judge-packet` exports the reference, original
candidate records, instructions and a judgment template. A separate reviewer
fills `matched`, `unmatched` or pending `unresolved` decisions with rationales.
`evaluate business score` validates their identity/digests and calculates the
`*.findings.json` scores without additional model calls.

An existing compatible sealed run can also be assessed offline:

```sh
python evals/run.py evaluate business assess --run-dir reports/business/RUN --window dev-mar --level window --reference evals/business/golden.findings.development.json --output-dir reports/business/ASSESSMENT
```

This verifies artifacts and the frozen chunker, then produces `business.json`,
`trajectory.json` and `judge-packet.json`. Rerun into a new assessment directory
with `--judgments judgments.json` once judgments are available.
`--level pr` and `--level chunk` are separate diagnostic views, never substitutes
for a missing final window report or additive samples. All levels retain the
same full-window reference denominator. No contestant self-grading, automatic
keyword matching or label invention is performed.
