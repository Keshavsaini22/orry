"""PostgreSQL run persistence, numbered SQL migrations, advisory locks, and checkpoints."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict

from orrry.models import (
    Outcome,
    RunRequest,
    RunResult,
    RunStatus,
    UsageSummary,
    validate_safe_identifier,
)

MIGRATION_FILE_RE = re.compile(r"^(\d{3}_[A-Za-z0-9_]+)\.sql$")
# Deterministic signed 64-bit bigint key for installation-wide Phase 1 run exclusivity.
DEFAULT_RUN_LOCK_KEY = 0x4F525252595F5255
WORKFLOW_VERSION = "phase1-v1"


class PersistenceError(RuntimeError):
    """Base error for PostgreSQL persistence and locking failures."""


class MigrationError(PersistenceError):
    """Raised when numbered SQL migrations are invalid or tampered with."""


class RunConflictError(PersistenceError):
    """Raised when a run_id collides or violates lifecycle transition rules."""


class RunLockError(PersistenceError):
    """Raised when the exclusive Phase 1 run lock cannot be acquired or is lost."""


class RunRecord(BaseModel):
    """Lifecycle projection row stored in the PostgreSQL runs table."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    request: RunRequest
    request_hash: str
    profile_hash: str
    workflow_version: str
    status: RunStatus
    outcome: Outcome | None = None
    base_commit: str | None = None
    result_ref: str | None = None
    usage: UsageSummary
    created_at: datetime
    updated_at: datetime


def discover_migrations(migrations_dir: Path) -> list[tuple[str, Path, str]]:
    """Return sorted (version, path, sha256) tuples for numbered SQL migrations."""
    root = migrations_dir.resolve()
    if not root.is_dir():
        raise MigrationError(f"Migrations directory does not exist: {migrations_dir}")

    discovered: list[tuple[str, Path, str]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or not entry.is_file():
            continue
        match = MIGRATION_FILE_RE.match(entry.name)
        if not match:
            raise MigrationError(
                f"Invalid migration filename {entry.name!r}; expected NNN_name.sql"
            )
        sql_bytes = entry.read_bytes()
        sha256 = hashlib.sha256(sql_bytes).hexdigest()
        discovered.append((match.group(1), entry, sha256))
    return discovered


def apply_migrations(conn: psycopg.Connection[Any], migrations_dir: Path) -> list[str]:
    """Apply unrecorded numbered SQL migrations and verify previously applied checksums."""
    migrations = discover_migrations(migrations_dir)
    applied_now: list[str] = []

    with conn.transaction():
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version text PRIMARY KEY,
                sha256 text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        rows = conn.execute("SELECT version, sha256 FROM schema_migrations").fetchall()
        recorded = {
            row["version"] if isinstance(row, dict) else row[0]: (
                row["sha256"] if isinstance(row, dict) else row[1]
            )
            for row in rows
        }

        for version, path, sha256 in migrations:
            existing_hash = recorded.get(version)
            if existing_hash is not None:
                if existing_hash != sha256:
                    raise MigrationError(
                        f"Migration {version!r} checksum mismatch: "
                        f"expected {existing_hash}, found {sha256}"
                    )
                continue

            sql = path.read_text(encoding="utf-8")
            conn.execute(sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, sha256) VALUES (%s, %s)",
                (version, sha256),
            )
            applied_now.append(version)

    return applied_now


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


