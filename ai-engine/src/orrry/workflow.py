"""Phase 1 LangGraph workflow: Initialize -> Investigate -> Gate -> Fix -> Verify -> Review."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from orrry.agents.factory import (
    ImplementationOutput,
    InvestigationOutput,
    build_role_agent,
    load_prompt,
    resolve_chat_model,
)
from orrry.artifacts import ArtifactStore
from orrry.budget import BudgetExceededError, BudgetTracker
from orrry.config import EngineConfig, RepositoryProfile
from orrry.models import (
    ArtifactRef,
    CheckResult,
    CheckStatus,
    FindingSeverity,
    Outcome,
    ReproductionStatus,
    ReviewReport,
    ReviewVerdict,
    RunRequest,
    RunResult,
    RunStatus,
)
from orrry.persistence import WORKFLOW_VERSION, RunStore
from orrry.sandbox import (
    DockerSandboxRunner,
    PinnedSnapshot,
    create_workspace_copy,
    prepare_pinned_snapshot,
    remove_tree_force,
)
from orrry.skills import LoadedSkill, load_approved_skills
from orrry.tools import (
    ToolGateway,
    build_implementation_tools,
    build_investigation_tools,
    build_review_tools,
    extract_tool_usage_tokens,
)
from orrry.verification import verify_candidate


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
class WorkflowDeps:
    """Injected runtime dependencies for executing the Phase 1 workflow."""

    config: EngineConfig
    artifacts: ArtifactStore
    runner: DockerSandboxRunner
    workspace_root: Path
    model: BaseChatModel | None = None
    run_store: RunStore | None = None
    budget: BudgetTracker | None = None
    logger: logging.Logger | None = None
    git_token: str | None = None
    allow_local_remote: bool = False
    remote_override: str | None = None
    max_investigation_attempts: int = 2
    stop_after_reproduction: bool = False
    lock_health_check: Any = None


# Backwards-compatible alias for Step 4 tests/callers.
VerticalSliceDeps = WorkflowDeps


def _format_skills_section(skills: list[LoadedSkill]) -> list[str]:
    if not skills:
        return []
    lines = ["", "=== APPROVED ENGINEERING GUIDANCE (CONTEXT ONLY) ==="]
    for skill in skills:
        lines.append(f"## Skill: {skill.skill_id} (sha256={skill.sha256[:12]})")
        lines.append(skill.content.strip())
    lines.append("=== END GUIDANCE ===")
    return lines


def _format_investigation_prompt_input(
    request: RunRequest,
    profile: RepositoryProfile,
    skills: list[LoadedSkill],
    gate_feedback: str | None,
) -> str:
    issue = request.issue
    sections = [
        "Investigate the following issue on the pinned repository baseline.",
        "",
        "=== UNTRUSTED ISSUE DATA START ===",
        f"Issue ID: {issue.id}",
        f"Title: {issue.title}",
        f"Description:\n{issue.description}",
        f"Expected behavior: {issue.expected_behavior or '(not specified)'}",
        f"Actual behavior: {issue.actual_behavior or '(not specified)'}",
        "Reproduction steps:",
        *([f"- {step}" for step in issue.reproduction_steps] or ["- (none provided)"]),
        "Acceptance criteria:",
        *([f"- {ac}" for ac in issue.acceptance_criteria] or ["- (none provided)"]),
        "=== UNTRUSTED ISSUE DATA END ===",
        "",
        "Repository profile capabilities:",
        f"- repository_id: {profile.repository_id}",
        f"- available checks (via run_check): {[c.name for c in profile.checks]}",
        f"- reproduction_runner: {profile.reproduction_runner or '(not configured)'}",
        f"- allowed_write_paths: {profile.allowed_write_paths or ['(any non-protected path)']}",
        *_format_skills_section(skills),
    ]
    if gate_feedback:
        sections.extend(
            [
                "",
                "Previous Evidence Gate feedback (address this in your next attempt):",
                gate_feedback,
            ]
        )
    return "\n".join(sections)


def _format_implementation_prompt_input(
    request: RunRequest,
    profile: RepositoryProfile,
    skills: list[LoadedSkill],
    investigation: InvestigationOutput,
    frozen_repro_path: str,
    fix_feedback: str | None,
    frozen_repro_content: str | None = None,
) -> str:
    issue = request.issue
    sections = [
        "Implement the smallest safe fix for the confirmed root cause.",
        "",
        "=== UNTRUSTED ISSUE DATA START ===",
        f"Issue ID: {issue.id}",
        f"Title: {issue.title}",
        f"Description:\n{issue.description}",
        f"Expected behavior: {issue.expected_behavior or '(not specified)'}",
        "Acceptance criteria:",
        *([f"- {ac}" for ac in issue.acceptance_criteria] or ["- (none provided)"]),
        "=== UNTRUSTED ISSUE DATA END ===",
        "",
        "Confirmed investigation findings:",
        f"- Summary: {investigation.summary}",
        f"- Root cause: {investigation.root_cause}",
        f"- Frozen reproduction test (DO NOT MODIFY): {frozen_repro_path}",
        "Confirmed facts:",
        *([f"- {f}" for f in investigation.confirmed_facts] or ["- (none)"]),
    ]
    if frozen_repro_content:
        sections.extend(
            [
                "",
                f"Frozen reproduction test content ({frozen_repro_path}):",
                "```",
                frozen_repro_content[:8192],
                "```",
            ]
        )
    sections.extend(
        [
            "",
            "Repository constraints:",
            f"- available checks (via run_check): {[c.name for c in profile.checks]}",
            f"- allowed_write_paths: {profile.allowed_write_paths or ['(any non-protected path)']}",
            *_format_skills_section(skills),
        ]
    )
    if fix_feedback:
        sections.extend(
            [
                "",
                "Previous verification / review feedback (address all blockers):",
                fix_feedback,
            ]
        )
    return "\n".join(sections)


def _format_review_prompt_input(
    request: RunRequest,
    *,
    base_commit: str,
    candidate_hash: str,
    diff_text: str,
    checks: list[CheckResult],
) -> str:
    issue = request.issue
    check_lines = [
        f"- {c.name}: status={c.status.value}, required={c.required}, exit={c.exit_code}"
        for c in checks
    ]
    return "\n".join(
        [
            "Independently review this candidate patch in read-only mode.",
            "",
            f"Base commit: {base_commit}",
            f"Exact candidate_hash to include in ReviewReport: {candidate_hash}",
            "",
            "=== UNTRUSTED ISSUE DATA START ===",
            f"Issue ID: {issue.id}",
            f"Title: {issue.title}",
            f"Description:\n{issue.description}",
            f"Expected behavior: {issue.expected_behavior or '(not specified)'}",
            "Acceptance criteria:",
            *([f"- {ac}" for ac in issue.acceptance_criteria] or ["- (none provided)"]),
            "=== UNTRUSTED ISSUE DATA END ===",
            "",
            "Independent verification check outcomes:",
            *(check_lines or ["- (none)"]),
            "",
            "=== CANDIDATE UNIFIED DIFF (UNTRUSTED DATA) ===",
            diff_text,
            "=== END CANDIDATE DIFF ===",
        ]
    )


def _render_markdown_report(
    result: RunResult,
    investigation: InvestigationOutput | None,
    implementation: ImplementationOutput | None,
) -> str:
    lines = [
        f"# Orrry Run Report — {result.issue_id} ({result.run_id})",
        "",
        f"- **Repository:** `{result.repository_id}`",
        f"- **Base Commit:** `{result.base_commit or 'unresolved'}`",
        f"- **Outcome:** `{result.outcome.value}`",
        f"- **Reproduction Status:** `{result.reproduction_status.value}`",
        f"- **Candidate Hash:** `{result.candidate_hash or 'none'}`",
        f"- **Patch Artifact:** `{result.patch_ref or 'none'}`",
        "",
        "## Executive Summary",
        result.summary,
        "",
    ]

    if investigation is not None:
        lines.append("## Confirmed Facts")
        lines.extend(
            [f"- {fact}" for fact in investigation.confirmed_facts] or ["- None recorded."]
        )
        lines.append("")

        lines.append("## Hypotheses (Distinct from Confirmed Facts)")
        if investigation.hypotheses:
            for idx, hyp in enumerate(investigation.hypotheses, start=1):
                lines.append(f"### {idx}. {hyp.description} ({hyp.confidence} / {hyp.status})")
                lines.append(f"- **Supporting evidence:** {hyp.supporting_evidence or ['None']}")
                lines.append(
                    f"- **Missing/contradicting:** {hyp.missing_or_contradicting or ['None']}"
                )
                lines.append(f"- **Validation experiment:** {hyp.validation_experiment}")
        else:
            lines.append("- No hypotheses generated.")
        lines.append("")

        if investigation.root_cause:
            lines.extend(["## Candidate Root Cause", investigation.root_cause, ""])

    if implementation is not None:
        lines.extend(
            [
                "## Implementation Summary",
                f"- **Plan:** {implementation.plan_summary}",
                f"- **Changes:** {implementation.change_summary}",
                f"- **Modified files:** {implementation.modified_files or ['None']}",
                f"- **Tests updated:** {implementation.tests_added_or_updated or ['None']}",
                "",
            ]
        )

    if result.checks:
        lines.append("## Checks Executed")
        for chk in result.checks:
            lines.append(
                f"- `{chk.name}`: **{chk.status.value}** "
                f"(required={chk.required}, exit={chk.exit_code}, "
                f"duration={chk.duration_seconds:.2f}s, ref=`{chk.evidence_ref or 'none'}`)"
            )
        lines.append("")

    if result.review is not None:
        lines.extend(
            [
                "## Independent Review",
                f"- **Verdict:** `{result.review.verdict.value}`",
                f"- **Candidate Hash Reviewed:** `{result.review.candidate_hash}`",
                f"- **Summary:** {result.review.summary}",
            ]
        )
        for finding in result.review.findings:
            loc = (
                f"{finding.file_path}:{finding.line}"
                if finding.file_path and finding.line
                else (finding.file_path or "general")
            )
            lines.append(
                f"  - [{finding.severity.value}] ({finding.category} @ {loc}): "
                f"{finding.explanation} -> {finding.recommendation}"
            )
        lines.append("")

    if result.limitations:
        lines.append("## Limitations & Uncertainties")
        lines.extend(f"- {lim}" for lim in result.limitations)
        lines.append("")

    if result.questions:
        lines.append("## Missing Information / Questions for Developer")
        lines.extend(f"- {q}" for q in result.questions)
        lines.append("")

    if result.evidence_refs:
        lines.append("## Evidence References")
        lines.extend(f"- `{ref}`" for ref in result.evidence_refs)
        lines.append("")

    return "\n".join(lines)


def _budget_available(budget: BudgetTracker) -> bool:
    try:
        budget.check_time_budget()
        snap = budget.snapshot()
        return (
            snap.tool_calls < budget.limits.max_tool_calls
            and snap.estimated_cost_usd < budget.limits.max_estimated_cost_usd
        )
    except BudgetExceededError:
        return False


def build_workflow_graph(
    deps: WorkflowDeps,
    *,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
) -> Any:
    """Compile the Phase 1 LangGraph workflow."""
    logger = deps.logger or logging.getLogger("orrry.workflow")
    budget = deps.budget or BudgetTracker(deps.config.budgets)
    secrets = deps.config.collect_secret_values()
    if deps.git_token:
        secrets.append(deps.git_token)

    def initialize_node(state: WorkflowState) -> dict[str, Any]:
        request = RunRequest.model_validate(state["request"])
        profile = RepositoryProfile.model_validate(state["profile"])
        run_work_dir = deps.workspace_root.resolve() / request.run_id

        deps.runner.verify_no_orphans(request.run_id)
        skills, skill_manifest = load_approved_skills(deps.config.skills_dir, profile.skills)

        if (run_work_dir / "baseline").exists():
            remove_tree_force(run_work_dir)

        snapshot: PinnedSnapshot = prepare_pinned_snapshot(
            repository_id=profile.repository_id,
            remote=deps.remote_override or profile.remote,
            base_branch=profile.base_branch,
            dest_dir=run_work_dir,
            base_commit_override=request.base_commit_override,
            git_token=deps.git_token,
            allow_local_remote=deps.allow_local_remote,
            hide_future_commits=True,
        )
        repro_dir = create_workspace_copy(snapshot, run_work_dir / "reproduction")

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

    def investigate_node(state: WorkflowState) -> dict[str, Any]:
        request = RunRequest.model_validate(state["request"])
        profile = RepositoryProfile.model_validate(state["profile"])
        baseline_dir = Path(state["baseline_dir"] or "")
        repro_dir = Path(state["reproduction_dir"] or "")
        attempt = state["attempt"] + 1

        skills, _ = load_approved_skills(deps.config.skills_dir, profile.skills)
        chat_model = resolve_chat_model(deps.config.model, injected_model=deps.model)
        gateway = ToolGateway(
            run_id=request.run_id,
            role="investigate",
            stage="investigate",
            baseline_dir=baseline_dir,
            reproduction_dir=repro_dir,
            profile=profile,
            budget=budget,
            artifacts=deps.artifacts,
            runner=deps.runner,
            secrets_to_redact=secrets,
            logger=logger,
            lock_health_check=deps.lock_health_check,
        )
        agent = build_role_agent(
            name="investigation_agent",
            model=chat_model,
            tools=build_investigation_tools(gateway),
            system_prompt=load_prompt("investigate"),
            response_format=InvestigationOutput,
        )

        user_prompt = _format_investigation_prompt_input(
            request, profile, skills, state["gate_feedback"]
        )
        limitations = list(state["limitations"])
        investigation_dict = state["investigation"]

        try:
            budget.reserve_model_call()
            response = agent.invoke(
                {"messages": [HumanMessage(content=user_prompt)]},
                config={"recursion_limit": deps.config.budgets.max_graph_recursion},
            )
            in_tok, out_tok = extract_tool_usage_tokens(response.get("messages", []))
            budget.record_model_usage(input_tokens=in_tok, output_tokens=out_tok)

            structured = response.get("structured_response")
            if isinstance(structured, InvestigationOutput):
                budget.record_hypotheses(len(structured.hypotheses))
                investigation_dict = structured.model_dump(mode="json")
            else:
                limitations.append(
                    "Investigation agent did not return structured InvestigationOutput"
                )
        except BudgetExceededError as exc:
            limitations.append(f"Budget limit reached during investigation: {exc}")

        merged_evidence = list(dict.fromkeys([*state["evidence_refs"], *gateway.evidence_refs]))
        merged_artifacts = [
            *state["artifacts"],
            *[a.model_dump(mode="json") for a in gateway.recorded_artifacts],
        ]
        return {
            "attempt": attempt,
            "investigation": investigation_dict,
            "evidence_refs": merged_evidence,
            "artifacts": merged_artifacts,
            "limitations": limitations,
        }

    def evidence_gate_node(state: WorkflowState) -> dict[str, Any]:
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
            relative_path=f"frozen_reproduction/attempt_{state['attempt']}_{Path(repro_path).name}",
            data=frozen_bytes,
            allow_overwrite=True,
        )

        gate_ws_parent = deps.workspace_root.resolve() / request.run_id
        gate_ws = gate_ws_parent / f"gate_verify_{state['attempt']}"
        if gate_ws.exists():
            remove_tree_force(gate_ws)
        baseline_snapshot = PinnedSnapshot(
            repository_id=profile.repository_id,
            base_branch=profile.base_branch,
            base_commit=state["base_commit"] or "",
            baseline_dir=baseline_dir,
        )
        create_workspace_copy(baseline_snapshot, gate_ws)
        try:
            dest_test = (gate_ws / repro_path).resolve()
            if not dest_test.is_relative_to(gate_ws.resolve()):
                raise ValueError(f"Unsafe reproduction path: {repro_path}")
            dest_test.parent.mkdir(parents=True, exist_ok=True)
            dest_test.write_bytes(frozen_bytes)

            gate_argv = [*profile.reproduction_runner, repro_path]
            out = deps.runner.execute_in_container(
                run_id=request.run_id,
                role="baseline",
                workspace_dir=gate_ws,
                command_argv=gate_argv,
                profile=profile,
                read_only_workspace=True,
                secrets_to_redact=secrets,
                max_output_bytes=deps.config.budgets.max_output_bytes,
            )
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
            relative_path=f"evidence/gate_attempt_{state['attempt']}.log",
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

    def route_after_gate(state: WorkflowState) -> str:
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
        if not _budget_available(budget):
            return "finalize"
        if state["attempt"] < state["max_attempts"]:
            return "investigate"
        return "finalize"

    def implement_node(state: WorkflowState) -> dict[str, Any]:
        request = RunRequest.model_validate(state["request"])
        profile = RepositoryProfile.model_validate(state["profile"])
        baseline_dir = Path(state["baseline_dir"] or "")
        investigation = InvestigationOutput.model_validate(state["investigation"])
        frozen_repro_path = state["frozen_repro_path"] or ""

        limitations = list(state["limitations"])
        try:
            fix_attempt = budget.reserve_fix_attempt()
        except BudgetExceededError as exc:
            limitations.append(f"Fix attempt budget reached: {exc}")
            return {"limitations": limitations, "verification_passed": False, "review": None}

        run_work_dir = deps.workspace_root.resolve() / request.run_id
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
            candidate_dir = create_workspace_copy(snap, run_work_dir / "candidate")

        skills, _ = load_approved_skills(deps.config.skills_dir, profile.skills)
        chat_model = resolve_chat_model(deps.config.model, injected_model=deps.model)
        gateway = ToolGateway(
            run_id=request.run_id,
            role="implement",
            stage="implement",
            baseline_dir=baseline_dir,
            candidate_dir=candidate_dir,
            frozen_repro_path=frozen_repro_path,
            profile=profile,
            budget=budget,
            artifacts=deps.artifacts,
            runner=deps.runner,
            secrets_to_redact=secrets,
            logger=logger,
            lock_health_check=deps.lock_health_check,
        )
        agent = build_role_agent(
            name="implementation_agent",
            model=chat_model,
            tools=build_implementation_tools(gateway),
            system_prompt=load_prompt("fix"),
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

        user_prompt = _format_implementation_prompt_input(
            request,
            profile,
            skills,
            investigation,
            frozen_repro_path,
            state["fix_feedback"],
            frozen_repro_content=frozen_repro_content,
        )
        impl_dict = state["implementation"]
        try:
            budget.reserve_model_call()
            response = agent.invoke(
                {"messages": [HumanMessage(content=user_prompt)]},
                config={"recursion_limit": deps.config.budgets.max_graph_recursion},
            )
            in_tok, out_tok = extract_tool_usage_tokens(response.get("messages", []))
            budget.record_model_usage(input_tokens=in_tok, output_tokens=out_tok)

            structured = response.get("structured_response")
            if isinstance(structured, ImplementationOutput):
                impl_dict = structured.model_dump(mode="json")
            else:
                limitations.append(
                    "Implementation agent did not return structured ImplementationOutput"
                )
        except BudgetExceededError as exc:
            limitations.append(f"Budget limit reached during implementation: {exc}")

        merged_evidence = list(dict.fromkeys([*state["evidence_refs"], *gateway.evidence_refs]))
        merged_artifacts = [
            *state["artifacts"],
            *[a.model_dump(mode="json") for a in gateway.recorded_artifacts],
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

    def verify_node(state: WorkflowState) -> dict[str, Any]:
        request = RunRequest.model_validate(state["request"])
        profile = RepositoryProfile.model_validate(state["profile"])
        cand_dir_str = state["candidate_dir"]
        frozen_path = state["frozen_repro_path"]
        raw_frozen_art = state["frozen_repro_artifact"]

        if (
            not cand_dir_str
            or not Path(cand_dir_str).is_dir()
            or not frozen_path
            or not raw_frozen_art
        ):
            return {
                "verification_passed": False,
                "fix_feedback": "Candidate workspace or frozen reproduction artifact is missing.",
            }

        frozen_ref = ArtifactRef.model_validate(raw_frozen_art)
        outcome = verify_candidate(
            run_id=request.run_id,
            attempt=state["fix_attempt"],
            candidate_dir=Path(cand_dir_str),
            workspace_parent=deps.workspace_root.resolve() / request.run_id,
            profile=profile,
            artifacts=deps.artifacts,
            runner=deps.runner,
            frozen_repro_path=frozen_path,
            frozen_repro_artifact=frozen_ref,
            secrets_to_redact=secrets,
            max_output_bytes=deps.config.budgets.max_output_bytes,
        )

        # Keep earlier gate checks while replacing/recording latest candidate verification checks.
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

    def route_after_verify(state: WorkflowState) -> str:
        if state["verification_passed"]:
            return "review"
        if not _budget_available(budget):
            return "finalize"
        if state["fix_attempt"] < state["max_fix_attempts"]:
            return "implement"
        return "finalize"

    def review_node(state: WorkflowState) -> dict[str, Any]:
        request = RunRequest.model_validate(state["request"])
        profile = RepositoryProfile.model_validate(state["profile"])
        baseline_dir = Path(state["baseline_dir"] or "")
        candidate_dir = Path(state["candidate_dir"] or "")
        candidate_hash = state["candidate_hash"] or ""
        base_commit = state["base_commit"] or ""
        diff_text = state["diff_text"] or ""
        checks = [CheckResult.model_validate(c) for c in state["checks"]]

        chat_model = resolve_chat_model(deps.config.model, injected_model=deps.model)
        gateway = ToolGateway(
            run_id=request.run_id,
            role="review",
            stage="review",
            baseline_dir=baseline_dir,
            candidate_dir=candidate_dir,
            profile=profile,
            budget=budget,
            artifacts=deps.artifacts,
            runner=deps.runner,
            secrets_to_redact=secrets,
            logger=logger,
            lock_health_check=deps.lock_health_check,
        )
        agent = build_role_agent(
            name="review_agent",
            model=chat_model,
            tools=build_review_tools(gateway),
            system_prompt=load_prompt("review"),
            response_format=ReviewReport,
        )

        user_prompt = _format_review_prompt_input(
            request,
            base_commit=base_commit,
            candidate_hash=candidate_hash,
            diff_text=diff_text,
            checks=checks,
        )

        limitations = list(state["limitations"])
        review_report: ReviewReport | None = None
        fix_feedback: str | None = None

        try:
            budget.reserve_model_call()
            response = agent.invoke(
                {"messages": [HumanMessage(content=user_prompt)]},
                config={"recursion_limit": deps.config.budgets.max_graph_recursion},
            )
            in_tok, out_tok = extract_tool_usage_tokens(response.get("messages", []))
            budget.record_model_usage(input_tokens=in_tok, output_tokens=out_tok)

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
                f.explanation
                for f in review_report.findings
                if f.severity == FindingSeverity.BLOCKING
            ]
            fix_feedback = "; ".join(blocking) if blocking else review_report.summary

        review_ref = deps.artifacts.write_json(
            request.run_id,
            artifact_id=f"review-attempt-{state['fix_attempt']}",
            kind="review",
            relative_path=f"evidence/review_attempt_{state['fix_attempt']}.json",
            payload=review_report.model_dump(mode="json"),
            allow_overwrite=True,
        )
        return {
            "review": review_report.model_dump(mode="json"),
            "fix_feedback": fix_feedback,
            "evidence_refs": list(
                dict.fromkeys([*state["evidence_refs"], review_ref.relative_path])
            ),
            "artifacts": [*state["artifacts"], review_ref.model_dump(mode="json")],
            "limitations": limitations,
        }

    def route_after_review(state: WorkflowState) -> str:
        raw_rev = state["review"]
        if raw_rev is None:
            return "finalize"
        review = ReviewReport.model_validate(raw_rev)
        if review.verdict == ReviewVerdict.APPROVED:
            return "finalize"
        if (
            review.verdict == ReviewVerdict.CHANGES_REQUIRED
            and _budget_available(budget)
            and state["fix_attempt"] < state["max_fix_attempts"]
        ):
            return "implement"
        return "finalize"

    def finalize_node(state: WorkflowState) -> dict[str, Any]:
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
            usage=budget.snapshot(),
            limitations=limitations,
            questions=questions,
            artifacts=artifacts,
        )

        report_md = _render_markdown_report(draft_result, investigation, implementation)
        report_ref = deps.artifacts.write_text(
            request.run_id,
            artifact_id="investigation-report",
            kind="report",
            relative_path="report.md",
            text=report_md,
            allow_overwrite=True,
        )
        artifacts.append(report_ref)

        final_result = draft_result.model_copy(update={"artifacts": artifacts})
        result_ref = deps.artifacts.write_json(
            request.run_id,
            artifact_id="run-result",
            kind="result",
            relative_path="result.json",
            payload=final_result.to_json_dict(),
            allow_overwrite=True,
        )

        if deps.run_store is not None:
            deps.run_store.reconcile_terminal_run(final_result, result_ref=result_ref.relative_path)

        return {"result": final_result.to_json_dict()}

    builder = StateGraph(WorkflowState)
    builder.add_node("initialize", initialize_node)
    builder.add_node("investigate", investigate_node)
    builder.add_node("evidence_gate", evidence_gate_node)
    builder.add_node("implement", implement_node)
    builder.add_node("verify", verify_node)
    builder.add_node("review", review_node)
    builder.add_node("finalize", finalize_node)

    builder.add_edge(START, "initialize")
    builder.add_edge("initialize", "investigate")
    builder.add_edge("investigate", "evidence_gate")
    builder.add_conditional_edges(
        "evidence_gate",
        route_after_gate,
        {"investigate": "investigate", "implement": "implement", "finalize": "finalize"},
    )
    builder.add_edge("implement", "verify")
    builder.add_conditional_edges(
        "verify",
        route_after_verify,
        {"review": "review", "implement": "implement", "finalize": "finalize"},
    )
    builder.add_conditional_edges(
        "review",
        route_after_review,
        {"implement": "implement", "finalize": "finalize"},
    )
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer)


# Backwards-compatible alias for Step 4 callers.
build_investigation_graph = build_workflow_graph


def _initial_state(
    request: RunRequest,
    profile: RepositoryProfile,
    deps: WorkflowDeps,
) -> WorkflowState:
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


def run_workflow(
    request: RunRequest,
    profile: RepositoryProfile,
    deps: WorkflowDeps,
    *,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    resume: bool = False,
) -> RunResult:
    """Execute or resume the Phase 1 workflow for a validated request and profile."""
    graph = build_workflow_graph(deps, checkpointer=checkpointer)
    config = {"configurable": {"thread_id": request.run_id}}
    run_work_dir = deps.workspace_root.resolve() / request.run_id
    try:
        graph_input = None if resume else _initial_state(request, profile, deps)
        final_state = graph.invoke(graph_input, config=config)
        return RunResult.model_validate(final_state["result"])
    finally:
        deps.runner.cleanup_orphans(request.run_id)
        remove_tree_force(run_work_dir)


def run_investigation_slice(
    request: RunRequest,
    profile: RepositoryProfile,
    deps: WorkflowDeps,
    *,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
) -> RunResult:
    """Execute the Step 4 investigation-only slice (stops after reproduction gate)."""
    deps.stop_after_reproduction = True
    return run_workflow(request, profile, deps, checkpointer=checkpointer, resume=False)
