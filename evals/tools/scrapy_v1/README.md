# Scrapy development retrieval evaluation

Ownership: **Tools**, independent of Business findings and production chunking.
The canonical entry point is
`python evals/run.py evaluate tools --output-dir reports/tools/NEW-RUN`.
Reports use schema `1.3` / runner `1.3.0` and record
`evaluation_domain=tools`, `evaluation_layer=tools`.
There are no Business-metric placeholders in this report.

This is an offline **fixed-query tool evaluation**, not a model or business-review benchmark. It exercises the actual `SnapshotRepository` and `ReviewToolRegistry` against frozen upstream Scrapy source. No reviewer, aggregator, semantic judge, provider, or paid model is called. It reads no business labels, chunks or cases.

## Run

From the project root, with Python 3.10+ and Git available:

```sh
python -B evals/tools/scrapy_v1/run_eval.py
python -B evals/tools/scrapy_v1/run_eval.py --max-output-chars 2048 --output-dir reports/tools/tight-budget
python -B -m pytest -q -p no:cacheprovider tests/unit/test_retrieval_eval.py
```

The first command updates `reports/tools/latest/latest.json` and `latest.md`. The second writes separate reports for the lower delivery budget; compare with the default 16,000 characters per normal call. Boundary cases keep their own budgets. Running the evaluator requires no network or Docker. Project development dependencies include the JSON Schema validator used by tests.

## Contents and scope

- `fixtures/queries.json`: public fixed tool requests and server-side snapshot pins, containing no expected findings or evidence answers.
- `grader_only/expectations.json`: grader-only required evidence ranges, exact source text, byte digests, and boundary expectations. This data is never passed to a tool or model.
- `run_eval.py`: trusted runner, independent Git-source verifier, arithmetic scorer, JSON and Markdown report writer.
- `schema/report.schema.json`: machine-readable report structure; cross-field metrics are also checked by the runner.
- Reports are generated outside this dataset, under `reports/tools/`.

Only two previously disclosed **development** snapshots are allowed: PR 6540 (`case_baeaab68493a`) and its correction PR 7614 (`case_f4c08161c960`). `base` means the frozen `diff_base_sha`, not a live GitHub base branch. The 12 normal scenarios make 15 calls and test 24 evidence opportunities across direct reads, settings, documentation, tests, qualified definitions, syntactic references/calls, cross-file retrieval, and base/head differences. Several opportunities repeat the same evidence; these are not independent defects.

The trusted runner clones `evals/data/scrapy.bundle` into a temporary bare repository and removes it on exit. The bundle contains additional history, but tool arguments allow only the pinned `head` and `base` names. No bundle path, expected evidence, future labels, holdout cards, or holdout examples are supplied to tools. The runner reads no business manifests or labels. Git environment overrides, global/system configuration, replace refs, and lazy fetching are disabled for verification. The bundle is local and no network transport is enabled.

## Metric contract

| Metric | Numerator / denominator |
| --- | --- |
| Call success rate | Normal calls returning `status=ok` / all planned normal calls |
| Valid response rate | Normal calls with valid pinned metadata and independently verified delivered matches / all planned normal calls |
| Expected evidence retrieval rate | Fully delivered required evidence units / all required normal evidence units |
| Complete evidence rate | Normal scenarios delivering every required unit / all normal scenarios |
| Source integrity rate | Delivered matches with exact Git source and metadata / all delivered matches |

Missing results, execution errors and timeouts cannot remove planned calls or required evidence from denominators. The runner records unexpected call exceptions as errors and continues subsequent planned calls. Zero denominators produce `null`. A successful empty response is operational success but supplies no evidence. Only text in successful **delivered** tool responses is eligible: backend candidates omitted by the registry budget never count. Adjacent verified fragments may jointly satisfy an evidence unit. Evidence integrity requires the pinned repository, revision, commit SHA, path, line bounds, Git blob SHA, whole-blob SHA256 and exact source text, including LF/CRLF terminators.

Unknown symbols, empty search results, output truncation, invalid paths and unpinned revisions form six separate boundary scenarios. Their checks are excluded from normal success/retrieval denominators. Invalid requests must return the expected validation error code; generic execution errors do not count as correct rejection.

The runner chooses every query in advance and never generates or judges a review. It reports no model tool-selection or Business quality metrics. These known-target queries establish a narrow tool capability, not general search relevance, automatic query selection, resolved call graphs, model parity, or production quality. Python symbol matching is syntactic; aliases and dynamic dispatch can remain unresolved.

The cross-file scenario still checks actual delivery of the caller and shared
helper evidence. It does not establish that a model detects the defect or that
aggregation retains it. Comparing production chunks belongs to the system-level
window comparison, not this fixed-query tool test.
