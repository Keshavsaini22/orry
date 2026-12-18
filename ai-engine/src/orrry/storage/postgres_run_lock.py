"""PostgreSQL session-level advisory locks for per-run and singleton supervisor exclusion."""

from __future__ import annotations

import hashlib
import threading
from typing import Any

import psycopg

from orrry.domain.validation import validate_safe_identifier
from orrry.storage.errors import RunLockError

DEFAULT_RUN_LOCK_KEY = 0x4F525252595F5255


def derive_advisory_lock_key(namespace: str, identifier: str = "") -> int:
    """Derive a deterministic signed 64-bit PostgreSQL advisory lock key."""
    digest = hashlib.sha256(f"{namespace}:{identifier}".encode()).digest()[:8]
    return int.from_bytes(digest, byteorder="big", signed=True)


class AdvisoryRunLock:
    """Dedicated PostgreSQL session advisory lock with connection health probing."""

    def __init__(
        self,
        dsn: str,
        *,
        lock_key: int = DEFAULT_RUN_LOCK_KEY,
        resource_label: str = "global-run",
    ) -> None:
        self._dsn = dsn
        self._lock_key = lock_key
        self._resource_label = resource_label
        self._conn: psycopg.Connection[Any] | None = None
        self._thread_lock = threading.RLock()

    @classmethod
    def for_run(cls, dsn: str, run_id: str) -> AdvisoryRunLock:
        """Create a deterministic namespaced advisory lock for a single scheduled run_id."""
        safe_run = validate_safe_identifier(run_id, "run_id")
        return cls(
            dsn,
            lock_key=derive_advisory_lock_key("run", safe_run),
            resource_label=f"run:{safe_run}",
        )

    @classmethod
    def for_supervisor(cls, dsn: str) -> AdvisoryRunLock:
        """Create the singleton supervisor advisory lock."""
        return cls(
            dsn,
            lock_key=derive_advisory_lock_key("supervisor", "singleton"),
            resource_label="supervisor",
        )

    @property
    def lock_key(self) -> int:
        return self._lock_key

    @property
    def resource_label(self) -> str:
        return self._resource_label

    @property
    def is_acquired(self) -> bool:
        with self._thread_lock:
            return self._conn is not None and not self._conn.closed

    def acquire(self) -> None:
        """Acquire the session advisory lock non-blockingly or raise RunLockError."""
        with self._thread_lock:
            if self.is_acquired:
                raise RunLockError(
                    f"AdvisoryRunLock ({self._resource_label}) already held by this instance"
                )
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
                        f"Another process already holds advisory lock for {self._resource_label!r}"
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
