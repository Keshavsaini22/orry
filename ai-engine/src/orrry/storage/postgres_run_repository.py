"""PostgreSQL runs projection repository and LangGraph PostgresSaver helpers."""

from __future__ import annotations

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

from orrry.domain.run_contracts import Outcome, RunRequest, RunResult, RunStatus, UsageSummary
from orrry.storage.errors import PersistenceError, RunConflictError
from orrry.storage.postgres_migrations import apply_migrations

WORKFLOW_VERSION = "phase1-v1"


class RunRecord(BaseModel):
    """Typed row projection from the PostgreSQL `runs` table."""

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


def row_to_run_record(row: dict[str, Any]) -> RunRecord:
    """Map a PostgreSQL dict row from `runs` into a validated RunRecord."""
    return RunRecord(
        run_id=row["run_id"],
        request=RunRequest.model_validate(row["request"]),
        request_hash=row["request_hash"],
        profile_hash=row["profile_hash"],
        workflow_version=row["workflow_version"],
        status=RunStatus(row["status"]),
        outcome=Outcome(row["outcome"]) if row["outcome"] is not None else None,
        base_commit=row["base_commit"],
        result_ref=row["result_ref"],
        usage=UsageSummary.model_validate(row["usage"] or {}),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class PostgresRunRepository:
    """Thread-safe persistence operations for the Phase 1 `runs` projection table."""

    def __init__(self, conn: psycopg.Connection[dict[str, Any]]) -> None:
        self._conn = conn
        self._lock = threading.RLock()

    def create_run(
        self,
        request: RunRequest,
        *,
        profile_hash: str,
        base_commit: str | None = None,
        workflow_version: str = WORKFLOW_VERSION,
    ) -> RunRecord:
        """Insert a new RUNNING run row or fail closed on duplicate/conflicting run_id."""
        request_payload = request.model_dump(mode="json")
        request_hash = request.canonical_hash()
        usage_payload = UsageSummary().model_dump(mode="json")

        with self._lock:
            with self._conn.transaction():
                row = self._conn.execute(
                    """
                    INSERT INTO runs (
                        run_id,
                        request,
                        request_hash,
                        profile_hash,
                        workflow_version,
                        status,
                        base_commit,
                        usage
                    )
                    VALUES (%s, %s, %s, %s, %s, 'RUNNING', %s, %s)
                    ON CONFLICT (run_id) DO NOTHING
                    RETURNING *
                    """,
                    (
                        request.run_id,
                        Jsonb(request_payload),
                        request_hash,
                        profile_hash,
                        workflow_version,
                        base_commit,
                        Jsonb(usage_payload),
                    ),
                ).fetchone()

            if row is None:
                existing = self._conn.execute(
                    "SELECT status, request_hash, profile_hash FROM runs WHERE run_id = %s",
                    (request.run_id,),
                ).fetchone()
                if existing is None:
                    raise PersistenceError(f"Failed to insert or load run {request.run_id!r}")
                if (
                    existing["request_hash"] == request_hash
                    and existing["profile_hash"] == profile_hash
                ):
                    raise RunConflictError(
                        f"Run {request.run_id!r} already exists (status={existing['status']}); "
                        "use resume instead"
                    )
                raise RunConflictError(
                    f"Run {request.run_id!r} already exists with a different request "
                    "or repository profile"
                )
            return row_to_run_record(row)

    def has_scheduled_job(self, run_id: str) -> bool:
        """Return True if the `jobs` table exists and contains a row for run_id."""
        with self._lock, self._conn.transaction():
            reg = self._conn.execute("SELECT to_regclass('jobs') AS tbl").fetchone()
            if not reg or reg["tbl"] is None:
                return False
            row = self._conn.execute(
                "SELECT 1 FROM jobs WHERE run_id = %s",
                (run_id,),
            ).fetchone()
            return row is not None

    def has_active_scheduled_jobs(self) -> bool:
        """Return True if any job row is currently RUNNING or RECOVERING."""
        with self._lock, self._conn.transaction():
            reg = self._conn.execute("SELECT to_regclass('jobs') AS tbl").fetchone()
            if not reg or reg["tbl"] is None:
                return False
            row = self._conn.execute(
                "SELECT 1 FROM jobs WHERE status IN ('RUNNING', 'RECOVERING') LIMIT 1"
            ).fetchone()
            return row is not None

    def get_run(self, run_id: str) -> RunRecord | None:
        """Fetch a persisted run record by run_id, or return None if absent."""
        with self._lock, self._conn.transaction():
            row = self._conn.execute(
                "SELECT * FROM runs WHERE run_id = %s",
                (run_id,),
            ).fetchone()
            return row_to_run_record(row) if row is not None else None

    def update_run(
        self,
        run_id: str,
        *,
        status: RunStatus | None = None,
        outcome: Outcome | None = None,
        base_commit: str | None = None,
        result_ref: str | None = None,
        usage: UsageSummary | None = None,
    ) -> RunRecord:
        """Update selected lifecycle fields for an existing run row."""
        with self._lock:
            with self._conn.transaction():
                row = self._conn.execute(
                    """
                    UPDATE runs
                    SET
                        status = COALESCE(%s, status),
                        outcome = COALESCE(%s, outcome),
                        base_commit = COALESCE(%s, base_commit),
                        result_ref = COALESCE(%s, result_ref),
                        usage = COALESCE(%s, usage),
                        updated_at = now()
                    WHERE run_id = %s
                    RETURNING *
                    """,
                    (
                        status.value if status is not None else None,
                        outcome.value if outcome is not None else None,
                        base_commit,
                        result_ref,
                        Jsonb(usage.model_dump(mode="json")) if usage is not None else None,
                        run_id,
                    ),
                ).fetchone()
            if row is None:
                raise PersistenceError(f"Run {run_id!r} not found")
            return row_to_run_record(row)

    def abandon_run(self, run_id: str) -> RunRecord:
        """Mark an unscheduled RUNNING or INTERRUPTED historical run as CANCELLED."""
        with self._lock:
            if self.has_scheduled_job(run_id):
                raise RunConflictError(
                    f"Run {run_id!r} is managed by the durable scheduler; "
                    "use job cancellation instead of legacy abandon"
                )
            with self._conn.transaction():
                row = self._conn.execute(
                    """
                    UPDATE runs
                    SET status = 'CANCELLED', outcome = 'CANCELLED', updated_at = now()
                    WHERE run_id = %s AND status IN ('RUNNING', 'INTERRUPTED')
                    RETURNING *
                    """,
                    (run_id,),
                ).fetchone()
            if row is None:
                existing = self.get_run(run_id)
                if existing is None:
                    raise PersistenceError(f"Run {run_id!r} not found")
                raise RunConflictError(
                    f"Run {run_id!r} is in terminal status {existing.status.value} "
                    "and cannot be abandoned"
                )
            return row_to_run_record(row)

    def reconcile_terminal_run(self, result: RunResult, *, result_ref: str) -> RunRecord:
        """Reconcile a persisted run row to match a durable terminal RunResult."""
        if result.outcome == Outcome.CANCELLED:
            terminal_status = RunStatus.CANCELLED
        elif result.outcome == Outcome.FAILED:
            terminal_status = RunStatus.FAILED
        else:
            terminal_status = RunStatus.COMPLETED

        return self.update_run(
            result.run_id,
            status=terminal_status,
            outcome=result.outcome,
            base_commit=result.base_commit,
            result_ref=result_ref,
            usage=result.usage,
        )


def connect_postgres_dict_rows(dsn: str) -> psycopg.Connection[dict[str, Any]]:
    """Open a synchronous psycopg connection returning dictionary rows."""
    return psycopg.connect(dsn, row_factory=dict_row, autocommit=True)


@contextmanager
def open_langgraph_postgres_checkpointer(dsn: str) -> Iterator[PostgresSaver]:
    """Open a LangGraph PostgresSaver backed by PostgreSQL."""
    with PostgresSaver.from_conn_string(dsn) as saver:
        yield saver


def setup_database(dsn: str, migrations_dir: Path) -> list[str]:
    """Apply numbered SQL migrations and initialize LangGraph checkpoint tables."""
    with connect_postgres_dict_rows(dsn) as conn:
        applied = apply_migrations(conn, migrations_dir)
    with open_langgraph_postgres_checkpointer(dsn) as saver:
        saver.setup()
    return applied
