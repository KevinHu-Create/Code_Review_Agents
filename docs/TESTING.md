# Testing and recovery reliability

Recovery correctness is evaluated without an LLM judge or paid API. A passing
unit-test count is **not** a count of crash/recovery trials. The test layers have
different jobs and different denominators.

## Layout and ownership

```text
tests/
  unit/                 pure logic, scheduling, error contracts, report/oracle tests
  integration/          real PostgreSQL contracts and deterministic graph recovery
  reliability/          baseline + fault + new-process recovery trials
  support/
    review_fakes.py      shared external-service doubles and argument factory
    provider_fakes.py    capability/outcome doubles for integration tests
    recovery/           process supervisor, provider server, barriers, DB, proxy, reports
  conftest.py            markers, explicit DB opt-in and isolated schema ownership
```

No test imports fixtures/classes from another `test_*.py` module. Production
execution is not changed to satisfy tests. Process-local wrappers in
`support/recovery/actor.py` expose fault barriers around the real graph/saver/
side-effect executor; only external GitHub/provider services are replaced.

### What was kept, split, or consolidated

| Previous location | Current responsibility | Decision |
|---|---|---|
| `test_persistence.py` | `integration/test_checkpoint_store.py`, `test_effect_ledger.py`, `test_provider_client.py`, `test_worker_resume.py` | Split mixed SQL, ledger, adapter and fan-out contracts; keep all assertions |
| `test_checkpoint_recovery.py` | `integration/test_checkpoint_integrity.py`, `unit/test_checkpoint_contracts.py` | Separate pure validation from DB lineage/corruption tests |
| `test_side_effects.py` | `integration/test_provider_recovery.py` | Keep fallback order, unsupported/status-only/pending/conflict, budget and guard tests |
| `test_task_versions.py` | `integration/test_input_versions.py` | Keep source repair/version switch, atomicity, fencing, GC and migration adoption |
| `test_input_version_workflow.py` | `integration/test_workflow_versions.py` | Keep whole-graph same/changed-input and unaffected-PR assertions |
| `test_llm_review_node.py` | `integration/test_workflow_review.py`, `unit/test_review_selection.py` | Keep export/batch/trace/recovery contracts; extract shared fakes and repeated configuration |
| `test_provider_migration.py` | `integration/test_migrations_provider.py` | Keep migration compatibility and corrupt legacy-data rejection |
| Existing pure business/scheduler tests | `unit/` | Keep; crash tests do not replace chunking, policy, config, export or scheduling coverage |
| Three blocked-replay cases differing only in the reason string | One blocked replay case | Remove two redundant parameters; the default-policy and legacy-policy guards remain independently covered |

The pre-refactor 144 collected cases therefore become 142 retained cases, not a
rewrite that discards regression history. Evaluator self-tests and process-level
trials are additional. Existing fresh-process/guard tests are retained because
they cheaply localize failures that a full crash trial cannot isolate.

## Running

Install the repository with its dev dependencies first (`pip install -e '.[dev]'`).
Run commands from the repository root. Docker must be running for isolated tests,
and the PostgreSQL image must already be available locally. If necessary, install
the image explicitly with `docker pull postgres:17-alpine`.

```bash
# Fast, no Docker, no DB, no paid API.
python -m pytest -q -m unit

# Unit + integration contracts, in an owned disposable PostgreSQL container.
python -m pytest -q --isolated-postgres -m 'not reliability'

# One pass through all 19 reliability scenarios.
python -m pytest -q --isolated-postgres --recovery-eval -m reliability \
  --recovery-report reports/recovery/latest.json

# Repeat the matrix with reproducible variation in input ordering,
# runnable fault targets, PR completion groups, and chunk concurrency (2–4).
python -m pytest -q --isolated-postgres --recovery-eval \
  --recovery-repeats 3 --recovery-seed 20260916 \
  --recovery-report reports/recovery/repeated.json

# A specific scenario retains its own raw evidence/report. The report marks
# the remaining matrix as not selected, rather than implying full coverage.
python -m pytest -q --isolated-postgres --recovery-eval -m reliability \
  -k commit_ack_lost --recovery-report reports/recovery/commit-ack.json
```

Ordinary integration tests can still use `TEST_CHECKPOINT_DATABASE_URL` with a
unique schema per test. Missing opt-in skips them explicitly. Reliability eval
**refuses a shared/external database**, even if that environment variable is set;
`--isolated-postgres` is mandatory. Tests never load `.env` automatically.

The current Anaconda environment on the development machine needs
`DYLD_LIBRARY_PATH=/opt/anaconda3/lib` when invoking `/opt/anaconda3/bin/python3`.
That environment-specific workaround is not required by the harness itself.

## Isolation and fault matrix

Each eval session creates a uniquely labelled container and named data volume,
binding a dedicated loopback port. Only those exact owned resource IDs can be
restarted/deleted. The shared TD-Tech/Multi-Agent PostgreSQL container is untouched.
Settings are verified and reported: `fsync=on`, `synchronous_commit=on`,
`full_page_writes=on`, server version and image ID. Cleanup removes the disposable
container/volume, not the evidence reports. An interrupted test supervisor may
leave a labelled resource; inspect it before manual cleanup, never use broad prune.

Each full-graph trial establishes a no-fault baseline: 3 PRs, 4 chunks per PR,
3 PR aggregations and 1 user aggregation. Then it runs a separate workflow/schema
with identical business inputs. The provider is a **different process** with an
fsync'd ledger, outside both the app and PostgreSQL. Killing the app or database
does not erase provider executions. HTTP requests, business executions and
recovery queries are separate records.

