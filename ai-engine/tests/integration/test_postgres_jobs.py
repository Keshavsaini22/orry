"""Integration tests against real PostgreSQL for Phase 2 Milestone 1 scheduling."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
import yaml

from orrry.app import JobService, RunOrchestrator
from orrry.config import EngineConfig, load_repository_profile
from orrry.domain import (
    JobStatus,
    Outcome,
    ReproductionStatus,
    RunRequest,
    RunResult,
    RunStatus,
    UsageSummary,
)
from orrry.storage import (
    JobTransitionError,
    OwnershipLostError,
    PostgresJobRepository,
    PostgresRunRepository,
    RunConflictError,
    apply_migrations,
    connect_postgres_dict_rows,
    setup_database,
)

DEFAULT_TEST_DSN = "postgresql://orrry:orrry_local_dev@localhost:5433/orrry"
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
PINNED_IMAGE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"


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


def _sample_request(run_id: str = "run-job-001", title: str = "Race bug") -> RunRequest:
    return RunRequest.model_validate(
        {
            "schema_version": 1,
            "run_id": run_id,
            "repository_id": "sample-service",
            "issue": {
                "id": "BUG-201",
                "title": title,
                "description": "Concurrent booking triggers duplicate write",
            },
        }
    )


def _setup_service(tmp_path: Path, dsn: str, monkeypatch: pytest.MonkeyPatch) -> JobService:
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    (profiles_dir / "sample-service.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "repository_id": "sample-service",
                "remote": "https://gitlab.example.com/team/sample-service.git",
                "base_branch": "main",
                "runtime_image": PINNED_IMAGE,
                "checks": [{"name": "unit", "argv": ["node", "--test"], "required": True}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ORRRY_DATABASE_DSN", dsn)
    cfg = EngineConfig(
        artifacts_dir=tmp_path / "artifacts",
        workspaces_dir=tmp_path / "workspaces",
        profiles_dir=profiles_dir,
        migrations_dir=MIGRATIONS_DIR,
    )
    return JobService(cfg)


def test_migration_preserves_historical_runs_and_enforces_pending_constraints(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Apply only 001_runs first to simulate historical Phase 1 data
    mig1 = tmp_path / "mig1"
    mig1.mkdir()
    (mig1 / "001_runs.sql").write_text(
        (MIGRATIONS_DIR / "001_runs.sql").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    svc = _setup_service(tmp_path, pg_dsn, monkeypatch)
    _, real_profile_hash = load_repository_profile(svc.config.profiles_dir, "sample-service")
    with connect_postgres_dict_rows(pg_dsn) as conn:
        assert apply_migrations(conn, mig1) == ["001_runs"]
        hist_req = _sample_request("hist-run-1")
        PostgresRunRepository(conn).create_run(hist_req, profile_hash=real_profile_hash)

    # Apply full Phase 2 migrations (including 002_jobs)
    applied = setup_database(pg_dsn, MIGRATIONS_DIR)
    assert applied == ["002_jobs"]

    run_rec, job_rec = svc.get_status("hist-run-1")
    assert run_rec.status == RunStatus.RUNNING
    assert job_rec is None

    # Submitting with same run_id as a historical Phase 1 run is rejected
    with pytest.raises(RunConflictError, match="historical"):
        svc.submit(hist_req)

    # Check constraints forbid stranded PENDING rows with cancel/worker/exhausted attempts
    with connect_postgres_dict_rows(pg_dsn) as conn:
        repo = PostgresJobRepository(conn)
        res = repo.submit_run_and_job(
            _sample_request("chk-1"), profile_hash="b" * 64, max_attempts=2
        )
        assert res.job.status == JobStatus.PENDING
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute("UPDATE jobs SET cancel_requested_at = now() WHERE run_id = 'chk-1'")
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute("UPDATE jobs SET execution_generation = 2 WHERE run_id = 'chk-1'")


def test_concurrent_duplicate_submit_and_hash_mismatch(pg_dsn: str) -> None:
    setup_database(pg_dsn, MIGRATIONS_DIR)
    req = _sample_request("run-dup-1")
    profile_hash = "c" * 64

    def _submit_one(_: int) -> bool:
        with connect_postgres_dict_rows(pg_dsn) as conn:
            res = PostgresJobRepository(conn).submit_run_and_job(req, profile_hash=profile_hash)
            return res.created

    with ThreadPoolExecutor(max_workers=8) as pool:
        created_flags = list(pool.map(_submit_one, range(8)))

    assert sum(1 for c in created_flags if c) == 1
    assert sum(1 for c in created_flags if not c) == 7

    with connect_postgres_dict_rows(pg_dsn) as conn:
        repo = PostgresJobRepository(conn)
        # Same inputs remain idempotent
        dup = repo.submit_run_and_job(req, profile_hash=profile_hash)
        assert dup.created is False
        assert dup.run.status == RunStatus.QUEUED
        assert dup.job.status == JobStatus.PENDING

        # Altered request rejects
        altered = _sample_request("run-dup-1", title="Altered")
        with pytest.raises(RunConflictError, match="different request"):
            repo.submit_run_and_job(altered, profile_hash=profile_hash)


def test_ordered_claim_skip_locked_and_concurrent_workers(pg_dsn: str) -> None:
    setup_database(pg_dsn, MIGRATIONS_DIR)
    profile_hash = "d" * 64
    now = datetime.now(UTC)

    with connect_postgres_dict_rows(pg_dsn) as conn:
        repo = PostgresJobRepository(conn)
        for rid in ("job-1", "job-2", "job-3", "job-4", "job-future"):
            repo.submit_run_and_job(_sample_request(rid), profile_hash=profile_hash)
        with conn.transaction():
            conn.execute(
                "UPDATE jobs SET available_at = %s WHERE run_id = 'job-future'",
                (now + timedelta(minutes=10),),
            )

    # Hold a row lock on job-1 so another connection's SKIP LOCKED selects job-2
    with connect_postgres_dict_rows(pg_dsn) as lock_conn, lock_conn.transaction():
        lock_conn.execute("SELECT 1 FROM jobs WHERE run_id = 'job-1' FOR UPDATE")
        with connect_postgres_dict_rows(pg_dsn) as claim_conn:
            claimed = PostgresJobRepository(claim_conn).claim_next_pending_job(
                worker_id="w-skip", lease_seconds=60
            )
            assert claimed is not None
            assert claimed.job.run_id == "job-2"
            assert claimed.job.execution_generation == 1
            assert claimed.run.status == RunStatus.RUNNING

    # Remaining eligible jobs (job-1, job-3, job-4) claimed concurrently -> unique owners
    def _claim(idx: int) -> str | None:
        with connect_postgres_dict_rows(pg_dsn) as conn:
            res = PostgresJobRepository(conn).claim_next_pending_job(
                worker_id=f"w-{idx}", lease_seconds=60
            )
            return res.job.run_id if res is not None else None

    with ThreadPoolExecutor(max_workers=6) as pool:
        claimed_ids = [r for r in pool.map(_claim, range(6)) if r is not None]

    assert sorted(claimed_ids) == ["job-1", "job-3", "job-4"]
    with connect_postgres_dict_rows(pg_dsn) as conn:
        future_job = PostgresJobRepository(conn).get_job("job-future")
        assert future_job is not None
        assert future_job.status == JobStatus.PENDING


def test_generation_fencing_lease_expiry_and_stale_recovery_rejection(pg_dsn: str) -> None:
    setup_database(pg_dsn, MIGRATIONS_DIR)
    req = _sample_request("run-fence-1")
    with connect_postgres_dict_rows(pg_dsn) as conn:
        repo = PostgresJobRepository(conn)
        repo.submit_run_and_job(req, profile_hash="e" * 64, max_attempts=3)
        c1 = repo.claim_next_pending_job(worker_id="worker-a", lease_seconds=60)
        assert c1 is not None and c1.job.execution_generation == 1

        # Active owner succeeds
        renewed = repo.renew_lease(
            run_id=req.run_id, worker_id="worker-a", expected_generation=1, lease_seconds=60
        )
        assert renewed.execution_generation == 1
        updated_run = repo.update_owned_run_progress(
            run_id=req.run_id,
            worker_id="worker-a",
            expected_generation=1,
            usage=UsageSummary(tool_calls=4),
            base_commit="a" * 40,
        )
        assert updated_run.usage.tool_calls == 4

        # Wrong worker or wrong generation rejected
        with pytest.raises(OwnershipLostError):
            repo.renew_lease(
                run_id=req.run_id, worker_id="worker-b", expected_generation=1, lease_seconds=60
            )
        with pytest.raises(OwnershipLostError):
            repo.update_owned_run_progress(
                run_id=req.run_id,
                worker_id="worker-a",
                expected_generation=2,
                usage=UsageSummary(tool_calls=9),
            )

        # Simulate expired lease
        with conn.transaction():
            conn.execute(
                "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '5 seconds' "
                "WHERE run_id = %s",
                (req.run_id,),
            )

        with pytest.raises(OwnershipLostError):
            repo.renew_lease(
                run_id=req.run_id, worker_id="worker-a", expected_generation=1, lease_seconds=60
            )
        with pytest.raises(OwnershipLostError):
            repo.fail_or_block_job_from_owner(
                run_id=req.run_id,
                worker_id="worker-a",
                expected_generation=1,
                target_status=JobStatus.FAILED,
                error_reason="late failure",
            )

        # Recover gen 1 -> requeue -> claim gen 2
        run_rec, rec_job = repo.mark_job_recovering(
            run_id=req.run_id,
            expected_generation=1,
            expected_worker_id="worker-a",
            error_reason="lease expired",
            require_expired_lease=True,
        )
        assert rec_job.status == JobStatus.RECOVERING
        assert rec_job.worker_id == "worker-a"
        assert rec_job.execution_generation == 1
        assert run_rec.status == RunStatus.INTERRUPTED

        q_run, q_job = repo.requeue_recovered_job(
            run_id=req.run_id,
            expected_generation=1,
            available_at=datetime.now(UTC),
        )
        assert q_job.status == JobStatus.PENDING
        assert q_job.worker_id is None
        assert q_run.status == RunStatus.QUEUED

        c2 = repo.claim_next_pending_job(worker_id="worker-b", lease_seconds=60)
        assert c2 is not None and c2.job.execution_generation == 2

        # Delayed recovery from stale generation 1 MUST fail and leave gen 2 intact
        with pytest.raises(OwnershipLostError):
            repo.mark_job_recovering(
                run_id=req.run_id,
                expected_generation=1,
                error_reason="delayed stale recovery",
            )
        live = repo.get_job(req.run_id)
        assert live is not None
        assert live.status == JobStatus.RUNNING
        assert live.worker_id == "worker-b"
        assert live.execution_generation == 2


def test_cancellation_completion_serialization_and_retry_exhaustion(pg_dsn: str) -> None:
    setup_database(pg_dsn, MIGRATIONS_DIR)
    with connect_postgres_dict_rows(pg_dsn) as conn:
        repo = PostgresJobRepository(conn)

        # 1. Pending cancellation immediately cancels both jobs & runs
        repo.submit_run_and_job(_sample_request("run-p-cancel"), profile_hash="f" * 64)
        c_run, c_job = repo.request_cancellation("run-p-cancel")
        assert c_job.status == JobStatus.CANCELLED
        assert c_run.status == RunStatus.CANCELLED
        assert c_run.outcome == Outcome.CANCELLED
        assert repo.claim_next_pending_job(worker_id="w1", lease_seconds=60) is None

        # 2. Running cancellation prevents owner completion and requeue
        repo.submit_run_and_job(_sample_request("run-r-cancel"), profile_hash="f" * 64)
        claimed = repo.claim_next_pending_job(worker_id="w1", lease_seconds=60)
        assert claimed is not None
        _, cancel_marked = repo.request_cancellation("run-r-cancel")
        assert cancel_marked.cancel_requested_at is not None

        terminal_res = RunResult(
            run_id="run-r-cancel",
            issue_id="BUG-201",
            repository_id="sample-service",
            outcome=Outcome.RESEARCH_COMPLETED,
            summary="Should lose to cancel",
            reproduction_status=ReproductionStatus.NOT_REPRODUCED,
        )
        with pytest.raises(OwnershipLostError):
            repo.complete_job_from_owner(
                result=terminal_res,
                result_ref="attempts/1/result.json",
                worker_id="w1",
                expected_generation=1,
            )

        repo.mark_job_recovering(run_id="run-r-cancel", expected_generation=1)
        with pytest.raises(JobTransitionError):
            repo.requeue_recovered_job(
                run_id="run-r-cancel",
                expected_generation=1,
                available_at=datetime.now(UTC),
            )
        fin_run, fin_job = repo.finalize_recovered_job_terminal(
            run_id="run-r-cancel",
            expected_generation=1,
            target_status=JobStatus.CANCELLED,
            outcome=Outcome.CANCELLED,
        )
        assert fin_job.status == JobStatus.CANCELLED
        assert fin_run.outcome == Outcome.CANCELLED

        # 3. Completion before cancellation locks terminal winner
        repo.submit_run_and_job(_sample_request("run-win"), profile_hash="f" * 64)
        assert repo.claim_next_pending_job(worker_id="w1", lease_seconds=60) is not None
        done_res = RunResult(
            run_id="run-win",
            issue_id="BUG-201",
            repository_id="sample-service",
            outcome=Outcome.RESEARCH_COMPLETED,
            summary="Finished cleanly",
            reproduction_status=ReproductionStatus.NOT_REPRODUCED,
        )
        done_run, done_job = repo.complete_job_from_owner(
            result=done_res,
            result_ref="attempts/1/result.json",
            worker_id="w1",
            expected_generation=1,
        )
        assert done_job.status == JobStatus.COMPLETED
        assert done_run.result_ref == "attempts/1/result.json"
        with pytest.raises(RunConflictError, match="already in terminal"):
            repo.request_cancellation("run-win")

        # 4. Retry exhaustion at max_attempts=2 blocks requeue and finishes terminal FAILED
        repo.submit_run_and_job(
            _sample_request("run-exhaust"), profile_hash="f" * 64, max_attempts=2
        )
        assert repo.claim_next_pending_job(worker_id="w1", lease_seconds=60) is not None
        repo.mark_job_recovering(run_id="run-exhaust", expected_generation=1)
        repo.requeue_recovered_job(
            run_id="run-exhaust", expected_generation=1, available_at=datetime.now(UTC)
        )
        c2 = repo.claim_next_pending_job(worker_id="w2", lease_seconds=60)
        assert c2 is not None and c2.job.execution_generation == 2
        repo.mark_job_recovering(run_id="run-exhaust", expected_generation=2)
        with pytest.raises(JobTransitionError):
            repo.requeue_recovered_job(
                run_id="run-exhaust", expected_generation=2, available_at=datetime.now(UTC)
            )
        f_run, f_job = repo.finalize_recovered_job_terminal(
            run_id="run-exhaust",
            expected_generation=2,
            target_status=JobStatus.FAILED,
            outcome=Outcome.FAILED,
            error_reason="max attempts exhausted",
        )
        assert f_job.status == JobStatus.FAILED
        assert f_run.status == RunStatus.FAILED
        assert repo.claim_next_pending_job(worker_id="w3", lease_seconds=60) is None


def test_legacy_orchestrator_and_abandon_cannot_bypass_scheduled_jobs(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_database(pg_dsn, MIGRATIONS_DIR)
    svc = _setup_service(tmp_path, pg_dsn, monkeypatch)
    req = _sample_request("run-sched-guard")
    sub = svc.submit(req)
    assert sub.created is True

    orch = RunOrchestrator(svc.config)
    with pytest.raises(RunConflictError):
        orch.start_run(req)

    with pytest.raises(RunConflictError, match="durable scheduler"):
        orch.resume_run(req.run_id)

    with (
        connect_postgres_dict_rows(pg_dsn) as conn,
        pytest.raises(RunConflictError, match="durable scheduler"),
    ):
        PostgresRunRepository(conn).abandon_run(req.run_id)
