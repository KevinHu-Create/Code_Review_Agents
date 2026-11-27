"""Real PostgreSQL lock scalability and exclusivity, without provider calls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import threading

import psycopg
import pytest

from github_ai_review.session_locks import SessionLocks


def test_hundreds_of_active_guards_use_one_session_not_one_connection_each(postgres_store):
    locks = postgres_store._session_locks
    with ExitStack() as stack:
        for key in range(250):
            assert stack.enter_context(locks.exclusive(key))
            stack.enter_context(locks.shared(1000))
        pid = locks._connection.info.backend_pid
        with postgres_store._connect() as connection:
            row = connection.execute(
                "SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND pid = %s", (pid,),
            ).fetchone()
            assert row["n"] == 251
            assert not connection.execute("SELECT pg_try_advisory_xact_lock(1000) AS ok").fetchone()["ok"]
        assert locks._holders[(1000, True)] == 250
    assert not locks._holders
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT pg_try_advisory_xact_lock(1000) AS ok").fetchone()["ok"]


def test_exclusive_guards_block_local_reentrancy_and_other_sessions(postgres_store):
    first = postgres_store._session_locks
    other = SessionLocks(postgres_store._pool.conninfo)
    try:
        with first.exclusive(1) as acquired:
            assert acquired
            with first.exclusive(1) as same_process:
                assert not same_process
            with other.exclusive(1) as other_session:
                assert not other_session
            with other.exclusive(2) as independent:
                assert independent
        with other.exclusive(1) as released:
            assert released
    finally:
        other.close()


def test_nested_readers_keep_gc_blocked_until_the_last_reader_leaves(postgres_store):
    locks = postgres_store._session_locks
    with locks.shared(1000):
        with locks.shared(1000):
            assert locks._holders[(1000, True)] == 2
        with postgres_store._connect() as connection:
            assert not connection.execute("SELECT pg_try_advisory_xact_lock(1000) AS ok").fetchone()["ok"]
    with postgres_store._connect() as connection:
        assert connection.execute("SELECT pg_try_advisory_xact_lock(1000) AS ok").fetchone()["ok"]


def test_waiting_reader_does_not_block_unrelated_unlocks(postgres_store, monkeypatch):
    locks = postgres_store._session_locks
    waiting = threading.Event()
    original = locks._acquire

    def observed(key, shared):
        result = original(key, shared)
        if key == 2 and result is None:
            waiting.set()
        return result

    monkeypatch.setattr(locks, "_acquire", observed)

    def reader():
        with locks.shared(2):
            return True

    with ThreadPoolExecutor(max_workers=1) as pool:
        with postgres_store._connect() as connection:
            connection.execute("SELECT pg_advisory_xact_lock(2)")
            with locks.exclusive(1) as acquired:
                assert acquired
                future = pool.submit(reader)
                assert waiting.wait(5)
            assert not future.done()
            assert connection.execute("SELECT pg_try_advisory_xact_lock(1) AS ok").fetchone()["ok"]
        assert future.result(timeout=5)


def test_lost_session_is_not_silently_replaced_under_active_guards(postgres_store):
    locks = postgres_store._session_locks
    one, two = locks.exclusive(1), locks.exclusive(2)
    assert one.__enter__() and two.__enter__()
    pid = locks._connection.info.backend_pid
    with postgres_store._connect() as connection:
        connection.execute("SELECT pg_terminate_backend(%s)", (pid,))
    with pytest.raises(psycopg.OperationalError):
        with locks.exclusive(3):
            pytest.fail("A broken session must not acquire a new guard")
    with pytest.raises(psycopg.OperationalError, match="session lost"):
        with locks.exclusive(4):
            pytest.fail("No reconnect while old guards remain active")
    with pytest.raises(psycopg.OperationalError, match="session lost"):
        one.__exit__(None, None, None)
    with pytest.raises(psycopg.OperationalError, match="session lost"):
        two.__exit__(None, None, None)
    with locks.exclusive(1) as acquired:
        assert acquired
        assert locks._connection.info.backend_pid != pid


def test_close_does_not_release_a_still_running_workers_guard(postgres_store):
    locks = SessionLocks(postgres_store._pool.conninfo)
    guard = locks.exclusive(7)
    assert guard.__enter__()
    locks.close()
    with postgres_store._session_locks.exclusive(7) as acquired:
        assert not acquired
    guard.__exit__(None, None, None)
    assert locks._connection.closed
    with postgres_store._session_locks.exclusive(7) as acquired:
        assert acquired
