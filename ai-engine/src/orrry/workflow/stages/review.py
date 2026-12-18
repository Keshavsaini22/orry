"""Stage 6: Independent read-only code review bound to verified candidate_hash."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage

from orrry.ai.model_factory import (
    BudgetModelCallbackHandler,
    create_or_get_chat_model,
    create_structured_agent,
    load_prompt_template,
    wrap_model_with_retry,
)
from orrry.ai.tools.langchain_bindings import create_review_tools
from orrry.config.repository_profile import RepositoryProfile
from orrry.domain.review_contracts import FindingSeverity, ReviewReport, ReviewVerdict
from orrry.domain.run_contracts import CheckResult, RunRequest
from orrry.security.budget_guard import BudgetExceededError
from orrry.workflow.prompt_formatters import format_review_prompt
from orrry.workflow.state import (
    WorkflowDependencies,
    WorkflowState,
    create_role_toolkit,
    has_remaining_budget,
)


def run_review_stage(state: WorkflowState, deps: WorkflowDependencies) -> dict[str, Any]:
    """Run the read-only Review agent and reject stale or hash-mismatched approvals."""
    request = RunRequest.model_validate(state["request"])
    profile = RepositoryProfile.model_validate(state["profile"])
    baseline_dir = Path(state["baseline_dir"] or "")
    candidate_dir = Path(state["candidate_dir"] or "")
    candidate_hash = state["candidate_hash"] or ""
    base_commit = state["base_commit"] or ""
    diff_text = state["diff_text"] or ""
    checks = [CheckResult.model_validate(c) for c in state["checks"]]
    budget = deps.require_budget()

    chat_model = wrap_model_with_retry(
        create_or_get_chat_model(deps.config.model, injected_model=deps.model),
        model_config=deps.config.model,
        budget=budget,
        ownership_check=deps.lock_health_check,
    )
    _, toolkit = create_role_toolkit(
        deps=deps,
        run_id=request.run_id,
        role="review",
        profile=profile,
        baseline_dir=baseline_dir,
        candidate_dir=candidate_dir,
    )
    agent = create_structured_agent(
        name="review_agent",
        model=chat_model,
        tools=create_review_tools(toolkit),
        system_prompt=load_prompt_template("review"),
        response_format=ReviewReport,
    )

    user_prompt = format_review_prompt(
        request,
        base_commit=base_commit,
        candidate_hash=candidate_hash,
        diff_text=diff_text,
        checks=checks,
    )

    limitations = list(state["limitations"])
    review_report: ReviewReport | None = None
    fix_feedback: str | None = None

    model_callback = BudgetModelCallbackHandler(
        budget=budget,
        model_config=deps.config.model,
        ownership_check=deps.lock_health_check,
    )
    try:
        response = agent.invoke(
            {"messages": [HumanMessage(content=user_prompt)]},
            config={
                "callbacks": [model_callback],
                "recursion_limit": deps.config.budgets.max_graph_recursion,
            },
        )

        structured = response.get("structured_response")
        if not isinstance(structured, ReviewReport):
            limitations.append("Review agent did not return a valid ReviewReport.")
            review_report = ReviewReport(
                verdict=ReviewVerdict.INCONCLUSIVE,
                candidate_hash=candidate_hash,
                summary="Invalid review output format.",
                findings=[],
            )
        elif structured.candidate_hash != candidate_hash:
            limitations.append(
                "Review candidate_hash mismatch; rejecting stale/mismatched approval."
            )
            review_report = ReviewReport(
                verdict=ReviewVerdict.INCONCLUSIVE,
                candidate_hash=candidate_hash,
                summary="Review candidate_hash did not match verified candidate.",
                findings=structured.findings,
            )
        else:
            review_report = structured
    except BudgetExceededError as exc:
        limitations.append(f"Budget limit reached during review: {exc}")
        review_report = ReviewReport(
            verdict=ReviewVerdict.INCONCLUSIVE,
            candidate_hash=candidate_hash,
            summary=f"Review aborted due to budget limit: {exc}",
            findings=[],
        )

    if review_report.verdict == ReviewVerdict.CHANGES_REQUIRED:
        blocking = [
            f.explanation for f in review_report.findings if f.severity == FindingSeverity.BLOCKING
        ]
        fix_feedback = "; ".join(blocking) if blocking else review_report.summary

    review_ref = deps.artifacts.write_json(
        request.run_id,
        artifact_id=f"review-attempt-{state['fix_attempt']}",
        kind="review",
        relative_path=deps.artifact_relpath(f"evidence/review_attempt_{state['fix_attempt']}.json"),
        payload=review_report.model_dump(mode="json"),
        allow_overwrite=True,
    )
    return {
        "review": review_report.model_dump(mode="json"),
        "fix_feedback": fix_feedback,
        "evidence_refs": list(dict.fromkeys([*state["evidence_refs"], review_ref.relative_path])),
        "artifacts": [*state["artifacts"], review_ref.model_dump(mode="json")],
        "limitations": limitations,
    }


def route_after_review(state: WorkflowState, deps: WorkflowDependencies) -> str:
    """Route to finalize on approval/exhaustion, or loop to implement on CHANGES_REQUIRED."""
    raw_rev = state["review"]
    if raw_rev is None:
        return "finalize"
    review = ReviewReport.model_validate(raw_rev)
    if review.verdict == ReviewVerdict.APPROVED:
        return "finalize"
    if (
        review.verdict == ReviewVerdict.CHANGES_REQUIRED
        and has_remaining_budget(deps.require_budget())
        and state["fix_attempt"] < state["max_fix_attempts"]
    ):
        return "implement"
    return "finalize"
