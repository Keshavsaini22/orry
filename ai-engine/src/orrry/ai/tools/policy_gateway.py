"""Centralized tool policy gateway: role authorization, path confinement, budget, and audit."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Literal

from orrry.config.repository_profile import RepositoryProfile
from orrry.domain.run_contracts import ArtifactRef
from orrry.domain.validation import StrictModel, validate_relative_path
from orrry.security.budget_guard import BudgetExceededError, RunBudgetEnforcer
from orrry.security.secret_redaction import redact_secrets
from orrry.storage.artifact_store import ArtifactStore
from orrry.workspace.docker_runner import DockerSandboxRunner

ToolRole = Literal["investigate", "implement", "review"]


class ToolPolicyError(RuntimeError):
    """Raised when a tool invocation violates role, path, or sandbox policy."""


class ToolAuditEntry(StrictModel):
    """Trusted audit record emitted for every tool invocation."""

    tool_call_id: str
    role: ToolRole
    tool_id: str
    status: Literal["ok", "denied", "error"]
    duration_ms: int
    evidence_ref: str | None = None
    error: str | None = None


def resolve_confined_path(root: Path, user_path: str, *, allow_root: bool = False) -> Path:
    """Resolve a relative path safely inside root, blocking traversal, symlinks, and .git."""
    cleaned = user_path.strip()
    if cleaned in ("", "."):
        if not allow_root:
            raise ToolPolicyError("Path must reference a file or subdirectory, not '.'")
        if root.is_symlink():
            raise ToolPolicyError("Workspace root must not be a symlink")
        return root.resolve()

    try:
        rel = validate_relative_path(cleaned, "path")
    except ValueError as exc:
        raise ToolPolicyError(str(exc)) from exc

    parts = rel.split("/")
    if parts[0] == ".git" or ".git" in parts:
        raise ToolPolicyError("Access to .git metadata is prohibited")

    resolved_root = root.resolve()
    if root.is_symlink():
        raise ToolPolicyError("Workspace root must not be a symlink")

    current = root
    for segment in parts:
        current = current / segment
        if current.is_symlink():
            raise ToolPolicyError(f"Symlink traversal is prohibited: {rel}")

    resolved = current.resolve()
    if not resolved.is_relative_to(resolved_root):
        raise ToolPolicyError(f"Path escaped workspace root: {rel}")
    return resolved


class GuardedToolExecutor:
    """Centralized role, lock, budget, secret-redaction, and audit wrapper for tools."""

    def __init__(
        self,
        *,
        run_id: str,
        role: ToolRole,
        stage: str,
        baseline_dir: Path,
        profile: RepositoryProfile,
        budget: RunBudgetEnforcer,
        artifacts: ArtifactStore,
        runner: DockerSandboxRunner,
        reproduction_dir: Path | None = None,
        candidate_dir: Path | None = None,
        frozen_repro_path: str | None = None,
        secrets_to_redact: Iterable[str] = (),
        logger: logging.Logger | None = None,
        lock_health_check: Callable[[], bool] | None = None,
        generation: int | None = None,
        artifact_prefix: str = "",
    ) -> None:
        self.run_id = run_id
        self.role = role
        self.stage = stage
        self.baseline_dir = baseline_dir.resolve()
        self.reproduction_dir = reproduction_dir.resolve() if reproduction_dir is not None else None
        self.candidate_dir = candidate_dir.resolve() if candidate_dir is not None else None
        self.frozen_repro_path = frozen_repro_path
        self.profile = profile
        self.budget = budget
        self.artifacts = artifacts
        self.runner = runner
        self.secrets = tuple(secrets_to_redact)
        self.logger = logger or logging.getLogger("orrry.tools")
        self.lock_health_check = lock_health_check
        self.generation = generation
        self.artifact_prefix = artifact_prefix
        self._lock = threading.Lock()
        self.audit_log: list[ToolAuditEntry] = []
        self.evidence_refs: list[str] = []
        self.recorded_artifacts: list[ArtifactRef] = []

    def read_workspace(self) -> Path:
        """Return workspace root visible to current role."""
        if self.role in ("implement", "review") and self.candidate_dir is not None:
            return self.candidate_dir
        return self.baseline_dir

    def _bound_output(self, text: str) -> str:
        scrubbed = redact_secrets(text, extra_secrets=self.secrets)
        max_bytes = self.budget.limits.max_output_bytes
        raw = scrubbed.encode("utf-8", errors="replace")
        if len(raw) <= max_bytes:
            return scrubbed
        truncated = raw[:max_bytes].decode("utf-8", errors="replace")
        return f"{truncated}\n...[truncated to {max_bytes} bytes]"

    def save_evidence_text(self, call_id: str, kind: str, filename: str, text: str) -> ArtifactRef:
        """Scrub secrets and persist tool output or reproduction text to ArtifactStore."""
        scrubbed = redact_secrets(text, extra_secrets=self.secrets)
        ref = self.artifacts.write_text(
            self.run_id,
            artifact_id=f"{kind}-{call_id}",
            kind=kind,
            relative_path=f"{self.artifact_prefix}evidence/{call_id}_{filename}",
            text=scrubbed,
        )
        with self._lock:
            self.recorded_artifacts.append(ref)
        return ref

    def execute_guarded(
        self,
        tool_id: str,
        allowed_roles: tuple[ToolRole, ...],
        action: Callable[[str], tuple[str, str | None]],
    ) -> str:
        """Execute a tool action with role, lock, budget, redaction, and audit checks."""
        call_id = f"tc-{uuid.uuid4().hex[:12]}"
        started = time.monotonic()
        try:
            if self.role not in allowed_roles:
                raise ToolPolicyError(f"Tool {tool_id!r} is not permitted for role {self.role!r}")
            if self.lock_health_check is not None and not self.lock_health_check():
                raise ToolPolicyError("Advisory run lock connection lost; aborting tool call")
            self.budget.reserve_tool_call()

            output, evidence_ref = action(call_id)
            duration_ms = int((time.monotonic() - started) * 1000)
            with self._lock:
                if evidence_ref:
                    self.evidence_refs.append(evidence_ref)
                self.audit_log.append(
                    ToolAuditEntry(
                        tool_call_id=call_id,
                        role=self.role,
                        tool_id=tool_id,
                        status="ok",
                        duration_ms=duration_ms,
                        evidence_ref=evidence_ref,
                    )
                )
            self.logger.info(
                f"Tool {tool_id} completed",
                extra={
                    "run_id": self.run_id,
                    "stage": self.stage,
                    "tool_id": tool_id,
                    "duration_ms": duration_ms,
                },
            )
            return self._bound_output(output)
        except (ToolPolicyError, BudgetExceededError) as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            msg = redact_secrets(str(exc), extra_secrets=self.secrets)
            with self._lock:
                self.audit_log.append(
                    ToolAuditEntry(
                        tool_call_id=call_id,
                        role=self.role,
                        tool_id=tool_id,
                        status="denied",
                        duration_ms=duration_ms,
                        error=msg,
                    )
                )
            self.logger.warning(
                f"Tool {tool_id} denied: {msg}",
                extra={
                    "run_id": self.run_id,
                    "stage": self.stage,
                    "tool_id": tool_id,
                    "duration_ms": duration_ms,
                    "error_class": type(exc).__name__,
                },
            )
            if isinstance(exc, BudgetExceededError):
                raise
            return f"POLICY_DENIED: {msg}"
        except Exception as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            msg = redact_secrets(str(exc), extra_secrets=self.secrets)
            with self._lock:
                self.audit_log.append(
                    ToolAuditEntry(
                        tool_call_id=call_id,
                        role=self.role,
                        tool_id=tool_id,
                        status="error",
                        duration_ms=duration_ms,
                        error=msg,
                    )
                )
            self.logger.warning(
                f"Tool {tool_id} failed: {msg}",
                extra={
                    "run_id": self.run_id,
                    "stage": self.stage,
                    "tool_id": tool_id,
                    "duration_ms": duration_ms,
                    "error_class": type(exc).__name__,
                },
            )
            return f"TOOL_ERROR: {msg}"
