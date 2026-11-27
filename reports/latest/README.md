# Latest retained evaluation

This directory publishes one experiment: `deepseek-v41-flash-development-call-contract-c20-20261008-0514`.
It was created at `2026-10-08T05:13:21.009803+00:00` and used `deepseek-flash` with tool-assisted review.
Earlier generated reports have been moved to a recoverable local archive outside
the repository. Evaluation code, frozen reference data, and regression tests remain.

## Recorded outcome

The original runner status is `stopped_on_error` with `NotADirectoryError`.
March, April and May are complete; June is partial. The original stop configuration
and progress records are preserved. No experiment was resumed or rescored during
publication. Combined-window experiments were not executed in this run.

| Window | Execution status | Complete integrations | Candidate findings | Official scoring |
|---|---|---:|---:|---|
| dev-mar | complete | 14/14 | 74 | awaiting_adjudication |
| dev-apr | complete | 10/10 | 41 | awaiting_adjudication |
| dev-may | complete | 24/24 | 196 | awaiting_adjudication |
| dev-jun | partial | 17/18 | 121 | awaiting_adjudication |

Candidate counts are output counts, not verified defect counts or quality scores.
The attached `provisional/` reviews explicitly describe themselves as current-session
reviews rather than fresh independent adjudication. They do not replace the official
`awaiting_adjudication` score files.

## Reading the artifacts

- [Summary and execution coverage](summary.json)
- [Original run configuration](run.json), [progress](progress.json), and [stop configuration](stop-after.json)
- Readable window reports: [March](dev-mar/report.json), [April](dev-apr/report.json), [May](dev-may/report.json), [June](dev-jun/report.json)
- Each window also contains its original result, execution, input, model trace,
  pending score, frozen source bundle and event artifacts.
- [Artifact manifest](manifest.json) lists original/published paths, sizes, encodings
  and SHA-256 digests. Large JSON files are losslessly compressed as `.json.gz`;
  source bundles and small files retain their original bytes. The transient lock
  file is omitted.

For example, inspect the March result without changing the archive:

```bash
gzip -dc reports/latest/dev-mar/result.json.gz | python -m json.tool
```

The original uncompressed run remains locally under
`reports/business/deepseek-v41-flash-development-call-contract-c20-20261008-0514/`, which is ignored by Git.
This publication preserves the run's historical implementation hashes; saving later
workspace changes does not make them the code used by the recorded experiment.
