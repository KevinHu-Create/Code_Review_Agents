"""Every parameter is one baseline + fault injection + independent recovery trial."""
from tests.support.recovery.driver import Trial


def test_recovery_trial(isolated_postgres, recovery_case, recovery_output, recovery_records):
    scenario, seed, repeat = recovery_case
    trial = Trial(isolated_postgres, recovery_output / f"{scenario.name}-{repeat:03d}-{seed}", scenario, seed)
    recovery_records.append(trial.record)  # Includes timeouts/assertion failures, not just successes.
    trial.run()
