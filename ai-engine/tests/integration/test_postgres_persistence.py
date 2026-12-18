"""Integration tests against real PostgreSQL (Docker Compose)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import TypedDict

import psycopg
import pytest
import yaml
from langgraph.graph import END, START, StateGraph

from orrry.app.cli import EXIT_OK, EXIT_PERSISTENCE_ERROR, main
from orrry.domain import (
    Outcome,
    ReproductionStatus,
    RunRequest,
    RunResult,
    RunStatus,
    UsageSummary,
)
from orrry.storage import (
    AdvisoryRunLock,
    MigrationError,
    PostgresRunRepository,
    RunConflictError,
    RunLockError,
    apply_migrations,
    connect_postgres_dict_rows,
    open_langgraph_postgres_checkpointer,
    setup_database,
)

DEFAULT_TEST_DSN = "postgresql://orrry:orrry_local_dev@localhost:5433/orrry"
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


def _get_test_dsn() -> str:
    dsn = os.environ.get("ORRRY_TEST_DATABASE_DSN", DEFAULT_TEST_DSN)
    try:
        with psycopg.connect(dsn, connect_timeout=2) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error as exc:
        pytest.skip(f"PostgreSQL integration database unavailable ({dsn}): {exc}")
    return dsn


@pytest.fixture
def pg_dsn() -> str:
    dsn = _get_test_dsn()
    with connect_postgres_dict_rows(dsn) as conn, conn.transaction():
        conn.execute(
            "DROP TABLE IF EXISTS jobs, runs, schema_migrations, "
            "checkpoints, checkpoint_blobs, checkpoint_writes, checkpoint_migrations CASCADE"
        )
    return dsn


def _sample_request(run_id: str = "run-pg-001", title: str = "Race condition") -> RunRequest:
    return RunRequest.model_validate(
        {
            "schema_version": 1,
            "run_id": run_id,
            "repository_id": "sample-service",
            "issue": {
                "id": "BUG-101",
                "title": title,
                "description": "Two concurrent calls corrupt balance",
            },
        }
    )


def test_migrations_are_idempotent_and_detect_tampering(pg_dsn: str, tmp_path: Path) -> None:
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    sql_text = (MIGRATIONS_DIR / "001_runs.sql").read_text(encoding="utf-8")
    (mig_dir / "001_runs.sql").write_text(sql_text, encoding="utf-8")

    with connect_postgres_dict_rows(pg_dsn) as conn:
        assert apply_migrations(conn, mig_dir) == ["001_runs"]
        assert apply_migrations(conn, mig_dir) == []

        (mig_dir / "001_runs.sql").write_text(sql_text + "\n-- edited\n", encoding="utf-8")
        with pytest.raises(MigrationError, match="checksum mismatch"):
            apply_migrations(conn, mig_dir)


def test_advisory_run_lock_enforces_mutual_exclusion(pg_dsn: str) -> None:
    lock1 = AdvisoryRunLock(pg_dsn)
    lock2 = AdvisoryRunLock(pg_dsn)

    lock1.acquire()
    try:
        assert lock1.is_healthy() is True
        with pytest.raises(RunLockError):
            lock2.acquire()
    finally:
        lock1.release()

    assert lock1.is_healthy() is False
    lock2.acquire()
    lock2.release()


def test_run_store_lifecycle_conflicts_and_reconciliation(pg_dsn: str) -> None:
    setup_database(pg_dsn, MIGRATIONS_DIR)
    profile_hash = "d" * 64
    req = _sample_request("run-pg-1")

    with connect_postgres_dict_rows(pg_dsn) as conn:
        store = PostgresRunRepository(conn)
        created = store.create_run(req, profile_hash=profile_hash, base_commit="a" * 40)
        assert created.status == RunStatus.RUNNING
        assert created.base_commit == "a" * 40

        # Same ID + same payload rejected with guidance to resume
        with pytest.raises(RunConflictError, match="use resume"):
            store.create_run(req, profile_hash=profile_hash)

        # Same ID + different payload rejected
        altered = _sample_request("run-pg-1", title="Modified title")
        with pytest.raises(RunConflictError, match="different request"):
            store.create_run(altered, profile_hash=profile_hash)

        # Reconcile stale RUNNING row from terminal result
        terminal = RunResult(
            run_id="run-pg-1",
            issue_id="BUG-101",
            repository_id="sample-service",
            outcome=Outcome.RESEARCH_COMPLETED,
            summary="Could not reproduce",
            base_commit="a" * 40,
            reproduction_status=ReproductionStatus.NOT_REPRODUCED,
            usage=UsageSummary(model_calls=2, tool_calls=5),
        )
        reconciled = store.reconcile_terminal_run(terminal, result_ref="result.json")
        assert reconciled.status == RunStatus.COMPLETED
        assert reconciled.outcome == Outcome.RESEARCH_COMPLETED
        assert reconciled.result_ref == "result.json"
        assert reconciled.usage.tool_calls == 5


class _GraphState(TypedDict):
    steps: list[str]
    finished: bool


def test_langgraph_postgres_saver_crash_and_resume(pg_dsn: str) -> None:
    setup_database(pg_dsn, MIGRATIONS_DIR)
    executions: list[str] = []
    crash_flag = {"crash": True}

    def init_node(state: _GraphState) -> dict[str, object]:
        executions.append("init")
        return {"steps": [*state["steps"], "init"]}

    def investigate_node(state: _GraphState) -> dict[str, object]:
        executions.append("investigate")
        if crash_flag["crash"]:
            raise RuntimeError("boom during investigation")
        return {"steps": [*state["steps"], "investigate"], "finished": True}

    def build_graph(saver):
        builder = StateGraph(_GraphState)
        builder.add_node("init", init_node)
        builder.add_node("investigate", investigate_node)
        builder.add_edge(START, "init")
        builder.add_edge("init", "investigate")
        builder.add_edge("investigate", END)
        return builder.compile(checkpointer=saver)

    config = {"configurable": {"thread_id": "run-pg-graph-1"}}

    # First process crashes mid-graph
    with open_langgraph_postgres_checkpointer(pg_dsn) as saver1:
        graph1 = build_graph(saver1)
        with pytest.raises(RuntimeError, match="boom during investigation"):
            graph1.invoke({"steps": [], "finished": False}, config=config)

    assert executions == ["init", "investigate"]

    # Fresh connection / process resumes from PostgreSQL checkpoint without rerunning init
    crash_flag["crash"] = False
    with open_langgraph_postgres_checkpointer(pg_dsn) as saver2:
        graph2 = build_graph(saver2)
        final_state = graph2.invoke(None, config=config)

    assert final_state["finished"] is True
    assert final_state["steps"] == ["init", "investigate"]
    assert executions == ["init", "investigate", "investigate"]


def test_cli_migrate_status_and_abandon_end_to_end(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)
    cfg_path = tmp_path / "engine.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"migrations_dir": str(MIGRATIONS_DIR)}),
        encoding="utf-8",
    )

    out = io.StringIO()
    err = io.StringIO()
    assert main(["--config", str(cfg_path), "migrate"], stdout=out, stderr=err) == EXIT_OK
    migrate_out = json.loads(out.getvalue())
    assert migrate_out["applied_migrations"] == ["001_runs", "002_jobs"]
    assert migrate_out["checkpointer_ready"] is True

    # Seed a RUNNING run
    with connect_postgres_dict_rows(pg_dsn) as conn:
        PostgresRunRepository(conn).create_run(_sample_request("run-cli-1"), profile_hash="e" * 64)

    out2 = io.StringIO()
    err2 = io.StringIO()
    assert (
        main(
            ["--config", str(cfg_path), "status", "--run-id", "run-cli-1"],
            stdout=out2,
            stderr=err2,
        )
        == EXIT_OK
    )
    status_out = json.loads(out2.getvalue())
    assert status_out["status"] == "RUNNING"

    # Abandon fails closed if another run lock is held
    with AdvisoryRunLock(pg_dsn):
        out_locked = io.StringIO()
        err_locked = io.StringIO()
        locked_code = main(
            ["--config", str(cfg_path), "abandon", "--run-id", "run-cli-1"],
            stdout=out_locked,
            stderr=err_locked,
        )
        assert locked_code == EXIT_PERSISTENCE_ERROR

    out3 = io.StringIO()
    err3 = io.StringIO()
    assert (
        main(
            ["--config", str(cfg_path), "abandon", "--run-id", "run-cli-1"],
            stdout=out3,
            stderr=err3,
        )
        == EXIT_OK
    )
    abandon_out = json.loads(out3.getvalue())
    assert abandon_out["status"] == "CANCELLED"
    assert abandon_out["outcome"] == "CANCELLED"
