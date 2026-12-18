"""Stage 4: Isolated candidate implementation against confirmed root cause."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage

from orrry.ai.model_factory import (
    BudgetModelCallbackHandler,
    ImplementationOutput,
    InvestigationOutput,
    create_or_get_chat_model,
    create_structured_agent,
    load_prompt_template,
    wrap_model_with_retry,
)
from orrry.ai.skill_loader import load_approved_skills
from orrry.ai.tools.langchain_bindings import create_implementation_tools
from orrry.config.repository_profile import RepositoryProfile
from orrry.domain.run_contracts import RunRequest
from orrry.security.budget_guard import BudgetExceededError
from orrry.workflow.prompt_formatters import format_implementation_prompt
from orrry.workflow.state import WorkflowDependencies, WorkflowState, create_role_toolkit
from orrry.workspace.git_snapshot import PinnedSnapshot, copy_snapshot_to_writable_workspace


def run_implementation_stage(state: WorkflowState, deps: WorkflowDependencies) -> dict[str, Any]:
    """Invoke the Implementation agent on an isolated writable candidate workspace."""
    request = RunRequest.model_validate(state["request"])
    profile = RepositoryProfile.model_validate(state["profile"])
    baseline_dir = Path(state["baseline_dir"] or "")
    investigation = InvestigationOutput.model_validate(state["investigation"])
    frozen_repro_path = state["frozen_repro_path"] or ""
    budget = deps.require_budget()

    limitations = list(state["limitations"])
    try:
        fix_attempt = budget.reserve_fix_attempt()
    except BudgetExceededError as exc:
        limitations.append(f"Fix attempt budget reached: {exc}")
        return {"limitations": limitations, "verification_passed": False, "review": None}

    run_work_dir = deps.run_workspace_dir(request.run_id)
    candidate_dir_str = state["candidate_dir"]
    if candidate_dir_str and Path(candidate_dir_str).is_dir():
        candidate_dir = Path(candidate_dir_str)
    else:
        snap = PinnedSnapshot(
            repository_id=profile.repository_id,
            base_branch=profile.base_branch,
            base_commit=state["base_commit"] or "",
            baseline_dir=baseline_dir,
        )
        candidate_dir = copy_snapshot_to_writable_workspace(snap, run_work_dir / "candidate")

    skills, _ = load_approved_skills(deps.config.skills_dir, profile.skills)
    chat_model = wrap_model_with_retry(
        create_or_get_chat_model(deps.config.model, injected_model=deps.model),
        model_config=deps.config.model,
        budget=budget,
        ownership_check=deps.lock_health_check,
    )
    executor, toolkit = create_role_toolkit(
        deps=deps,
        run_id=request.run_id,
        role="implement",
        profile=profile,
        baseline_dir=baseline_dir,
        candidate_dir=candidate_dir,
        frozen_repro_path=frozen_repro_path,
    )
    agent = create_structured_agent(
        name="implementation_agent",
        model=chat_model,
        tools=create_implementation_tools(toolkit),
        system_prompt=load_prompt_template("fix"),
        response_format=ImplementationOutput,
    )

    frozen_repro_content: str | None = None
    raw_frozen_art = state["frozen_repro_artifact"]
    if isinstance(raw_frozen_art, dict) and raw_frozen_art.get("relative_path"):
        try:
            frozen_repro_content = deps.artifacts.read_bytes(
                request.run_id, raw_frozen_art["relative_path"]
            ).decode("utf-8", errors="replace")
        except Exception:
            frozen_repro_content = None

    user_prompt = format_implementation_prompt(
        request,
        profile,
        skills,
        investigation,
        frozen_repro_path,
        state["fix_feedback"],
        frozen_repro_content=frozen_repro_content,
    )
    impl_dict = state["implementation"]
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
        if isinstance(structured, ImplementationOutput):
            impl_dict = structured.model_dump(mode="json")
        else:
            limitations.append(
                "Implementation agent did not return structured ImplementationOutput"
            )
    except BudgetExceededError as exc:
        limitations.append(f"Budget limit reached during implementation: {exc}")

    merged_evidence = list(dict.fromkeys([*state["evidence_refs"], *executor.evidence_refs]))
    merged_artifacts = [
        *state["artifacts"],
        *[a.model_dump(mode="json") for a in executor.recorded_artifacts],
    ]
    # Any new edit invalidates previous verification and review.
    return {
        "candidate_dir": str(candidate_dir),
        "fix_attempt": fix_attempt,
        "implementation": impl_dict,
        "verification_passed": False,
        "review": None,
        "evidence_refs": merged_evidence,
        "artifacts": merged_artifacts,
        "limitations": limitations,
    }
