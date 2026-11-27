# Evaluation strategy

There are four independent blocks: **System, Tools, Trajectory, Business**.
See the [entry point and ownership map](../evals/README.md).

## Business: findings in frozen windows

The question is whether the review surfaces specific reference concerns in a
fixed repository/version/time window. Conditional correctness, security,
compatibility, operational, test and maintenance concerns are eligible without
reproduction or a confirmed repair. Caveats are plain text, not eligibility labels.

An independent judge compares concern/mechanism, scenario and affected behavior.
Reference Finding Coverage counts distinct matched references / all reference
findings. Candidate records are counted mechanically; duplicates cannot inflate
reference hits. Unmatched candidates are not automatically false positives.
There is no precision, recall, F1, grounding/calibration/severity/recommendation
score or combined quality score.

The [Business metric contract](../evals/business/README.md#complete-business-metric-contract)
lists every metric, denominator and semantic/deterministic boundary.
Missing/failed PRs and files remain in frozen scope denominators. Valid reviews
with zero findings still count as executed. PR report presence is separate
from full PR coverage. Generated-chunk completion cannot hide file truncation.
Pending adjudication is not a missing finding, and zero denominators are null.

## Dataset and publication state

Scrapy March–June 2024 supplies four monthly, two two-month and one combined
development window. August–October supplies three reserved holdout windows.
Overlapping windows are not independent samples.

**Development reference `findings-development-v2` is published:** four new
independent drafts, March (22 findings), April (24), May (36), March–April (47),
plus explicitly authorized unchanged June (30), May–June (54), March–June (80)
windows from the earlier review. June exposure is within these three cutoffs.
No finding content was rewritten, deduplicated or supplemented across windows;
the four new drafts remain byte-identical. The old full release and redundant
working artifacts are recoverably archived outside current eval.
Frozen source/discovery/corpus inputs remain unchanged. See the
[dataset state](../evals/business/README.md) for source/hash/cutoff checks.
The historical `reports/business/reference-audit.json` is retained in the local
archive outside the repository.
Use the [annotation protocol](../evals/business/ANNOTATE.en.md) for future
independent source-only passes. Describe model annotations honestly; the three
retained questions are not newly independent annotation sessions.
The runner refuses model runs/scoring without a new valid reference; planning
and implementation checks remain available.

The planned comparison arms are full/no-chunk, fixed-length, current/no-tools
and current/with-tools. Current/no-tools and DeepSeek current/with-tools execution
are implemented; the latter enables retrieval at chunk and PR levels.
Holdout and the full/fixed-length arms are not enabled; do not present them as measured.
This cleanup made no paid model calls and did not reannotate source.

## Retained experiment artifacts

Only the [latest experiment](../reports/latest/README.md) is published under
`reports/latest/`. Its original run/progress/stop records, per-window results,
traces, frozen source bundles and provisional reviews are retained. Large JSON
files are losslessly compressed, with original and published hashes listed in
the artifact manifest. The uncompressed originals remain locally in the ignored
`reports/business/` directory. Earlier reports are recoverably archived outside
the project; no experiments were rerun or rescored for this cleanup.

The retained run completed March–May and partially completed June. Its recorded
runner status remains `stopped_on_error`; official scores remain pending independent
adjudication. Provisional current-session reviews are preserved with their original
limitations and do not replace those scores.

## Other blocks

System retains the [recovery tests](TESTING.md); earlier generated recovery reports
are in the local archive outside the repository.
Tools measures fixed-query source retrieval independently of model review.
Trajectory owns operational counts, retries, latency, resource use and recorded
aggregation boundaries, not semantic quality. These domains are not weighted
into a combined score. Production recovery and provider behavior are unchanged.

A future score binds its window, reference release, candidate artifacts and
independent judgment protocol by digest. New interpretations require a new
explicit assessment; they must not silently relabel an earlier score.
