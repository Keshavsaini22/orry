"""Stage 3: Independent evidence gate verifying reproduction failure on pinned baseline."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orrry.ai.model_factory import InvestigationOutput
from orrry.config.repository_profile import RepositoryProfile
from orrry.domain.run_contracts import CheckResult, CheckStatus, ReproductionStatus, RunRequest
from orrry.workflow.state import WorkflowDependencies, WorkflowState, has_remaining_budget
from orrry.workspace.git_snapshot import (
    PinnedSnapshot,
    copy_snapshot_to_writable_workspace,
    remove_tree_force,
)


def run_evidence_gate_stage(state: WorkflowState, deps: WorkflowDependencies) -> dict[str, Any]:
    """Verify the declared reproduction test actually fails on a fresh pinned baseline copy."""
    request = RunRequest.model_validate(state["request"])
    profile = RepositoryProfile.model_validate(state["profile"])
    baseline_dir = Path(state["baseline_dir"] or "")
    repro_dir = Path(state["reproduction_dir"] or "")
    raw_inv = state["investigation"]

    if raw_inv is None:
        return {
            "reproduction_status": ReproductionStatus.NOT_REPRODUCED.value,
            "gate_feedback": "No structured investigation output was produced.",
        }

    investigation = InvestigationOutput.model_validate(raw_inv)
    repro_path = investigation.reproduction_test_path
    if not repro_path:
        return {
            "reproduction_status": ReproductionStatus.NOT_REPRODUCED.value,
            "gate_feedback": (
                "Investigation did not specify reproduction_test_path. "
                "Write a failing test with write_reproduction and verify it."
            ),
        }

    candidate_repro_file = (repro_dir / repro_path).resolve()
    if not candidate_repro_file.is_relative_to(repro_dir.resolve()) or (
        not candidate_repro_file.is_file()
    ):
        return {
            "reproduction_status": ReproductionStatus.NOT_REPRODUCED.value,
            "gate_feedback": (
                f"Declared reproduction test {repro_path!r} does not exist "
                "in reproduction workspace."
            ),
        }

    if not profile.reproduction_runner:
        return {
            "reproduction_status": ReproductionStatus.BLOCKED.value,
            "gate_feedback": None,
            "limitations": [
                *state["limitations"],
                "RepositoryProfile has no reproduction_runner configured "
                "for independent gate check.",
            ],
        }

    frozen_bytes = candidate_repro_file.read_bytes()
    frozen_ref = deps.artifacts.write_bytes(
        request.run_id,
        artifact_id=f"frozen-repro-{state['attempt']}",
        kind="frozen_reproduction",
        relative_path=deps.artifact_relpath(
            f"frozen_reproduction/attempt_{state['attempt']}_{Path(repro_path).name}"
        ),
        data=frozen_bytes,
        allow_overwrite=True,
    )

    gate_ws_parent = deps.run_workspace_dir(request.run_id)
    gate_ws = gate_ws_parent / f"gate_verify_{state['attempt']}"
    if gate_ws.exists():
        remove_tree_force(gate_ws)
    baseline_snapshot = PinnedSnapshot(
        repository_id=profile.repository_id,
        base_branch=profile.base_branch,
        base_commit=state["base_commit"] or "",
        baseline_dir=baseline_dir,
    )
    copy_snapshot_to_writable_workspace(baseline_snapshot, gate_ws)
    try:
        dest_test = (gate_ws / repro_path).resolve()
        if not dest_test.is_relative_to(gate_ws.resolve()):
            raise ValueError(f"Unsafe reproduction path: {repro_path}")
        dest_test.parent.mkdir(parents=True, exist_ok=True)
        dest_test.write_bytes(frozen_bytes)

        gate_argv = [*profile.reproduction_runner, repro_path]
        gate_kwargs: dict[str, Any] = {
            "run_id": request.run_id,
            "role": "baseline",
            "workspace_dir": gate_ws,
            "command_argv": gate_argv,
            "profile": profile,
            "read_only_workspace": True,
            "secrets_to_redact": deps.collect_secrets(),
            "max_output_bytes": deps.config.budgets.max_output_bytes,
        }
        if deps.execution_generation is not None:
            gate_kwargs["generation"] = deps.execution_generation
        out = deps.runner.execute_in_container(**gate_kwargs)
    finally:
        remove_tree_force(gate_ws)

    log_text = (
        f"attempt={state['attempt']}\nrepro_path={repro_path}\n"
        f"frozen_sha256={frozen_ref.sha256}\nexit_code={out.exit_code}\n"
        f"timed_out={out.timed_out}\n"
        f"--- STDOUT ---\n{out.stdout}\n--- STDERR ---\n{out.stderr}\n"
    )
    log_ref = deps.artifacts.write_text(
        request.run_id,
        artifact_id=f"gate-log-{state['attempt']}",
        kind="gate_verification",
        relative_path=deps.artifact_relpath(f"evidence/gate_attempt_{state['attempt']}.log"),
        text=log_text,
        allow_overwrite=True,
    )

    reproduced = out.exit_code != 0 and not out.timed_out
    check_record = CheckResult(
        name=f"evidence-gate-attempt-{state['attempt']}",
        status=CheckStatus.FAIL if reproduced else CheckStatus.ERROR,
        required=False,
        duration_seconds=out.duration_seconds,
        exit_code=out.exit_code,
        evidence_ref=log_ref.relative_path,
    )

    artifacts = [
        *state["artifacts"],
        frozen_ref.model_dump(mode="json"),
        log_ref.model_dump(mode="json"),
    ]
    evidence_refs = [*state["evidence_refs"], frozen_ref.relative_path, log_ref.relative_path]

    if reproduced:
        return {
            "reproduction_status": ReproductionStatus.REPRODUCED.value,
            "frozen_repro_path": repro_path,
            "frozen_repro_artifact": frozen_ref.model_dump(mode="json"),
            "gate_feedback": None,
            "artifacts": artifacts,
            "evidence_refs": evidence_refs,
            "checks": [*state["checks"], check_record.model_dump(mode="json")],
        }

    reason = (
        "Reproduction test timed out on pinned baseline."
        if out.timed_out
        else "Reproduction test exited 0 on pinned baseline (did not demonstrate failure)."
    )
    return {
        "reproduction_status": ReproductionStatus.NOT_REPRODUCED.value,
        "gate_feedback": reason,
        "artifacts": artifacts,
        "evidence_refs": evidence_refs,
        "checks": [*state["checks"], check_record.model_dump(mode="json")],
    }


def route_after_evidence_gate(state: WorkflowState, deps: WorkflowDependencies) -> str:
    """Route to implement, retry investigate, or finalize after the evidence gate."""
    if state["reproduction_status"] == ReproductionStatus.REPRODUCED.value:
        if deps.stop_after_reproduction:
            return "finalize"
        raw_inv = state["investigation"]
        inv = InvestigationOutput.model_validate(raw_inv) if raw_inv else None
        if inv is not None and inv.root_cause:
            return "implement"
        return "finalize"
    if state["reproduction_status"] == ReproductionStatus.BLOCKED.value:
        return "finalize"
    if not has_remaining_budget(deps.require_budget()):
        return "finalize"
    if state["attempt"] < state["max_attempts"]:
        return "investigate"
    return "finalize"
