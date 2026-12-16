"""Unit tests for the Orrry Phase 1 operator CLI."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
import yaml

from orrry.app.cli import (
    EXIT_OK,
    EXIT_VALIDATION_ERROR,
    main,
)

PINNED_IMAGE = (
    "registry.example.com/runtime/node@sha256:"
    "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
)


def _write_valid_fixtures(tmp_path: Path) -> tuple[Path, Path]:
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    profile_data = {
        "schema_version": 1,
        "repository_id": "billing-api",
        "remote": "https://gitlab.example.com/team/billing-api.git",
        "base_branch": "main",
        "runtime_image": PINNED_IMAGE,
        "checks": [{"name": "unit", "argv": ["npm", "test"], "required": True}],
    }
    (profiles_dir / "billing-api.yaml").write_text(yaml.safe_dump(profile_data), encoding="utf-8")

    config_path = tmp_path / "engine.yaml"
    config_path.write_text(
        yaml.safe_dump({"profiles_dir": str(profiles_dir), "log_format": "json"}),
        encoding="utf-8",
    )

    request_path = tmp_path / "request.json"
    request_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "run_id": "run-100",
                "repository_id": "billing-api",
                "issue": {
                    "id": "BUG-42",
                    "title": "Invoice rounding error",
                    "description": "Totals off by 1 cent",
                },
            }
        ),
        encoding="utf-8",
    )
    return config_path, request_path


def test_cli_validate_succeeds_on_valid_request_and_profile(tmp_path: Path) -> None:
    config_path, request_path = _write_valid_fixtures(tmp_path)
    out = io.StringIO()
    err = io.StringIO()

    code = main(
        ["--config", str(config_path), "validate", "--request", str(request_path)],
        stdout=out,
        stderr=err,
    )

    assert code == EXIT_OK
    payload = json.loads(out.getvalue())
    assert payload["status"] == "valid"
    assert payload["run_id"] == "run-100"
    assert payload["repository_id"] == "billing-api"
    assert payload["checks_configured"] == ["unit"]
    assert payload["model_configured"] is False
    assert len(payload["request_hash"]) == 64
    assert len(payload["profile_hash"]) == 64


def test_cli_validate_rejects_missing_profile(tmp_path: Path) -> None:
    config_path, request_path = _write_valid_fixtures(tmp_path)
    req = json.loads(request_path.read_text(encoding="utf-8"))
    req["repository_id"] = "unknown-repo"
    request_path.write_text(json.dumps(req), encoding="utf-8")

    out = io.StringIO()
    err = io.StringIO()
    code = main(
        ["--config", str(config_path), "validate", "--request", str(request_path)],
        stdout=out,
        stderr=err,
    )
    assert code == EXIT_VALIDATION_ERROR
    assert "Validation error" in err.getvalue()


def test_cli_run_and_resume_require_database_dsn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, request_path = _write_valid_fixtures(tmp_path)
    monkeypatch.delenv("ORRRY_DATABASE_DSN", raising=False)
    out = io.StringIO()
    err = io.StringIO()

    run_code = main(
        ["--config", str(config_path), "run", "--request", str(request_path)],
        stdout=out,
        stderr=err,
    )
    assert run_code == EXIT_VALIDATION_ERROR
    assert "ORRRY_DATABASE_DSN" in err.getvalue()

    err_resume = io.StringIO()
    resume_code = main(
        ["--config", str(config_path), "resume", "--run-id", "run-100"],
        stdout=out,
        stderr=err_resume,
    )
    assert resume_code == EXIT_VALIDATION_ERROR
    assert "ORRRY_DATABASE_DSN" in err_resume.getvalue()


def test_cli_run_delegates_to_run_service_and_prints_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from orrry.domain import Outcome, ReproductionStatus, RunResult

    config_path, request_path = _write_valid_fixtures(tmp_path)
    fake_result = RunResult(
        run_id="run-100",
        issue_id="BUG-42",
        repository_id="billing-api",
        outcome=Outcome.RESEARCH_COMPLETED,
        summary="Delegated via RunService",
        reproduction_status=ReproductionStatus.NOT_REPRODUCED,
    )
    monkeypatch.setattr(
        "orrry.app.cli.RunOrchestrator.start_run",
        lambda self, req: fake_result,
    )

    out = io.StringIO()
    err = io.StringIO()
    code = main(
        ["--config", str(config_path), "run", "--request", str(request_path)],
        stdout=out,
        stderr=err,
    )
    assert code == EXIT_OK
    parsed = json.loads(out.getvalue())
    assert parsed["run_id"] == "run-100"
    assert parsed["outcome"] == "RESEARCH_COMPLETED"


def test_cli_migrate_requires_database_dsn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, _ = _write_valid_fixtures(tmp_path)
    monkeypatch.delenv("ORRRY_DATABASE_DSN", raising=False)
    out = io.StringIO()
    err = io.StringIO()

    code = main(
        ["--config", str(config_path), "migrate"],
        stdout=out,
        stderr=err,
    )
    assert code == EXIT_VALIDATION_ERROR
    assert "ORRRY_DATABASE_DSN" in err.getvalue()
