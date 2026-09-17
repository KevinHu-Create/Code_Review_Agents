from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from github_ai_review.persistence import FrozenRequestMismatch, SideEffectStore, request_digest


def test_side_effect_identity_is_not_a_provider_key(postgres_store) -> None:
    ledger = SideEffectStore(postgres_store)
    first = ledger.reserve(**_effect_arguments())
    ledger.mark_succeeded(first.effect_id, {"answer": 42})
    recovered = ledger.reserve(
        **_effect_arguments(
            run_id="new-run",
            idempotency_key="new-suggestion",
            reference_key="new-ref",
        )
    )
    assert recovered.effect_id == first.effect_id
    assert recovered.matched_by == "operation_key"
    assert recovered.idempotency_key == "idem"
    assert recovered.reference_key == "ref"
    assert recovered.response == {"answer": 42}
    # Identical body and provider keys do not identify a local invocation.
    other = ledger.reserve(**_effect_arguments(operation_key="another-invocation"))
    assert other.effect_id != first.effect_id
    assert other.response is None
    changed = {"request": "changed"}
    with pytest.raises(FrozenRequestMismatch):
        ledger.reserve(
            **_effect_arguments(
                frozen_request=changed,
                request_digest_value=request_digest(changed),
            )
        )


def _effect_arguments(**overrides):
    frozen = {"request": "same business operation"}
    values = {
        "provider": "test",
        "operation": "create",
        "operation_key": "invocation",
        "idempotency_key": "idem",
        "reference_key": "ref",
        "business_key": "business",
        "frozen_request": frozen,
        "request_digest_value": request_digest(frozen),
        "thread_id": "thread",
        "run_id": "run",
        "task_id": "task",
    }
    values.update(overrides)
    return values


def test_concurrent_side_effect_reservations_share_one_record(postgres_store):
    barrier = Barrier(8)
    ledger = SideEffectStore(postgres_store)

    def reserve(index):
        barrier.wait(timeout=5)
        return ledger.reserve(**_effect_arguments(run_id=f"run-{index}"))

    with ThreadPoolExecutor(max_workers=8) as executor:
        reservations = list(executor.map(reserve, range(8)))
    assert len({item.effect_id for item in reservations}) == 1
    assert sum(item.matched_by == "new" for item in reservations) == 1
    with postgres_store._connect() as connection:
        assert (
            connection.execute("SELECT attempt_count FROM side_effects").fetchone()[
                "attempt_count"
            ]
            == 8
        )


def test_late_provider_failure_cannot_downgrade_success(postgres_store):
    ledger = SideEffectStore(postgres_store)
    reservation = ledger.reserve(**_effect_arguments())
    ledger.mark_succeeded(reservation.effect_id, {"result": "accepted"})
    ledger.mark_unknown(reservation.effect_id, {"type": "late_timeout"})
    ledger.mark_provider_accepted(
        reservation.effect_id, provider_response_id="late", provider_request_id=None
    )
    recovered = ledger.reserve(**_effect_arguments(run_id="resume"))
    assert recovered.status == "succeeded"
    assert recovered.response == {"result": "accepted"}


def test_corrupted_frozen_request_fails_sha256_validation(postgres_store):
    ledger = SideEffectStore(postgres_store)
    reservation = ledger.reserve(**_effect_arguments())
    with postgres_store._connect() as connection:
        connection.execute(
            "UPDATE side_effects SET frozen_request = '{}' WHERE effect_id = %s",
            (reservation.effect_id,),
        )
    with pytest.raises(FrozenRequestMismatch):
        ledger.load(reservation.effect_id)
