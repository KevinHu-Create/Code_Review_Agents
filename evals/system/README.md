# System evaluation

This block owns crash recovery, checkpoint integrity, provider reconciliation,
input-version transitions and isolated PostgreSQL fault injection. Its existing
implementation remains in `tests/reliability` and `tests/support/recovery`;
do not duplicate it here or require an LLM judge.

See [the recovery guide](../../docs/TESTING.md).

```sh
python evals/run.py evaluate system
```

Reports stay in `reports/recovery/` for historical compatibility. Ordinary
contract-test pass counts are not measured crash-recovery rates.
