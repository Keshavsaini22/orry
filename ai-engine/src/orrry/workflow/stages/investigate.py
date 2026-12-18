"""Stage 2: Bounded root-cause investigation and reproduction test creation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage

from orrry.ai.model_factory import (
    BudgetModelCallbackHandler,
    InvestigationOutput,
    create_or_get_chat_model,
    create_structured_agent,
    load_prompt_template,
    wrap_model_with_retry,
)
from orrry.ai.skill_loader import load_approved_skills
from orrry.ai.tools.langchain_bindings import create_investigation_tools
from orrry.config.repository_profile import RepositoryProfile
from orrry.domain.run_contracts import RunRequest
from orrry.security.budget_guard import BudgetExceededError
from orrry.workflow.prompt_formatters import format_investigation_prompt
from orrry.workflow.state import WorkflowDependencies, WorkflowState, create_role_toolkit


def run_investigation_stage(state: WorkflowState, deps: WorkflowDependencies) -> dict[str, Any]:
    """Invoke the Investigation agent against baseline/reproduction workspaces."""
    request = RunRequest.model_validate(state["request"])
    profile = RepositoryProfile.model_validate(state["profile"])
    baseline_dir = Path(state["baseline_dir"] or "")
    repro_dir = Path(state["reproduction_dir"] or "")
    attempt = state["attempt"] + 1
    budget = deps.require_budget()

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
        role="investigate",
        profile=profile,
        baseline_dir=baseline_dir,
        reproduction_dir=repro_dir,
    )
    agent = create_structured_agent(
        name="investigation_agent",
        model=chat_model,
        tools=create_investigation_tools(toolkit),
        system_prompt=load_prompt_template("investigate"),
        response_format=InvestigationOutput,
    )

    user_prompt = format_investigation_prompt(request, profile, skills, state["gate_feedback"])
    limitations = list(state["limitations"])
    investigation_dict = state["investigation"]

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
        if isinstance(structured, InvestigationOutput):
            budget.record_hypotheses(len(structured.hypotheses))
            investigation_dict = structured.model_dump(mode="json")
        else:
            limitations.append("Investigation agent did not return structured InvestigationOutput")
    except BudgetExceededError as exc:
        limitations.append(f"Budget limit reached during investigation: {exc}")

    merged_evidence = list(dict.fromkeys([*state["evidence_refs"], *executor.evidence_refs]))
    merged_artifacts = [
        *state["artifacts"],
        *[a.model_dump(mode="json") for a in executor.recorded_artifacts],
    ]
    return {
        "attempt": attempt,
        "investigation": investigation_dict,
        "evidence_refs": merged_evidence,
        "artifacts": merged_artifacts,
        "limitations": limitations,
    }
