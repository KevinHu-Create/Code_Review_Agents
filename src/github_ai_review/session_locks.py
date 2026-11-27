"""Multiplex PostgreSQL advisory locks without a connection per waiting worker.

Only lock/unlock SQL is serialized, never the protected work. Local ownership
tracking is essential: PostgreSQL exclusive session locks are reentrant, but
two local workers must not both execute the same side effect. Shared reader
leases are reference-counted and remain held until the last reader leaves.
"""
from __future__ import annotations

from contextlib import contextmanager
import threading
import time

import psycopg

from github_ai_review.admission import admission_wait, check_cancelled


class SessionLocks:
    def __init__(self, conninfo: str):
        self._conninfo = conninfo
        self._mutex = threading.RLock()
        self._connection = None
        self._holders: dict[tuple[int, bool], int] = {}
        self._closed = False

    def close(self):
        with self._mutex:
            self._closed = True
            # A timed-out worker may still be in network I/O. Preserve its
            # guard until it exits, as a dedicated per-worker session did.
            if self._connection is not None and not self._holders:
                self._connection.close()

    def _connect(self):
        if self._closed:
            raise psycopg.OperationalError("Advisory-lock owner is closed")
        if self._connection is None or self._connection.closed:
            # Never silently reconnect and pretend active guards survived.
            if self._holders:
                raise psycopg.OperationalError("Advisory-lock session lost with active guards")
            self._connection = psycopg.connect(
                self._conninfo, autocommit=True, connect_timeout=5,
                application_name="github_ai_review_session_locks",
            )
        return self._connection

    def _acquire(self, key: int, shared: bool):
        with self._mutex:
            connection = self._connect()
            identity = (key, shared)
            if (key, not shared) in self._holders:
                return None
            if identity in self._holders and not shared:
                return None  # Do not exploit PostgreSQL session reentrancy.
            try:
                if identity in self._holders:
                    connection.execute("SELECT 1")  # Detect a lost reader session.
                else:
                    query = ("SELECT pg_try_advisory_lock_shared(%s)" if shared
                             else "SELECT pg_try_advisory_lock(%s)")
                    if not connection.execute(query, (key,)).fetchone()[0]:
                        return None
                self._holders[identity] = self._holders.get(identity, 0) + 1
                return connection
            except BaseException:
                connection.close()
                raise

    def _release(self, key: int, shared: bool, connection):
        with self._mutex:
            identity = (key, shared)
            count = self._holders[identity] - 1
            if count:
                self._holders[identity] = count
            else:
                del self._holders[identity]
            try:
                if connection is not self._connection or connection.closed:
                    raise psycopg.OperationalError("Advisory-lock session lost during protected work")
                if count:
                    connection.execute("SELECT 1")
                else:
                    query = ("SELECT pg_advisory_unlock_shared(%s)" if shared
                             else "SELECT pg_advisory_unlock(%s)")
                    if not connection.execute(query, (key,)).fetchone()[0]:
                        raise psycopg.OperationalError("Advisory lock disappeared during protected work")
            except BaseException:
                connection.close()
                raise

            finally:
                if self._closed and not self._holders:
                    connection.close()

    @contextmanager
    def exclusive(self, key: int):
        connection = self._acquire(key, False)
        try:
            yield connection is not None
        finally:
            if connection is not None:
                self._release(key, False, connection)

    @contextmanager
    def shared(self, key: int):
        # GC uses a brief exclusive transaction lock. Wait outside _mutex so
        # unrelated lock releases cannot deadlock behind this reader.
        with admission_wait():
            while True:
                check_cancelled()
                connection = self._acquire(key, True)
                if connection is not None:
                    break
                time.sleep(.05)
        try:
            yield
        finally:
            self._release(key, True, connection)
