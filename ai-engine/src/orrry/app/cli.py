"""Operator CLI for Orrry Phase 1.

Exit codes:
  0   Command succeeded.
  2   Validation, schema, or configuration error.
  4   Database, lock, or persistence operational error.
  5   Sandbox or execution runtime error.
  130 Interrupted by operator.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

import psycopg
from pydantic import ValidationError

from orrry.app.run_orchestrator import RunOrchestrator
from orrry.config.engine import ConfigError, EngineConfig, load_engine_config, load_env_file
from orrry.config.repository_profile import load_repository_profile
from orrry.domain.run_contracts import RunRequest
from orrry.domain.validation import validate_safe_identifier
from orrry.security.audit_logging import configure_logging
from orrry.storage.artifact_store import ArtifactStore
from orrry.storage.errors import ArtifactError, PersistenceError
from orrry.storage.postgres_run_lock import AdvisoryRunLock
from orrry.storage.postgres_run_repository import (
    PostgresRunRepository,
    connect_postgres_dict_rows,
    setup_database,
)
from orrry.workspace.errors import SandboxError

EXIT_OK = 0
EXIT_VALIDATION_ERROR = 2
EXIT_PERSISTENCE_ERROR = 4
EXIT_RUNTIME_ERROR = 5
EXIT_INTERRUPTED = 130


def build_cli_parser() -> argparse.ArgumentParser:
    """Create the top-level CLI parser."""
    parser = argparse.ArgumentParser(
        prog="orrry",
        description="Orrry Phase 1 internal bug-investigation CLI.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to trusted engine YAML configuration file.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser(
        "migrate",
        help="Apply numbered SQL migrations and initialize LangGraph checkpoint tables.",
    )

    validate_cmd = subparsers.add_parser(
        "validate",
        help="Validate engine config, run request JSON, and repository profile.",
    )
    validate_cmd.add_argument(
        "--request",
        type=Path,
        required=True,
        help="Path to RunRequest JSON file.",
    )

    run_cmd = subparsers.add_parser(
        "run",
        help="Execute an investigation run for a validated request.",
    )
    run_cmd.add_argument(
        "--request",
        type=Path,
        required=True,
        help="Path to RunRequest JSON file.",
    )

    for name, help_text in (
        ("resume", "Resume an interrupted run from its last valid checkpoint."),
        ("status", "Show persisted status and summary for a run."),
        ("abandon", "Clean up an interrupted run and mark it cancelled."),
    ):
        sub = subparsers.add_parser(name, help=help_text)
        sub.add_argument(
            "--run-id",
            required=True,
            help="Identifier of the target run.",
        )

    prune_cmd = subparsers.add_parser(
        "prune-artifacts",
        help="Prune expired run artifact directories according to retention days.",
    )
    prune_cmd.add_argument(
        "--older-than-days",
        type=int,
        required=True,
        help="Delete run artifact directories older than this many days.",
    )
    prune_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="Report eligible run IDs without deleting files.",
    )

    return parser


def _load_request(request_path: Path) -> RunRequest:
    resolved = request_path.resolve()
    if not resolved.is_file():
        raise ConfigError(f"Request file not found: {request_path}")
    try:
        raw = json.loads(resolved.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Malformed JSON in request file {request_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("RunRequest JSON root must be an object")
    try:
        return RunRequest.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Invalid RunRequest: {exc}") from exc


def _require_dsn(config: EngineConfig) -> str:
    dsn = config.resolve_database_dsn()
    if not dsn:
        raise ConfigError(
            f"Database DSN environment variable {config.database_dsn_env_var!r} is not set"
        )
    return dsn


def _handle_validate(config: EngineConfig, request_path: Path, stdout: TextIO) -> int:
    logger = configure_logging(
        level=config.log_level,
        log_format=config.log_format,
        secrets=config.collect_secret_values(),
    )
    request = _load_request(request_path)
    profile, profile_hash = load_repository_profile(config.profiles_dir, request.repository_id)
    request_hash = request.canonical_hash()

    logger.info(
        "Validated run request and repository profile",
        extra={"run_id": request.run_id, "stage": "validate"},
    )
    summary = {
        "status": "valid",
        "run_id": request.run_id,
        "issue_id": request.issue.id,
        "repository_id": profile.repository_id,
        "base_branch": profile.base_branch,
        "request_hash": request_hash,
        "profile_hash": profile_hash,
        "checks_configured": [c.name for c in profile.checks],
        "model_configured": (
            config.model.provider is not None and config.model.model_name is not None
        ),
    }
    stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return EXIT_OK


def _handle_migrate(config: EngineConfig, stdout: TextIO) -> int:
    logger = configure_logging(
        level=config.log_level,
        log_format=config.log_format,
        secrets=config.collect_secret_values(),
    )
    dsn = _require_dsn(config)
    applied = setup_database(dsn, config.migrations_dir)
    logger.info(
        "Applied database migrations and verified checkpoint schema",
        extra={"stage": "migrate"},
    )
    stdout.write(
        json.dumps(
            {"status": "ok", "applied_migrations": applied, "checkpointer_ready": True},
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    return EXIT_OK


def _handle_status(config: EngineConfig, run_id: str, stdout: TextIO, stderr: TextIO) -> int:
    safe_run = validate_safe_identifier(run_id, "run_id")
    dsn = _require_dsn(config)
    with connect_postgres_dict_rows(dsn) as conn:
        record = PostgresRunRepository(conn).get_run(safe_run)
    if record is None:
        stderr.write(f"Run not found: {safe_run}\n")
        return EXIT_PERSISTENCE_ERROR

    stdout.write(
        json.dumps(
            {
                "run_id": record.run_id,
                "issue_id": record.request.issue.id,
                "repository_id": record.request.repository_id,
                "status": record.status.value,
                "outcome": record.outcome.value if record.outcome is not None else None,
                "base_commit": record.base_commit,
                "result_ref": record.result_ref,
                "workflow_version": record.workflow_version,
                "usage": record.usage.model_dump(mode="json"),
                "created_at": record.created_at.isoformat(),
                "updated_at": record.updated_at.isoformat(),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    return EXIT_OK


def _handle_abandon(config: EngineConfig, run_id: str, stdout: TextIO) -> int:
    safe_run = validate_safe_identifier(run_id, "run_id")
    logger = configure_logging(
        level=config.log_level,
        log_format=config.log_format,
        secrets=config.collect_secret_values(),
    )
    dsn = _require_dsn(config)
    with AdvisoryRunLock(dsn), connect_postgres_dict_rows(dsn) as conn:
        record = PostgresRunRepository(conn).abandon_run(safe_run)

    logger.info(
        "Abandoned run and marked status CANCELLED",
        extra={"run_id": safe_run, "stage": "abandon"},
    )
    stdout.write(
        json.dumps(
            {
                "run_id": record.run_id,
                "status": record.status.value,
                "outcome": record.outcome.value if record.outcome is not None else None,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    return EXIT_OK


def _handle_run(config: EngineConfig, request_path: Path, stdout: TextIO) -> int:
    request = _load_request(request_path)
    result = RunOrchestrator(config).start_run(request)
    stdout.write(json.dumps(result.to_json_dict(), indent=2, sort_keys=True) + "\n")
    return EXIT_OK


def _handle_resume(config: EngineConfig, run_id: str, stdout: TextIO) -> int:
    safe_run = validate_safe_identifier(run_id, "run_id")
    result = RunOrchestrator(config).resume_run(safe_run)
    stdout.write(json.dumps(result.to_json_dict(), indent=2, sort_keys=True) + "\n")
    return EXIT_OK


def _handle_prune_artifacts(
    config: EngineConfig,
    older_than_days: int,
    dry_run: bool,
    stdout: TextIO,
) -> int:
    store = ArtifactStore(config.artifacts_dir)
    pruned = store.prune_expired_runs(older_than_days=older_than_days, dry_run=dry_run)
    stdout.write(
        json.dumps(
            {
                "status": "ok",
                "dry_run": dry_run,
                "older_than_days": older_than_days,
                "pruned_runs": pruned,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    return EXIT_OK


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    env_file: Path | None = Path(".env"),
) -> int:
    """CLI entrypoint returning a documented process exit code."""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    if env_file is not None and "PYTEST_CURRENT_TEST" not in os.environ:
        load_env_file(env_file)
    parser = build_cli_parser()

    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_VALIDATION_ERROR
        return code

    try:
        config = load_engine_config(args.config)
        if args.command == "validate":
            return _handle_validate(config, args.request, out)
        if args.command == "migrate":
            return _handle_migrate(config, out)
        if args.command == "status":
            return _handle_status(config, args.run_id, out, err)
        if args.command == "abandon":
            return _handle_abandon(config, args.run_id, out)
        if args.command == "run":
            return _handle_run(config, args.request, out)
        if args.command == "resume":
            return _handle_resume(config, args.run_id, out)
        if args.command == "prune-artifacts":
            return _handle_prune_artifacts(config, args.older_than_days, args.dry_run, out)

        err.write(f"Unknown command: {args.command}\n")
        return EXIT_VALIDATION_ERROR
    except (ConfigError, ArtifactError, ValueError) as exc:
        err.write(f"Validation error: {exc}\n")
        return EXIT_VALIDATION_ERROR
    except (PersistenceError, psycopg.Error) as exc:
        err.write(f"Persistence error: {exc}\n")
        return EXIT_PERSISTENCE_ERROR
    except SandboxError as exc:
        err.write(f"Sandbox error: {exc}\n")
        return EXIT_RUNTIME_ERROR
    except KeyboardInterrupt:
        err.write("Interrupted by operator.\n")
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    raise SystemExit(main())
