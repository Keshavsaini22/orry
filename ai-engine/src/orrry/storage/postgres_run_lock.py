"""PostgreSQL session-level advisory lock enforcing single-run exclusivity."""

from __future__ import annotations

import threading
from typing import Any

import psycopg

from orrry.storage.errors import RunLockError

DEFAULT_RUN_LOCK_KEY = 0x4F525252595F5255


class AdvisoryRunLock:
    """Dedicated PostgreSQL session advisory lock for one active Phase 1 run."""

    def __init__(self, dsn: str, *, lock_key: int = DEFAULT_RUN_LOCK_KEY) -> None:
        self._dsn = dsn
        self._lock_key = lock_key
        self._conn: psycopg.Connection[Any] | None = None
        self._thread_lock = threading.RLock()

    @property
    def is_acquired(self) -> bool:
        with self._thread_lock:
            return self._conn is not None and not self._conn.closed

    def acquire(self) -> None:
        """Acquire the session advisory lock non-blockingly or raise RunLockError."""
        with self._thread_lock:
            if self.is_acquired:
                raise RunLockError("AdvisoryRunLock already held by this instance")
            conn = psycopg.connect(self._dsn, autocommit=True)
            try:
                row = conn.execute(
                    "SELECT pg_try_advisory_lock(%s)",
                    (self._lock_key,),
                ).fetchone()
                acquired = bool(row[0]) if row is not None else False
                if not acquired:
                    conn.close()
                    raise RunLockError(
                        "Another active run or exclusive operation already holds the run lock"
                    )
                self._conn = conn
            except Exception:
                if not conn.closed:
                    conn.close()
                raise

    def is_healthy(self) -> bool:
        """Verify the lock session connection is still alive."""
        with self._thread_lock:
            if self._conn is None or self._conn.closed:
                return False
            try:
                row = self._conn.execute("SELECT 1").fetchone()
                return row is not None and row[0] == 1
            except psycopg.Error:
                return False

    def release(self) -> None:
        """Unlock and close the dedicated lock connection cleanly."""
        with self._thread_lock:
            conn = self._conn
            self._conn = None
            if conn is None:
                return
            try:
                if not conn.closed:
                    conn.execute("SELECT pg_advisory_unlock(%s)", (self._lock_key,))
            except psycopg.Error:
                pass
            finally:
                if not conn.closed:
                    conn.close()

    def __enter__(self) -> AdvisoryRunLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()
