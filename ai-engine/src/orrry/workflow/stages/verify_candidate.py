"""Stage 5: Trusted candidate verification gate (diff policy, red->green, profile checks)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orrry.config.repository_profile import RepositoryProfile
from orrry.domain.run_contracts import ArtifactRef, RunRequest
from orrry.workflow.state import WorkflowDependencies, WorkflowState, has_remaining_budget
from orrry.workspace.candidate_verifier import verify_candidate_patch_and_checks


def run_verification_stage(state: WorkflowState, deps: WorkflowDependencies) -> dict[str, Any]:
    """Run independent verification outside LLM control against the candidate workspace."""
    request = RunRequest.model_validate(state["request"])
    profile = RepositoryProfile.model_validate(state["profile"])
    cand_dir_str = state["candidate_dir"]
    frozen_path = state["frozen_repro_path"]
    raw_frozen_art = state["frozen_repro_artifact"]

    if not cand_dir_str or not Path(cand_dir_str).is_dir() or not frozen_path or not raw_frozen_art:
        return {
            "verification_passed": False,
            "fix_feedback": "Candidate workspace or frozen reproduction artifact is missing.",
        }

    frozen_ref = ArtifactRef.model_validate(raw_frozen_art)
    outcome = verify_candidate_patch_and_checks(
        run_id=request.run_id,
        attempt=state["fix_attempt"],
        candidate_dir=Path(cand_dir_str),
        workspace_parent=deps.run_workspace_dir(request.run_id),
        profile=profile,
        artifacts=deps.artifacts,
        runner=deps.runner,
        frozen_repro_path=frozen_path,
        frozen_repro_artifact=frozen_ref,
        secrets_to_redact=deps.collect_secrets(),
        max_output_bytes=deps.config.budgets.max_output_bytes,
        generation=deps.execution_generation,
        artifact_prefix=deps.artifact_prefix(),
    )

    prior_gate_checks = [
        c for c in state["checks"] if str(c.get("name", "")).startswith("evidence-gate-")
    ]
    updated_checks = [*prior_gate_checks, *[c.model_dump(mode="json") for c in outcome.checks]]
    merged_evidence = list(dict.fromkeys([*state["evidence_refs"], *outcome.evidence_refs]))
    merged_artifacts = [
        *state["artifacts"],
        *[a.model_dump(mode="json") for a in outcome.artifacts],
    ]

    return {
        "candidate_hash": outcome.candidate_hash,
        "patch_ref": outcome.patch_ref,
        "diff_text": outcome.diff_text,
        "verification_passed": outcome.passed,
        "fix_feedback": "; ".join(outcome.failure_reasons) if outcome.failure_reasons else None,
        "checks": updated_checks,
        "evidence_refs": merged_evidence,
        "artifacts": merged_artifacts,
        "limitations": (
            [*state["limitations"], *outcome.failure_reasons]
            if not outcome.passed
            else state["limitations"]
        ),
    }


def route_after_verification(state: WorkflowState, deps: WorkflowDependencies) -> str:
    """Route to independent review, retry implementation, or finalize."""
    if state["verification_passed"]:
        return "review"
    if not has_remaining_budget(deps.require_budget()):
        return "finalize"
    if state["fix_attempt"] < state["max_fix_attempts"]:
        return "implement"
    return "finalize"
