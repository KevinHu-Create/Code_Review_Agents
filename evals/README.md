# Evaluation: four independent blocks

| Block | Question | Entry point |
| --- | --- | --- |
| [System](system/README.md) | Does the same work recover safely after faults? | Existing isolated recovery suite |
| [Tools](tools/README.md) | Do fixed queries retrieve expected source? | Existing Scrapy query evaluator |
| [Trajectory](trajectory/README.md) | What ran, retried, crossed stages and consumed resources? | Read-only trace summary |
| [Business](business/README.md) | Which reference findings are covered, and how much input was reviewed? | Finding matching + scope/execution coverage |

`evals/data/` is shared frozen source, not a fifth block.
Unit/integration/reliability are test execution tiers, not these four domains.
No combined score mixes model quality with recovery or operational success.

```sh
python evals/run.py list
python evals/run.py check all
python evals/run.py evaluate tools --output-dir reports/tools/new-run
python evals/run.py evaluate trajectory --trace reports/business/RUN/dev-mar/model-trace.json
python evals/run.py evaluate business assess --run-dir reports/business/RUN --window dev-mar --output-dir reports/business/ASSESSMENT
```

`check` runs offline implementation regressions, never paid model trials.
`evaluate system` explicitly opts into isolated PostgreSQL fault injection.
`evaluate business run` makes provider calls; `assess` and `plan` do not.
Current provider throttling/retry-budget limitations have not been fixed by
this evaluation refactor. Do not restart expensive runs just to change scoring.