def _row_to_run_record(row: dict[str, Any]) -> RunRecord:
    raw_request = row["request"]
    if isinstance(raw_request, str):
        raw_request = json.loads(raw_request)
    raw_usage = row["usage"]
    if isinstance(raw_usage, str):
        raw_usage = json.loads(raw_usage)

    return RunRecord(
        run_id=row["run_id"],
        request=RunRequest.model_validate(raw_request),
        request_hash=row["request_hash"],
        profile_hash=row["profile_hash"],
        workflow_version=row["workflow_version"],
        status=RunStatus(row["status"]),
        outcome=Outcome(row["outcome"]) if row["outcome"] is not None else None,
        base_commit=row["base_commit"],
        result_ref=row["result_ref"],
        usage=UsageSummary.model_validate(raw_usage),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class RunStore:
    """CRUD and lifecycle projection operations over the PostgreSQL runs table."""

    def __init__(self, conn: psycopg.Connection[dict[str, Any]]) -> None:
        self._conn = conn
        self._lock = threading.RLock()

    def create_run(
        self,
        request: RunRequest,
        *,
        profile_hash: str,
        workflow_version: str = WORKFLOW_VERSION,
        base_commit: str | None = None,
    ) -> RunRecord:
        request_hash = request.canonical_hash()
        request_payload = request.model_dump(mode="json")
        usage_payload = UsageSummary().model_dump(mode="json")

        with self._lock, self._conn.transaction():
            row = self._conn.execute(
                """
                INSERT INTO runs (
                    run_id, request, request_hash, profile_hash, workflow_version,
                    status, base_commit, usage
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id) DO NOTHING
                RETURNING *
                """,
                (
                    request.run_id,
                    Jsonb(request_payload),
                    request_hash,
                    profile_hash,
                    workflow_version,
                    RunStatus.RUNNING.value,
                    base_commit,
                    Jsonb(usage_payload),
                ),
            ).fetchone()

            if row is not None:
                return _row_to_run_record(row)

            existing = self.get_run(request.run_id)
            if existing is None:
                raise PersistenceError(f"Failed to create or fetch run {request.run_id!r}")
            if existing.request_hash != request_hash or existing.profile_hash != profile_hash:
                raise RunConflictError(
                    f"Run {request.run_id!r} already exists with different request or profile hash"
                )
            raise RunConflictError(
                f"Run {request.run_id!r} already exists with status {existing.status.value}; "
                "use resume instead"
            )

    def get_run(self, run_id: str) -> RunRecord | None:
        safe_run = validate_safe_identifier(run_id, "run_id")
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE run_id = %s",
                (safe_run,),
            ).fetchone()
        return _row_to_run_record(row) if row is not None else None

    def update_run(
        self,
        run_id: str,
        *,
        status: RunStatus,
        outcome: Outcome | None = None,
        base_commit: str | None = None,
        result_ref: str | None = None,
        usage: UsageSummary | None = None,
    ) -> RunRecord:
        safe_run = validate_safe_identifier(run_id, "run_id")
        with self._lock, self._conn.transaction():
            row = self._conn.execute(
                """
                UPDATE runs
                SET status = %s,
                    outcome = COALESCE(%s, outcome),
                    base_commit = COALESCE(%s, base_commit),
                    result_ref = COALESCE(%s, result_ref),
                    usage = COALESCE(%s, usage),
                    updated_at = now()
                WHERE run_id = %s
                RETURNING *
                """,
                (
                    status.value,
                    outcome.value if outcome is not None else None,
                    base_commit,
                    result_ref,
                    Jsonb(usage.model_dump(mode="json")) if usage is not None else None,
                    safe_run,
                ),
            ).fetchone()
        if row is None:
            raise PersistenceError(f"Run not found: {safe_run!r}")
        return _row_to_run_record(row)

    def abandon_run(self, run_id: str) -> RunRecord:
        """Mark an active or interrupted run as CANCELLED."""
        safe_run = validate_safe_identifier(run_id, "run_id")
        with self._lock, self._conn.transaction():
            existing = self.get_run(safe_run)
            if existing is None:
                raise PersistenceError(f"Run not found: {safe_run!r}")
            if existing.status not in (RunStatus.RUNNING, RunStatus.INTERRUPTED):
                raise RunConflictError(
                    f"Cannot abandon run {safe_run!r} in terminal status {existing.status.value}"
                )
            return self.update_run(
                safe_run,
                status=RunStatus.CANCELLED,
                outcome=Outcome.CANCELLED,
            )

    def reconcile_terminal_run(
        self,
        result: RunResult,
        *,
        result_ref: str,
    ) -> RunRecord:
        """Repair a stale run projection from a persisted terminal RunResult."""
        terminal_status = (
            RunStatus.CANCELLED
            if result.outcome == Outcome.CANCELLED
            else (RunStatus.FAILED if result.outcome == Outcome.FAILED else RunStatus.COMPLETED)
        )
        return self.update_run(
            result.run_id,
            status=terminal_status,
            outcome=result.outcome,
            base_commit=result.base_commit,
            result_ref=result_ref,
            usage=result.usage,
        )


def open_dict_connection(dsn: str) -> psycopg.Connection[dict[str, Any]]:
    """Open a synchronous psycopg connection returning dict rows."""
    return psycopg.connect(dsn, row_factory=dict_row)


@contextmanager
def open_checkpointer(dsn: str) -> Iterator[PostgresSaver]:
    """Open a LangGraph PostgresSaver backed by PostgreSQL."""
    with PostgresSaver.from_conn_string(dsn) as saver:
        yield saver


def setup_database(dsn: str, migrations_dir: Path) -> list[str]:
    """Apply numbered SQL migrations and initialize LangGraph checkpoint tables."""
    with open_dict_connection(dsn) as conn:
        applied = apply_migrations(conn, migrations_dir)
    with open_checkpointer(dsn) as saver:
        saver.setup()
    return applied
