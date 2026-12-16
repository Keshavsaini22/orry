"""Stage 1: Clone pinned baseline snapshot, load approved skills, and record manifest."""

from __future__ import annotations

from typing import Any

from orrry.ai.skill_loader import load_approved_skills
from orrry.config.repository_profile import RepositoryProfile
from orrry.domain.run_contracts import RunRequest, RunStatus
from orrry.storage.postgres_run_repository import WORKFLOW_VERSION
from orrry.workflow.state import WorkflowDependencies, WorkflowState
from orrry.workspace.git_snapshot import (
    PinnedSnapshot,
    clone_and_pin_snapshot,
    copy_snapshot_to_writable_workspace,
    remove_tree_force,
)


def run_initialize_stage(state: WorkflowState, deps: WorkflowDependencies) -> dict[str, Any]:
    """Prepare read-only pinned baseline, writable reproduction workspace, and manifest."""
    request = RunRequest.model_validate(state["request"])
    profile = RepositoryProfile.model_validate(state["profile"])
    run_work_dir = deps.workspace_root.resolve() / request.run_id
    logger = deps.require_logger()

    deps.runner.verify_no_orphans(request.run_id)
    _, skill_manifest = load_approved_skills(deps.config.skills_dir, profile.skills)

    if (run_work_dir / "baseline").exists():
        remove_tree_force(run_work_dir)

    snapshot: PinnedSnapshot = clone_and_pin_snapshot(
        repository_id=profile.repository_id,
        remote=deps.remote_override or profile.remote,
        base_branch=profile.base_branch,
        dest_dir=run_work_dir,
        base_commit_override=request.base_commit_override,
        git_token=deps.git_token,
        allow_local_remote=deps.allow_local_remote,
        hide_future_commits=True,
    )
    repro_dir = copy_snapshot_to_writable_workspace(snapshot, run_work_dir / "reproduction")

    manifest_ref = deps.artifacts.write_json(
        request.run_id,
        artifact_id="run-manifest",
        kind="manifest",
        relative_path="manifest.json",
        payload={
            "workflow_version": WORKFLOW_VERSION,
            "request_hash": request.canonical_hash(),
            "profile_hash": profile.canonical_hash(),
            "base_commit": snapshot.base_commit,
            "skill_manifest": skill_manifest,
        },
        allow_overwrite=True,
    )

    if deps.run_store is not None:
        deps.run_store.update_run(
            request.run_id,
            status=RunStatus.RUNNING,
            base_commit=snapshot.base_commit,
        )

    logger.info(
        "Initialized pinned snapshot and reproduction workspace",
        extra={"run_id": request.run_id, "stage": "initialize"},
    )
    return {
        "base_commit": snapshot.base_commit,
        "baseline_dir": str(snapshot.baseline_dir),
        "reproduction_dir": str(repro_dir),
        "skill_manifest": skill_manifest,
        "artifacts": [*state["artifacts"], manifest_ref.model_dump(mode="json")],
    }
