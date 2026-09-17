"""One case is one full trial, not one assertion or one child worker."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Scenario:
    name: str
    point: str
    provider: str = "idempotency"
    negative: bool = False
    crashes: int = 1
    versioning: bool = False

    @property
    def category(self):
        return "versioning" if self.versioning else "rejection" if self.negative else "recovery"


SCENARIOS = [
    Scenario("chunk_partial", "write.committed"),
    Scenario("pr_partial", "write.committed"),
    Scenario("worker_before_write", "worker.produced"),
    Scenario("write_before_commit", "write.sql"),
    Scenario("provider_idempotency", "provider.executed"),
    Scenario("provider_reference", "provider.executed", "reference"),
    Scenario("provider_business", "provider.executed", "business"),
    Scenario("provider_status_only", "provider.executed", "status_only"),
    Scenario("ledger_before_write", "ledger.committed"),
    Scenario("checkpoint_before_commit", "checkpoint.sql"),
    Scenario("checkpoint_after_commit", "checkpoint.committed"),
    Scenario("recovery_crashes_again", "write.committed", crashes=2),
    Scenario("database_crash_restart", "write.committed"),
    Scenario("database_connection_lost", "write.sql"),
    Scenario("commit_ack_lost", "write.sql"),
    Scenario("corrupt_metadata_rejected", "corrupt_metadata", negative=True, crashes=0),
    Scenario("missing_blobs_rejected", "missing_blobs", negative=True, crashes=0),
    Scenario("input_drift_rejected", "invocation_probe", negative=True, crashes=0),
    Scenario("explicit_input_version", "invocation_probe", crashes=0, versioning=True),
]
