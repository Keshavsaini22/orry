"""Independent trusted verification: diff integrity, red-to-green, and profile checks."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from pydantic import Field

from orrry.config.repository_profile import RepositoryProfile
from orrry.domain.run_contracts import ArtifactRef, CheckResult, CheckStatus
from orrry.domain.validation import (
    PROTECTED_CONFIG_NAMES,
    StrictModel,
    is_within_allowed_write_paths,
)
from orrry.security.secret_redaction import redact_secrets
from orrry.storage.artifact_store import ArtifactStore
from orrry.workspace.docker_runner import CommandOutput, DockerSandboxRunner
from orrry.workspace.git_snapshot import (
    PinnedSnapshot,
    compute_git_diff,
    copy_snapshot_to_writable_workspace,
    remove_tree_force,
)

_ZERO_TESTS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?m)^#\s+tests\s+0\b"),
    re.compile(r"(?i)\bcollected\s+0\s+items\b"),
    re.compile(r"(?i)\bno\s+tests\s+found\b"),
)


class VerificationOutcome(StrictModel):
    """Trusted verification verdict and collected check artifacts for one candidate."""

    passed: bool
    candidate_hash: str
    patch_ref: str
    changed_files: list[str] = Field(default_factory=list)
    checks: list[CheckResult] = Field(default_factory=list)
    artifacts: list[ArtifactRef] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    failure_reasons: list[str] = Field(default_factory=list)
    diff_text: str = ""


def _has_zero_tests_output(stdout: str, stderr: str) -> bool:
    combined = f"{stdout}\n{stderr}"
    return any(pattern.search(combined) for pattern in _ZERO_TESTS_PATTERNS)


def _classify_check_status(out: CommandOutput) -> CheckStatus:
    if out.timed_out or _has_zero_tests_output(out.stdout, out.stderr):
        return CheckStatus.ERROR
    if out.exit_code != 0:
        return CheckStatus.FAIL
    return CheckStatus.PASS


def validate_candidate_diff(
    *,
    candidate_dir: Path,
    changed_files: list[str],
    diff_text: str,
    profile: RepositoryProfile,
    frozen_repro_path: str | None,
) -> list[str]:
    """Validate candidate diff scope, protected files, symlinks, and frozen test integrity."""
    violations: list[str] = []
    if not diff_text.strip() or not changed_files:
        violations.append("Candidate workspace contains no code changes.")
        return violations

    norm_frozen = frozen_repro_path.strip("/") if frozen_repro_path else None
    resolved_cand = candidate_dir.resolve()
    protected_compose: set[str] = set()
    if profile.compose is not None:
        protected_compose.add(profile.compose.compose_file.strip("/"))
        if profile.compose.env_template is not None:
            protected_compose.add(profile.compose.env_template.strip("/"))
        protected_compose.update(p.strip("/") for p in profile.compose.read_only_paths)

    for rel in changed_files:
        norm_rel = rel.strip("/")
        parts = norm_rel.split("/")
        if any(p in ("", ".", "..", ".git") for p in parts):
            violations.append(f"Disallowed path segment in diff: {rel}")
            continue
        if Path(norm_rel).name in PROTECTED_CONFIG_NAMES or norm_rel in protected_compose:
            violations.append(f"Modified protected config/lockfile: {rel}")
        if norm_frozen and norm_rel == norm_frozen:
            violations.append(f"Modified frozen reproduction test: {rel}")
        if not is_within_allowed_write_paths(norm_rel, profile.allowed_write_paths):
            violations.append(f"Modified path outside allowed_write_paths: {rel}")

        target = candidate_dir / norm_rel
        if target.is_symlink():
            violations.append(f"Candidate introduced or modified a symlink: {rel}")
        elif target.exists() and not target.resolve().is_relative_to(resolved_cand):
            violations.append(f"Candidate path escaped workspace root: {rel}")

    return violations


def _build_failure_outcome(
    *,
    candidate_hash: str,
    patch_ref: str,
    changed_files: list[str],
    artifacts: list[ArtifactRef],
    evidence_refs: list[str],
    failure_reasons: list[str],
    diff_text: str,
) -> VerificationOutcome:
    return VerificationOutcome(
        passed=False,
        candidate_hash=candidate_hash,
        patch_ref=patch_ref,
        changed_files=changed_files,
        checks=[],
        artifacts=artifacts,
        evidence_refs=evidence_refs,
        failure_reasons=failure_reasons,
        diff_text=diff_text,
    )


def verify_candidate_patch_and_checks(
    *,
    run_id: str,
    attempt: int,
    candidate_dir: Path,
    workspace_parent: Path,
    profile: RepositoryProfile,
    artifacts: ArtifactStore,
    runner: DockerSandboxRunner,
    frozen_repro_path: str,
    frozen_repro_artifact: ArtifactRef,
    secrets_to_redact: Iterable[str] = (),
    max_output_bytes: int = 65536,
    generation: int | None = None,
    artifact_prefix: str = "",
) -> VerificationOutcome:
    """Independently verify candidate patch integrity, red-to-green test, and profile checks."""
    secrets = tuple(secrets_to_redact)
    diff_text, changed_files = compute_git_diff(candidate_dir)
    scrubbed_diff = redact_secrets(diff_text, extra_secrets=secrets)

    patch_ref = artifacts.write_text(
        run_id,
        artifact_id=f"candidate-patch-{attempt}",
        kind="patch",
        relative_path=f"{artifact_prefix}patches/candidate_attempt_{attempt}.diff",
        text=scrubbed_diff if scrubbed_diff else "(empty diff)\n",
        allow_overwrite=True,
    )
    candidate_hash = patch_ref.sha256

    recorded_artifacts: list[ArtifactRef] = [patch_ref]
    evidence_refs: list[str] = [patch_ref.relative_path]
    failure_reasons = validate_candidate_diff(
        candidate_dir=candidate_dir,
        changed_files=changed_files,
        diff_text=diff_text,
        profile=profile,
        frozen_repro_path=frozen_repro_path,
    )
    if failure_reasons:
        return _build_failure_outcome(
            candidate_hash=candidate_hash,
            patch_ref=patch_ref.relative_path,
            changed_files=changed_files,
            artifacts=recorded_artifacts,
            evidence_refs=evidence_refs,
            failure_reasons=failure_reasons,
            diff_text=scrubbed_diff,
        )

    if not artifacts.verify_artifact(run_id, frozen_repro_artifact):
        return _build_failure_outcome(
            candidate_hash=candidate_hash,
            patch_ref=patch_ref.relative_path,
            changed_files=changed_files,
            artifacts=recorded_artifacts,
            evidence_refs=evidence_refs,
            failure_reasons=["Frozen reproduction artifact failed SHA-256 integrity verification."],
            diff_text=scrubbed_diff,
        )

    if not profile.reproduction_runner:
        return _build_failure_outcome(
            candidate_hash=candidate_hash,
            patch_ref=patch_ref.relative_path,
            changed_files=changed_files,
            artifacts=recorded_artifacts,
            evidence_refs=evidence_refs,
            failure_reasons=["Profile missing reproduction_runner for red-to-green verification."],
            diff_text=scrubbed_diff,
        )

    checks: list[CheckResult] = []
    frozen_bytes = artifacts.read_bytes(run_id, frozen_repro_artifact.relative_path)
    repro_verify_ws = workspace_parent / f"verify_repro_{attempt}"
    if repro_verify_ws.exists():
        remove_tree_force(repro_verify_ws)

    cand_snapshot = PinnedSnapshot(
        repository_id=profile.repository_id,
        base_branch=profile.base_branch,
        base_commit="0" * 40,
        baseline_dir=candidate_dir,
    )
    copy_snapshot_to_writable_workspace(cand_snapshot, repro_verify_ws)
    try:
        dest_test = (repro_verify_ws / frozen_repro_path).resolve()
        if not dest_test.is_relative_to(repro_verify_ws.resolve()):
            raise ValueError(f"Unsafe frozen_repro_path: {frozen_repro_path}")
        dest_test.parent.mkdir(parents=True, exist_ok=True)
        dest_test.write_bytes(frozen_bytes)

        repro_kwargs: dict[str, Any] = {
            "run_id": run_id,
            "role": "candidate",
            "workspace_dir": repro_verify_ws,
            "command_argv": [*profile.reproduction_runner, frozen_repro_path],
            "profile": profile,
            "read_only_workspace": True,
            "secrets_to_redact": secrets,
            "max_output_bytes": max_output_bytes,
        }
        if generation is not None:
            repro_kwargs["generation"] = generation
        repro_out = runner.execute_in_container(**repro_kwargs)
    finally:
        remove_tree_force(repro_verify_ws)

    repro_log_text = (
        f"attempt={attempt}\ncheck=frozen-reproduction-red-to-green\n"
        f"exit_code={repro_out.exit_code}\ntimed_out={repro_out.timed_out}\n"
        f"--- STDOUT ---\n{repro_out.stdout}\n--- STDERR ---\n{repro_out.stderr}\n"
    )
    repro_log_ref = artifacts.write_text(
        run_id,
        artifact_id=f"verify-repro-{attempt}",
        kind="verification_log",
        relative_path=f"{artifact_prefix}evidence/verify_attempt_{attempt}_repro.log",
        text=repro_log_text,
        allow_overwrite=True,
    )
    recorded_artifacts.append(repro_log_ref)
    evidence_refs.append(repro_log_ref.relative_path)

    repro_status = _classify_check_status(repro_out)
    if repro_out.timed_out:
        failure_reasons.append("Frozen reproduction test timed out against candidate.")
    elif repro_out.exit_code != 0:
        failure_reasons.append(
            f"Frozen reproduction test failed against candidate (exit={repro_out.exit_code})."
        )
    elif repro_status == CheckStatus.ERROR:
        failure_reasons.append("Frozen reproduction runner executed zero tests.")

    checks.append(
        CheckResult(
            name="frozen-reproduction-red-to-green",
            status=repro_status,
            required=True,
            duration_seconds=repro_out.duration_seconds,
            exit_code=repro_out.exit_code,
            evidence_ref=repro_log_ref.relative_path,
        )
    )

    for check_cfg in profile.checks:
        check_kwargs: dict[str, Any] = {
            "run_id": run_id,
            "role": "candidate",
            "workspace_dir": candidate_dir,
            "profile": profile,
            "check_name": check_cfg.name,
            "read_only_workspace": True,
            "secrets_to_redact": secrets,
            "max_output_bytes": max_output_bytes,
        }
        if generation is not None:
            check_kwargs["generation"] = generation
        out = runner.run_profile_check(**check_kwargs)
        log_text = (
            f"attempt={attempt}\ncheck={check_cfg.name}\nrequired={check_cfg.required}\n"
            f"exit_code={out.exit_code}\ntimed_out={out.timed_out}\n"
            f"--- STDOUT ---\n{out.stdout}\n--- STDERR ---\n{out.stderr}\n"
        )
        log_ref = artifacts.write_text(
            run_id,
            artifact_id=f"verify-{check_cfg.name}-{attempt}",
            kind="verification_log",
            relative_path=f"{artifact_prefix}evidence/verify_attempt_{attempt}_{check_cfg.name}.log",
            text=log_text,
            allow_overwrite=True,
        )
        recorded_artifacts.append(log_ref)
        evidence_refs.append(log_ref.relative_path)

        status = _classify_check_status(out)
        if check_cfg.required and status != CheckStatus.PASS:
            failure_reasons.append(
                f"Required check {check_cfg.name!r} did not pass "
                f"(status={status.value}, exit={out.exit_code})."
            )

        checks.append(
            CheckResult(
                name=check_cfg.name,
                status=status,
                required=check_cfg.required,
                duration_seconds=out.duration_seconds,
                exit_code=out.exit_code,
                evidence_ref=log_ref.relative_path,
            )
        )

    return VerificationOutcome(
        passed=(len(failure_reasons) == 0),
        candidate_hash=candidate_hash,
        patch_ref=patch_ref.relative_path,
        changed_files=changed_files,
        checks=checks,
        artifacts=recorded_artifacts,
        evidence_refs=evidence_refs,
        failure_reasons=failure_reasons,
        diff_text=scrubbed_diff,
    )
