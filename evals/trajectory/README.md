# Trajectory evaluation

This block owns observed call order, retries, recovery checks, stage boundaries,
latency and reported token/cost diagnostics. Existing production traces remain
in the run directory; no copies of large payloads are needed.

```sh
python evals/run.py evaluate trajectory --trace reports/business/RUN/dev-mar/model-trace.json
```

The summary separates local recovery checks from remote errors and does not
pretend the attempt counter is an HTTP request counter. Missing usage is not
free usage. Existing chunk-to-PR and PR-to-window source pointers remain available
for optional semantic retention analysis, but such analysis is not automatically
scored and does not gate finding coverage. No autonomous tool-loop quality score
is claimed by the current no-tools runner.