| Scenarios | Barrier / expected guarantee |
|---|---|
| `chunk_partial` | Exactly 5 committed chunks; remaining 7 have not sent provider requests; SIGKILL; only missing workers enter after restart |
| `pr_partial` | One whole PR write committed, other PRs held before entry; completed PR does not re-enter |
| `worker_before_write`, `write_before_commit` | Result exists or SQL executed, but write is not committed; no false durable success |
| `provider_idempotency`, `provider_reference`, `provider_business` | Provider business execution committed, HTTP response withheld; restart retrieves/replays once, with explicit fallback order and zero extra business executions |
| `provider_status_only` | Lookup cannot return content; controller resubmits within budget; one extra business execution is expected and duplicate risk must be recorded |
| `ledger_before_write` | Local side-effect result committed before envelope; restart uses it without another provider execution |
| `checkpoint_before_commit`, `checkpoint_after_commit` | Separate SQL-executed and commit-completed barriers; independent connection witnesses in-progress/completed status |
| `recovery_crashes_again` | First 5 chunks committed, restart and reach 8, SIGKILL again, then finish; preserve both committed sets |
| `database_crash_restart` | App killed after verified writes; owned PostgreSQL process SIGKILL + restart with the same data volume; committed data survives WAL recovery |
| `database_connection_lost` | Terminate exactly the app backend held before COMMIT; uncommitted write must not appear successful; restart app |
| `commit_ack_lost` | Proxy receives actual PostgreSQL `CommandComplete(COMMIT)` but drops it before delivery; independent connection confirms success, then app restarts |
| `corrupt_metadata_rejected`, `missing_blobs_rejected` | Real workflow refuses untrusted metadata or loss of every usable ancestor; no external sends |
| `input_drift_rejected` | Controller invocation probe: unchanged identity/dependencies plus changed payload raises before another send |
| `explicit_input_version` | Controller invocation probe: explicit upstream version produces revisions 1 and 2 and distinct invocations |

The two invocation probes are explicitly labelled as contract probes, **not**
full-graph crash trials. Whole-graph input repair/version/GC scenarios live in
the integration layer. Corrupt blobs with a valid safe ancestor are expected to
recover there; rejection tests here deliberately eliminate safe recovery.

Fault triggering uses synchronous barriers, not arbitrary sleeps. Polling is
only for dependency readiness and bounded supervision. `write.sql` occurs inside
the actual saver transaction; `write.committed` occurs after commit returns.
COMMIT-ack loss uses a plaintext PostgreSQL wire proxy on the isolated DB, not a
synthetic application exception. Provider response loss withholds the response
after its independent business ledger commit.

## Report and acceptance

Both JSON and Markdown are generated. Raw evidence is under the corresponding
`*-artifacts/<run-id>/<scenario-repeat-seed>/` directory:

- `events.jsonl`: ordered barriers, worker entries, phases and backend IDs.
- `provider.jsonl`: HTTP/query/business executions, logical identity, revision,
  frozen request, request digest and deterministic result.
- `crash-*.committed.json`, `recovered-writes.json`: independently observed
  committed results before each crash and after recovery.
- `baseline.json`, `*/result.json`, `attempts.json`, stderr and graph exports.
- `trial.json`: assertions, original counts, timing, fault witnesses and failures.

The report records the Git commit **and dirty workspace fingerprint**, Python/
platform/PostgreSQL configuration, image ID, seeds, selected/missing scenarios,
and whether source files changed during the run. Fingerprinting excludes ignored
credentials and generated reports. A changed workspace cannot receive the report's
`selected_suite_passed` flag.

| Metric | Acceptance / denominator |
|---|---|
| Recovery success and business equivalence | 100% of selected recoverable trials, not chunk count or pytest assertion count |
| Committed results lost | 0; logical task + input generation groups, content checked independently |
| Committed worker re-entries | 0; observed executor entry after each crash, not inferred from provider counts |
| Provider extra business executions | 0 for recoverable-content modes; 1 per status-only lost-response trial with marked duplicate risk |
| Payload drift interception / unsafe corruption detection | 100% of their respective negative cases; no extra sends |
| Explicit input version | Distinct durable call revisions; reported separately |
| Recovery/first-progress latency | p50, p95, max; no uncalibrated production threshold |

Timeouts, deadlocks, failed assertions and selected cases that fail setup are
retained as failed/not-run evidence. Unmeasured counters are identified explicitly;
missing measurements must not be read as a proven zero. Negative cases and explicit
version-update probes never inflate the recovery completion denominator.

Business comparison uses an explicit allowlist of whole report, frozen context,
input generation, PR/chunk results, task associations, summaries and failures.
It excludes operational statistics/run IDs, **not arbitrary fields with names
like timestamp or digest**. Evaluator unit tests protect these denominators,
percentiles and oracle rules.

Three repeats mean 57 scenario trials: 45 recoveries, 9 negative cases, and 3
version updates. Repeating seeded deterministic barriers is not an IID sample of
production failures. The report may show the conditional arithmetic
`1 - 0.05**(1/N)` for zero-failure runs, but always marks `iid_bound_applicable=false`.
No finite suite establishes universal recovery, real-provider capabilities,
host power-loss durability, or external exactly-once execution. Longer randomized
scheduling/load campaigns and real-provider sandbox contracts remain separate work.
