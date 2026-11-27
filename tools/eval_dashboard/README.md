# Local evaluation observer

Read-only dashboard for one existing run. No runtime dependency beyond Python's
standard library. It does not import evaluator code, connect to PostgreSQL,
send model requests, or write to evaluation artifacts. Local-only Sites layout;
not registered, synchronized or published.

From the repository root:

```sh
python3 -B tools/eval_dashboard/server.py --run-dir reports/business/RUN --port 8765
```

Open http://127.0.0.1:8765. Close the server with Ctrl-C without stopping the
separate evaluation process. The browser polls every five seconds. Each window
summary is cached by file modification signature; concurrent viewers share the
same five-second cache. Large trace snapshots still incur read/parse cost when
changed. Historical events refresh at response/event boundaries, not per token.

Only allowlisted counters, task identifiers, event names and error classifications
are returned. Raw prompts, source, provider headers and responses are not served.
The server binds loopback, checks Host/Origin, rejects cross-site browser fetches,
and serves only four explicit GET routes. There are no task-control endpoints.

Chunk progress counts unique successful final submissions in trace. Persisted
chunk responses are displayed separately. Integration completion requires a
completed saved artifact; attempt errors are not terminal task failures. Missing
plan denominators remain unknown. Trace age is visible; no heartbeat means the
dashboard cannot prove process liveness or distinguish long requests from a hang.
Semantic matching and billed cost are deliberately not inferred.

Tests:

```sh
PYTHONPATH=tools/eval_dashboard python3 -B -m unittest discover -s tools/eval_dashboard -p 'test_*.py'
```
