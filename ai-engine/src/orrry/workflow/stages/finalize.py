"""Stage 7: Final outcome synthesis, Markdown report, JSON result, and Postgres reconcile."""

from __future__ import annotations

from typing import Any

from orrry.ai.model_factory import ImplementationOutput, InvestigationOutput
from orrry.domain.review_contracts import ReviewReport, ReviewVerdict
from orrry.domain.run_contracts import (
    ArtifactRef,
    CheckResult,
    Outcome,
    ReproductionStatus,
    RunRequest,
    RunResult,
)
from orrry.workflow.prompt_formatters import render_markdown_report
from orrry.workflow.state import WorkflowDependencies, WorkflowState


def run_finalize_stage(state: WorkflowState, deps: WorkflowDependencies) -> dict[str, Any]:
    """Compute final RunResult, persist report.md/result.json, and reconcile Postgres run row."""
    request = RunRequest.model_validate(state["request"])
    raw_inv = state["investigation"]
    investigation = InvestigationOutput.model_validate(raw_inv) if raw_inv else None
    raw_impl = state["implementation"]
    implementation = ImplementationOutput.model_validate(raw_impl) if raw_impl else None
    raw_rev = state["review"]
    review = ReviewReport.model_validate(raw_rev) if raw_rev else None

    repro_status = ReproductionStatus(state["reproduction_status"])
    questions = list(state["questions"])
    limitations = list(state["limitations"])
    if investigation is not None and investigation.missing_information:
        questions.extend(q for q in investigation.missing_information if q not in questions)

    verified_approved = (
        not deps.stop_after_reproduction
        and repro_status == ReproductionStatus.REPRODUCED
        and state["verification_passed"]
        and review is not None
        and review.verdict == ReviewVerdict.APPROVED
        and state["candidate_hash"] is not None
        and review.candidate_hash == state["candidate_hash"]
        and state["patch_ref"] is not None
    )

    if verified_approved:
        outcome = Outcome.VERIFIED_CANDIDATE
        summary = (
            implementation.change_summary
            if implementation is not None
            else "Verified candidate patch and independent review passed."
        )
    elif repro_status == ReproductionStatus.BLOCKED:
        outcome = Outcome.BLOCKED
        summary = (
            investigation.summary
            if investigation is not None
            else "Run blocked by missing environment configuration."
        )
    elif (
        repro_status != ReproductionStatus.REPRODUCED
        and questions
        and not (investigation and investigation.hypotheses)
    ):
        outcome = Outcome.NEEDS_HUMAN_INPUT
        summary = (
            investigation.summary
            if investigation is not None
            else "Additional human input required to reproduce."
        )
    else:
        outcome = Outcome.RESEARCH_COMPLETED
        if investigation is not None:
            summary = investigation.summary
        elif limitations:
            summary = f"Investigation ended without verified fix: {'; '.join(limitations)}"
        else:
            summary = "Investigation completed without verified candidate fix."

    artifacts = [ArtifactRef.model_validate(a) for a in state["artifacts"]]
    checks = [CheckResult.model_validate(c) for c in state["checks"]]

    draft_result = RunResult(
        run_id=request.run_id,
        issue_id=request.issue.id,
        repository_id=request.repository_id,
        outcome=outcome,
        summary=summary,
        base_commit=state["base_commit"],
        candidate_hash=state["candidate_hash"],
        reproduction_status=repro_status,
        evidence_refs=list(dict.fromkeys(state["evidence_refs"])),
        patch_ref=state["patch_ref"],
        checks=checks,
        review=review,
        usage=deps.require_budget().snapshot(),
        limitations=limitations,
        questions=questions,
        artifacts=artifacts,
    )

    report_md = render_markdown_report(draft_result, investigation, implementation)
    report_ref = deps.artifacts.write_text(
        request.run_id,
        artifact_id="investigation-report",
        kind="report",
        relative_path=deps.artifact_relpath("report.md"),
        text=report_md,
        allow_overwrite=True,
    )
    artifacts.append(report_ref)

    final_result = draft_result.model_copy(update={"artifacts": artifacts})
    result_ref = deps.artifacts.write_json(
        request.run_id,
        artifact_id="run-result",
        kind="result",
        relative_path=deps.artifact_relpath("result.json"),
        payload=final_result.to_json_dict(),
        allow_overwrite=True,
    )

    if deps.terminal_committer is not None:
        deps.terminal_committer(final_result, result_ref.relative_path)
    elif deps.run_store is not None:
        deps.run_store.reconcile_terminal_run(final_result, result_ref=result_ref.relative_path)

    return {"result": final_result.to_json_dict()}
