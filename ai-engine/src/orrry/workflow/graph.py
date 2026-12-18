"""Phase 1 LangGraph StateGraph wiring and execution entrypoints."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from orrry.config.repository_profile import RepositoryProfile
from orrry.domain.run_contracts import RunRequest, RunResult
from orrry.security.budget_guard import RunBudgetEnforcer
from orrry.storage.errors import OwnershipLostError
from orrry.workflow.stages.evidence_gate import (
    route_after_evidence_gate,
    run_evidence_gate_stage,
)
from orrry.workflow.stages.finalize import run_finalize_stage
from orrry.workflow.stages.implement import run_implementation_stage
from orrry.workflow.stages.initialize import run_initialize_stage
from orrry.workflow.stages.investigate import run_investigation_stage
from orrry.workflow.stages.review import route_after_review, run_review_stage
from orrry.workflow.stages.verify_candidate import route_after_verification, run_verification_stage
from orrry.workflow.state import (
    WorkflowDependencies,
    WorkflowState,
    create_initial_workflow_state,
)
from orrry.workspace.git_snapshot import remove_tree_force


def _wrap_stage_with_ownership_check(
    stage_fn: Callable[[WorkflowState, WorkflowDependencies], dict[str, Any]],
    deps: WorkflowDependencies,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def _guarded(state: WorkflowState) -> dict[str, Any]:
        if deps.lock_health_check is not None and not deps.lock_health_check():
            raise OwnershipLostError("Run ownership or advisory lock lost before stage boundary")
        return stage_fn(state, deps)

    return _guarded


def build_bugfix_workflow_graph(
    deps: WorkflowDependencies,
    *,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
) -> Any:
    """Compile the Phase 1 LangGraph workflow connecting all seven stages."""
    runtime_deps = replace(
        deps,
        budget=deps.budget or RunBudgetEnforcer(deps.config.budgets),
        logger=deps.logger or logging.getLogger("orrry.workflow"),
    )

    builder = StateGraph(WorkflowState)
    builder.add_node(
        "initialize", _wrap_stage_with_ownership_check(run_initialize_stage, runtime_deps)
    )
    builder.add_node(
        "investigate", _wrap_stage_with_ownership_check(run_investigation_stage, runtime_deps)
    )
    builder.add_node(
        "evidence_gate",
        _wrap_stage_with_ownership_check(run_evidence_gate_stage, runtime_deps),
    )
    builder.add_node(
        "implement", _wrap_stage_with_ownership_check(run_implementation_stage, runtime_deps)
    )
    builder.add_node(
        "verify", _wrap_stage_with_ownership_check(run_verification_stage, runtime_deps)
    )
    builder.add_node("review", _wrap_stage_with_ownership_check(run_review_stage, runtime_deps))
    builder.add_node("finalize", _wrap_stage_with_ownership_check(run_finalize_stage, runtime_deps))

    builder.add_edge(START, "initialize")
    builder.add_edge("initialize", "investigate")
    builder.add_edge("investigate", "evidence_gate")
    builder.add_conditional_edges(
        "evidence_gate",
        partial(route_after_evidence_gate, deps=runtime_deps),
        {"investigate": "investigate", "implement": "implement", "finalize": "finalize"},
    )
    builder.add_edge("implement", "verify")
    builder.add_conditional_edges(
        "verify",
        partial(route_after_verification, deps=runtime_deps),
        {"review": "review", "implement": "implement", "finalize": "finalize"},
    )
    builder.add_conditional_edges(
        "review",
        partial(route_after_review, deps=runtime_deps),
        {"implement": "implement", "finalize": "finalize"},
    )
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer)


def run_bugfix_workflow(
    request: RunRequest,
    profile: RepositoryProfile,
    deps: WorkflowDependencies,
    *,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    resume: bool = False,
) -> RunResult:
    """Execute or resume the Phase 1 workflow for a validated request and profile."""
    graph = build_bugfix_workflow_graph(deps, checkpointer=checkpointer)
    config = {"configurable": {"thread_id": request.run_id}}
    run_work_dir = deps.run_workspace_dir(request.run_id)
    try:
        graph_input = None if resume else create_initial_workflow_state(request, profile, deps)
        final_state = graph.invoke(graph_input, config=config)
        return RunResult.model_validate(final_state["result"])
    finally:
        if deps.execution_generation is not None:
            deps.runner.cleanup_orphans(request.run_id, generation=deps.execution_generation)
        else:
            deps.runner.cleanup_orphans(request.run_id)
        remove_tree_force(run_work_dir)
