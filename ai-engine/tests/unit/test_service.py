"""Unit tests for RunService resume compatibility checks and stale-row reconciliation."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from orrry.app import RunOrchestrator
from orrry.config import EngineConfig
from orrry.domain import Outcome, ReproductionStatus, RunRequest, RunResult, RunStatus, UsageSummary
from orrry.storage import WORKFLOW_VERSION, ArtifactStore, RunConflictError, RunRecord
from orrry.workspace import DockerSandboxRunner

PINNED_NODE_IMAGE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"


class _DummyLock:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def is_healthy(self) -> bool:
        return True

    def __enter__(self) -> _DummyLock:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _DummyConn:
    def __enter__(self) -> _DummyConn:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _setup_config(tmp_path: Path) -> tuple[EngineConfig, RunRequest, str]:
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    profile_data = {
        "schema_version": 1,
        "repository_id": "sample-service",
        "remote": "https://gitlab.example.com/team/sample-service.git",
        "base_branch": "main",
        "runtime_image": PINNED_NODE_IMAGE,
        "checks": [{"name": "unit", "argv": ["node", "--test"], "required": True}],
    }
    (profiles_dir / "sample-service.yaml").write_text(
        yaml.safe_dump(profile_data), encoding="utf-8"
    )
    from orrry.config import load_repository_profile

    _, profile_hash = load_repository_profile(profiles_dir, "sample-service")

    req = RunRequest.model_validate(
        {
            "schema_version": 1,
            "run_id": "run-svc-1",
            "repository_id": "sample-service",
            "issue": {"id": "BUG-9", "title": "Bug", "description": "Details"},
        }
    )
    cfg = EngineConfig(
        artifacts_dir=tmp_path / "artifacts",
        workspaces_dir=tmp_path / "workspaces",
        profiles_dir=profiles_dir,
    )
    return cfg, req, profile_hash


def test_resume_repairs_stale_run_row_from_persisted_result_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, req, profile_hash = _setup_config(tmp_path)
    monkeypatch.setenv("ORRRY_DATABASE_DSN", "postgresql://unused:unused@localhost:5432/orrry")

    artifacts = ArtifactStore(cfg.artifacts_dir)
    terminal = RunResult(
        run_id="run-svc-1",
        issue_id="BUG-9",
        repository_id="sample-service",
        outcome=Outcome.RESEARCH_COMPLETED,
        summary="Completed before crash",
        reproduction_status=ReproductionStatus.NOT_REPRODUCED,
    )
    artifacts.write_json(
        "run-svc-1",
        artifact_id="run-result",
        kind="result",
        relative_path="result.json",
        payload=terminal.to_json_dict(),
    )

    now = datetime.now(UTC)
    stale_record = RunRecord(
        run_id="run-svc-1",
        request=req,
        request_hash=req.canonical_hash(),
        profile_hash=profile_hash,
        workflow_version=WORKFLOW_VERSION,
        status=RunStatus.RUNNING,
        usage=UsageSummary(),
        created_at=now,
        updated_at=now,
    )
    reconciled_calls: list[str] = []

    class _FakeStore:
        def __init__(self, conn: Any) -> None:
            pass

        def get_run(self, run_id: str) -> RunRecord:
            return stale_record

        def reconcile_terminal_run(self, result: RunResult, *, result_ref: str) -> RunRecord:
            reconciled_calls.append(result_ref)
            return stale_record.model_copy(
                update={"status": RunStatus.COMPLETED, "outcome": result.outcome}
            )

    monkeypatch.setattr("orrry.app.run_orchestrator.AdvisoryRunLock", _DummyLock)
    monkeypatch.setattr(
        "orrry.app.run_orchestrator.connect_postgres_dict_rows", lambda dsn: _DummyConn()
    )
    monkeypatch.setattr("orrry.app.run_orchestrator.PostgresRunRepository", _FakeStore)

    service = RunOrchestrator(cfg, runner=DockerSandboxRunner(container_uid_gid="1000:1000"))
    res = service.resume_run("run-svc-1")
    assert res.outcome == Outcome.RESEARCH_COMPLETED
    assert reconciled_calls == ["result.json"]


def test_resume_rejects_changed_profile_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, req, _ = _setup_config(tmp_path)
    monkeypatch.setenv("ORRRY_DATABASE_DSN", "postgresql://unused:unused@localhost:5432/orrry")

    now = datetime.now(UTC)
    record = RunRecord(
        run_id="run-svc-1",
        request=req,
        request_hash=req.canonical_hash(),
        profile_hash="0" * 64,  # Different from current profile
        workflow_version=WORKFLOW_VERSION,
        status=RunStatus.INTERRUPTED,
        usage=UsageSummary(),
        created_at=now,
        updated_at=now,
    )

    class _FakeStore:
        def __init__(self, conn: Any) -> None:
            pass

        def get_run(self, run_id: str) -> RunRecord:
            return record

    monkeypatch.setattr("orrry.app.run_orchestrator.AdvisoryRunLock", _DummyLock)
    monkeypatch.setattr(
        "orrry.app.run_orchestrator.connect_postgres_dict_rows", lambda dsn: _DummyConn()
    )
    monkeypatch.setattr("orrry.app.run_orchestrator.PostgresRunRepository", _FakeStore)

    service = RunOrchestrator(cfg, runner=DockerSandboxRunner(container_uid_gid="1000:1000"))
    with pytest.raises(RunConflictError, match="profile changed"):
        service.resume_run("run-svc-1")
