"""Shared LangGraph workflow state, runtime dependencies, and stage helpers."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from langchain_core.language_models import BaseChatModel

from orrry.ai.tools.policy_gateway import GuardedToolExecutor, ToolRole
from orrry.ai.tools.repo_handlers import WorkspaceToolKit
from orrry.config.engine import EngineConfig
from orrry.config.repository_profile import RepositoryProfile
from orrry.domain.run_contracts import ReproductionStatus, RunRequest, RunResult
from orrry.security.budget_guard import BudgetExceededError, RunBudgetEnforcer
from orrry.storage.artifact_store import ArtifactStore
from orrry.storage.postgres_run_repository import PostgresRunRepository
from orrry.workspace.docker_runner import DockerSandboxRunner


class WorkflowState(TypedDict):
    """Serializable LangGraph parent state for the Phase 1 workflow."""

    request: dict[str, Any]
    profile: dict[str, Any]
    base_commit: str | None
    baseline_dir: str | None
    reproduction_dir: str | None
    candidate_dir: str | None
    skill_manifest: dict[str, str]
    attempt: int
    max_attempts: int
    fix_attempt: int
    max_fix_attempts: int
    gate_feedback: str | None
    fix_feedback: str | None
    investigation: dict[str, Any] | None
    implementation: dict[str, Any] | None
    reproduction_status: str
    frozen_repro_path: str | None
    frozen_repro_artifact: dict[str, Any] | None
    candidate_hash: str | None
    patch_ref: str | None
    diff_text: str | None
    verification_passed: bool
    review: dict[str, Any] | None
    evidence_refs: list[str]
    artifacts: list[dict[str, Any]]
    checks: list[dict[str, Any]]
    limitations: list[str]
    questions: list[str]
    result: dict[str, Any] | None


@dataclass
class WorkflowDependencies:
    """Injected runtime dependencies for executing the Phase 1 workflow."""

    config: EngineConfig
    artifacts: ArtifactStore
    runner: DockerSandboxRunner
    workspace_root: Path
    model: BaseChatModel | None = None
    run_store: PostgresRunRepository | None = None
    budget: RunBudgetEnforcer | None = None
    logger: logging.Logger | None = None
    git_token: str | None = None
    allow_local_remote: bool = False
    remote_override: str | None = None
    max_investigation_attempts: int = 2
    stop_after_reproduction: bool = False
    lock_health_check: Any = None
    execution_generation: int | None = None
    worker_id: str | None = None
    base_commit_updater: Callable[[str], None] | None = None
    terminal_committer: Callable[[RunResult, str], None] | None = None

    def run_workspace_dir(self, run_id: str) -> Path:
        """Return workspace directory scoped to run_id (and execution_generation when scheduled)."""
        base = self.workspace_root.resolve() / run_id
        if self.execution_generation is not None:
            return base / f"attempt-{self.execution_generation}"
        return base

    def artifact_prefix(self) -> str:
        """Return attempt-scoped artifact relative prefix when running under scheduler."""
        if self.execution_generation is not None:
            return f"attempts/{self.execution_generation}/"
        return ""

    def artifact_relpath(self, relative_path: str) -> str:
        """Prefix relative_path cleanly for scheduled generation isolation."""
        return f"{self.artifact_prefix()}{relative_path}"

    def collect_secrets(self) -> list[str]:
        """Collect configured secret values plus optional runtime git token."""
        secrets = self.config.collect_secret_values()
        if self.git_token:
            secrets.append(self.git_token)
        return secrets

    def require_budget(self) -> RunBudgetEnforcer:
        """Return initialized RunBudgetEnforcer (lazily creating one if omitted)."""
        if self.budget is None:
            self.budget = RunBudgetEnforcer(self.config.budgets)
        return self.budget

    def require_logger(self) -> logging.Logger:
        """Return configured workflow logger."""
        return self.logger or logging.getLogger("orrry.workflow")


def has_remaining_budget(budget: RunBudgetEnforcer) -> bool:
    """Return True if time, tool-call, and estimated-cost budgets still have headroom."""
    try:
        budget.check_time_budget()
        snap = budget.snapshot()
        return (
            snap.tool_calls < budget.limits.max_tool_calls
            and snap.estimated_cost_usd < budget.limits.max_estimated_cost_usd
        )
    except BudgetExceededError:
        return False


def create_role_toolkit(
    *,
    deps: WorkflowDependencies,
    run_id: str,
    role: ToolRole,
    profile: RepositoryProfile,
    baseline_dir: Path,
    reproduction_dir: Path | None = None,
    candidate_dir: Path | None = None,
    frozen_repro_path: str | None = None,
) -> tuple[GuardedToolExecutor, WorkspaceToolKit]:
    """Construct a policy-guarded executor and toolkit shared across workflow stages."""
    executor = GuardedToolExecutor(
        run_id=run_id,
        role=role,
        stage=role,
        baseline_dir=baseline_dir,
        reproduction_dir=reproduction_dir,
        candidate_dir=candidate_dir,
        frozen_repro_path=frozen_repro_path,
        profile=profile,
        budget=deps.require_budget(),
        artifacts=deps.artifacts,
        runner=deps.runner,
        secrets_to_redact=deps.collect_secrets(),
        logger=deps.require_logger(),
        lock_health_check=deps.lock_health_check,
        generation=deps.execution_generation,
        artifact_prefix=deps.artifact_prefix(),
    )
    return executor, WorkspaceToolKit(executor)


def create_initial_workflow_state(
    request: RunRequest,
    profile: RepositoryProfile,
    deps: WorkflowDependencies,
) -> WorkflowState:
    """Create the initial JSON-serializable LangGraph state for a new run."""
    return {
        "request": request.model_dump(mode="json"),
        "profile": profile.model_dump(mode="json"),
        "base_commit": None,
        "baseline_dir": None,
        "reproduction_dir": None,
        "candidate_dir": None,
        "skill_manifest": {},
        "attempt": 0,
        "max_attempts": deps.max_investigation_attempts,
        "fix_attempt": 0,
        "max_fix_attempts": deps.config.budgets.max_fix_attempts,
        "gate_feedback": None,
        "fix_feedback": None,
        "investigation": None,
        "implementation": None,
        "reproduction_status": ReproductionStatus.NOT_REPRODUCED.value,
        "frozen_repro_path": None,
        "frozen_repro_artifact": None,
        "candidate_hash": None,
        "patch_ref": None,
        "diff_text": None,
        "verification_passed": False,
        "review": None,
        "evidence_refs": [],
        "artifacts": [],
        "checks": [],
        "limitations": [],
        "questions": [],
        "result": None,
    }
