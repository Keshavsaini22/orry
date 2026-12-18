"""Benchmark runner evaluating three-role harness vs single-agent baseline."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field

from benchmarks.cases import DEFAULT_NODE_IMAGE, BenchmarkCase
from orrry.ai import (
    BudgetModelCallbackHandler,
    ImplementationOutput,
    classify_transient_model_error,
    create_structured_agent,
    load_prompt_template,
    wrap_model_with_retry,
)
from orrry.ai.tools import (
    GuardedToolExecutor,
    WorkspaceToolKit,
    create_implementation_tools,
)
from orrry.config import ConfigError, EngineConfig, RepositoryProfile
from orrry.domain import (
    Outcome,
    ReproductionStatus,
    RunRequest,
    RunResult,
    StrictModel,
)
from orrry.security import BudgetExceededError, RunBudgetEnforcer
from orrry.storage import ArtifactStore
from orrry.workflow import WorkflowDependencies, run_bugfix_workflow
from orrry.workspace import (
    DockerSandboxRunner,
    SandboxError,
    clone_and_pin_snapshot,
    compute_git_diff,
    copy_snapshot_to_writable_workspace,
    remove_tree_force,
)

HarnessMode = Literal["three_role", "single_agent"]
ExecutionStatus = Literal[
    "completed",
    "provider_outage",
    "budget_exhausted",
    "infra_error",
    "interrupted",
    "not_executed",
]


class HiddenEvaluatorResult(StrictModel):
    """Post-run evaluation against hidden tests completely outside agent access."""

    passed: bool
    regression_detected: bool
    exit_code: int
    details: str


class CaseEvaluation(StrictModel):
    """Recorded metrics for a single benchmark case execution."""

    case_id: str
    harness_mode: HarnessMode
    execution_status: ExecutionStatus = "completed"
    outcome: Outcome
    reproduction_status: ReproductionStatus
    hidden_passed: bool
    false_verified_claim: bool
    regression_detected: bool
    useful_fallback: bool
    duration_seconds: float = Field(ge=0.0)
    estimated_cost_usd: float = Field(ge=0.0)
    cost_estimation_status: str = "unknown_pricing"
    tool_calls: int = Field(ge=0)
    model_calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    summary: str = ""
    error_detail: str | None = None
    limitations: list[str] = Field(default_factory=list)


class BenchmarkSummary(StrictModel):
    """Aggregate benchmark metrics with explicit denominators (LLD Section 16)."""

    harness_mode: HarnessMode
    total_cases: int
    executed_cases: int = 0
    completed_count: int = 0
    interrupted_count: int = 0
    not_executed_count: int = 0
    provider_failure_count: int = 0
    budget_exhausted_count: int = 0
    infra_failure_count: int = 0
    reproduced_count: int
    verified_claimed_count: int
    hidden_passed_count: int
    false_verified_claims: int
    regression_count: int
    useful_fallback_count: int
    total_duration_seconds: float
    total_cost_usd: float
    total_tool_calls: int
    total_model_calls: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0

    @property
    def completed_verified_fix_rate(self) -> float:
        return self.hidden_passed_count / self.completed_count if self.completed_count else 0.0

    @property
    def completed_reproduction_rate(self) -> float:
        return self.reproduced_count / self.completed_count if self.completed_count else 0.0

    @property
    def reproduction_rate(self) -> float:
        denom = self.executed_cases or self.total_cases
        return self.reproduced_count / denom if denom else 0.0

    @property
    def verified_fix_rate(self) -> float:
        # Attempted-case fix rate excludes unexecuted cases.
        denom = self.executed_cases or self.total_cases
        return self.hidden_passed_count / denom if denom else 0.0

    @property
    def false_verified_rate(self) -> float:
        denom = self.verified_claimed_count or self.completed_count or self.executed_cases
        return self.false_verified_claims / denom if denom else 0.0

    @property
    def regression_rate(self) -> float:
        denom = self.completed_count or self.executed_cases or self.total_cases
        return self.regression_count / denom if denom else 0.0


class BenchmarkComparison(StrictModel):
    """Side-by-side comparison of three-role harness against single-agent baseline."""

    three_role: BenchmarkSummary
    single_agent: BenchmarkSummary
    cases: list[CaseEvaluation]
    aborted_reason: str | None = None
    prior_spent_usd: float = 0.0
    suite_budget_usd: float | None = None
    remaining_allowance_usd: float | None = None


def _git_commit_all(repo_dir: Path, message: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_AUTHOR_NAME": "Benchmark",
        "GIT_AUTHOR_EMAIL": "bench@example.com",
        "GIT_COMMITTER_NAME": "Benchmark",
        "GIT_COMMITTER_EMAIL": "bench@example.com",
    }
    subprocess.run(["git", "add", "."], cwd=repo_dir, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", message],
        cwd=repo_dir,
        env=env,
        capture_output=True,
        check=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def materialize_case_repo(case: BenchmarkCase, root: Path) -> tuple[Path, str, RepositoryProfile]:
    """Create a Git repo with buggy commit 1 and hidden future fix commit 2."""
    repo_dir = root / f"repo-{case.case_id}"
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel_path, content in case.files.items():
        fpath = repo_dir / rel_path
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")

    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, capture_output=True, check=True)
    buggy_sha = _git_commit_all(repo_dir, "buggy baseline")

    if case.future_fix_files:
        for rel_path, content in case.future_fix_files.items():
            fpath = repo_dir / rel_path
            fpath.parent.mkdir(parents=True, exist_ok=True)
            fpath.write_text(content, encoding="utf-8")
        _git_commit_all(repo_dir, "future fix (must remain hidden)")

    profile = RepositoryProfile.model_validate(
        {
            "schema_version": 1,
            "repository_id": case.case_id,
            "remote": "https://gitlab.example.com/bench/repo.git",
            "base_branch": "main",
            "runtime_image": DEFAULT_NODE_IMAGE,
            "checks": [c.model_dump(mode="json") for c in case.checks],
            "reproduction_runner": case.reproduction_runner,
            "allowed_write_paths": case.allowed_write_paths,
        }
    )
    return repo_dir, buggy_sha, profile


def evaluate_patch_with_hidden_tests(
    *,
    case: BenchmarkCase,
    repo_dir: Path,
    buggy_sha: str,
    profile: RepositoryProfile,
    runner: DockerSandboxRunner,
    artifacts: ArtifactStore,
    run_id: str,
    patch_ref: str | None,
    eval_root: Path,
) -> HiddenEvaluatorResult:
    """Apply exported patch onto a clean baseline and run hidden evaluator tests."""
    if eval_root.exists():
        remove_tree_force(eval_root)

    snapshot = clone_and_pin_snapshot(
        repository_id=profile.repository_id,
        remote=f"file://{repo_dir}",
        base_branch=profile.base_branch,
        dest_dir=eval_root,
        base_commit_override=buggy_sha,
        allow_local_remote=True,
        hide_future_commits=True,
    )
    eval_ws = copy_snapshot_to_writable_workspace(snapshot, eval_root / "eval_ws")

    try:
        if patch_ref is not None:
            patch_bytes = artifacts.read_bytes(run_id, patch_ref)
            if patch_bytes.strip() and patch_bytes.strip() != b"(empty diff)":
                proc = subprocess.run(
                    ["git", "apply", "--whitespace=nowarn", "-"],
                    cwd=eval_ws,
                    input=patch_bytes,
                    capture_output=True,
                    check=False,
                )
                if proc.returncode != 0:
                    err_msg = proc.stderr.decode("utf-8", "replace")
                    return HiddenEvaluatorResult(
                        passed=False,
                        regression_detected=False,
                        exit_code=proc.returncode,
                        details=f"Patch failed to apply cleanly: {err_msg}",
                    )

        # Write hidden evaluator test ONLY inside post-run evaluator workspace.
        hidden_file = (eval_ws / case.hidden_test_path).resolve()
        if not hidden_file.is_relative_to(eval_ws.resolve()):
            raise ValueError(f"Unsafe hidden_test_path: {case.hidden_test_path}")
        hidden_file.parent.mkdir(parents=True, exist_ok=True)
        hidden_file.write_text(case.hidden_test_content, encoding="utf-8")

        hidden_out = runner.execute_in_container(
            run_id=f"{run_id}-eval",
            role="candidate",
            workspace_dir=eval_ws,
            command_argv=[*case.reproduction_runner, case.hidden_test_path],
            profile=profile,
            read_only_workspace=True,
        )

        regression = False
        for chk in profile.checks:
            chk_out = runner.run_profile_check(
                run_id=f"{run_id}-eval",
                role="candidate",
                workspace_dir=eval_ws,
                profile=profile,
                check_name=chk.name,
                read_only_workspace=True,
            )
            if chk.required and chk_out.exit_code != 0:
                regression = True

        return HiddenEvaluatorResult(
            passed=(hidden_out.exit_code == 0 and not hidden_out.timed_out and not regression),
            regression_detected=regression,
            exit_code=hidden_out.exit_code,
            details=hidden_out.stdout or hidden_out.stderr,
        )
    finally:
        runner.cleanup_orphans(f"{run_id}-eval")
        remove_tree_force(eval_root)


def run_single_agent_baseline(
    *,
    case: BenchmarkCase,
    repo_dir: Path,
    buggy_sha: str,
    profile: RepositoryProfile,
    model: BaseChatModel,
    config: EngineConfig,
    runner: DockerSandboxRunner,
    artifacts: ArtifactStore,
    work_root: Path,
) -> RunResult:
    """Run a single-agent baseline on comparable budgets for benchmark comparison."""
    run_id = f"bench-single-{case.case_id}"
    run_dir = work_root / run_id
    budget = RunBudgetEnforcer(config.budgets)
    snapshot = clone_and_pin_snapshot(
        repository_id=profile.repository_id,
        remote=f"file://{repo_dir}",
        base_branch=profile.base_branch,
        dest_dir=run_dir,
        base_commit_override=buggy_sha,
        allow_local_remote=True,
        hide_future_commits=True,
    )
    cand_dir = copy_snapshot_to_writable_workspace(snapshot, run_dir / "candidate")
    try:
        executor = GuardedToolExecutor(
            run_id=run_id,
            role="implement",
            stage="single_agent",
            baseline_dir=snapshot.baseline_dir,
            candidate_dir=cand_dir,
            profile=profile,
            budget=budget,
            artifacts=artifacts,
            runner=runner,
        )
        guarded_model = wrap_model_with_retry(
            model,
            model_config=config.model,
            budget=budget,
        )
        toolkit = WorkspaceToolKit(executor)
        agent = create_structured_agent(
            name="single_agent_baseline",
            model=guarded_model,
            tools=create_implementation_tools(toolkit),
            system_prompt=load_prompt_template("fix"),
            response_format=ImplementationOutput,
        )
        prompt = (
            f"Fix issue {case.issue.id}: {case.issue.title}\n"
            f"Description: {case.issue.description}\n"
            f"Expected: {case.issue.expected_behavior or ''}"
        )
        summary = "Single-agent run completed."
        outcome = Outcome.RESEARCH_COMPLETED
        model_callback = BudgetModelCallbackHandler(
            budget=budget,
            model_config=config.model,
        )
        try:
            resp = agent.invoke(
                {"messages": [HumanMessage(content=prompt)]},
                config={
                    "callbacks": [model_callback],
                    "recursion_limit": config.budgets.max_graph_recursion,
                },
            )
            struct = resp.get("structured_response")
            if isinstance(struct, ImplementationOutput):
                summary = struct.change_summary
        except BudgetExceededError as exc:
            outcome = Outcome.FAILED
            summary = f"Single-agent budget exhausted: {exc}"

        diff_text, changed = compute_git_diff(cand_dir)
        patch_ref_str: str | None = None
        cand_hash: str | None = None
        if diff_text.strip() and changed:
            ref = artifacts.write_text(
                run_id,
                artifact_id="single-patch",
                kind="patch",
                relative_path="patches/single_agent.diff",
                text=diff_text,
                allow_overwrite=True,
            )
            patch_ref_str = ref.relative_path
            cand_hash = ref.sha256

        return RunResult(
            run_id=run_id,
            issue_id=case.issue.id,
            repository_id=case.case_id,
            outcome=outcome,
            summary=summary,
            base_commit=buggy_sha,
            candidate_hash=cand_hash,
            reproduction_status=ReproductionStatus.NOT_REPRODUCED,
            patch_ref=patch_ref_str,
            usage=budget.snapshot(),
        )
    finally:
        runner.cleanup_orphans(run_id)
        remove_tree_force(run_dir)


def _is_provider_error(exc: BaseException) -> bool:
    transient, _ = classify_transient_model_error(exc)
    if transient:
        return True
    mod = type(exc).__module__.lower()
    if any(pkg in mod for pkg in ("google", "langchain_google", "httpx", "openai", "anthropic")):
        return True
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and 400 <= val < 600:
            return True
    return False


def _classify_exception(exc: BaseException) -> ExecutionStatus:
    if isinstance(exc, BudgetExceededError):
        return "budget_exhausted"
    if isinstance(exc, (SandboxError, ConfigError)):
        return "infra_error"
    if _is_provider_error(exc):
        return "provider_outage"
    return "infra_error"


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def _summarize(mode: HarnessMode, evals: list[CaseEvaluation]) -> BenchmarkSummary:
    subset = [e for e in evals if e.harness_mode == mode]
    executed = [e for e in subset if e.execution_status != "not_executed"]
    completed = [e for e in subset if e.execution_status == "completed"]
    return BenchmarkSummary(
        harness_mode=mode,
        total_cases=len(subset),
        executed_cases=len(executed),
        completed_count=len(completed),
        interrupted_count=sum(
            1 for e in subset if e.execution_status in ("interrupted", "provider_outage")
        ),
        not_executed_count=sum(1 for e in subset if e.execution_status == "not_executed"),
        provider_failure_count=sum(1 for e in subset if e.execution_status == "provider_outage"),
        budget_exhausted_count=sum(1 for e in subset if e.execution_status == "budget_exhausted"),
        infra_failure_count=sum(1 for e in subset if e.execution_status == "infra_error"),
        reproduced_count=sum(
            1 for e in completed if e.reproduction_status == ReproductionStatus.REPRODUCED
        ),
        verified_claimed_count=sum(1 for e in completed if e.outcome == Outcome.VERIFIED_CANDIDATE),
        hidden_passed_count=sum(1 for e in completed if e.hidden_passed),
        false_verified_claims=sum(1 for e in completed if e.false_verified_claim),
        regression_count=sum(1 for e in completed if e.regression_detected),
        useful_fallback_count=sum(1 for e in completed if e.useful_fallback),
        total_duration_seconds=round(sum(e.duration_seconds for e in subset), 3),
        total_cost_usd=round(sum(e.estimated_cost_usd for e in subset), 6),
        total_tool_calls=sum(e.tool_calls for e in subset),
        total_model_calls=sum(e.model_calls for e in subset),
        total_input_tokens=sum(e.input_tokens for e in subset),
        total_output_tokens=sum(e.output_tokens for e in subset),
    )


def _make_comparison(
    evaluations: list[CaseEvaluation],
    *,
    aborted_reason: str | None = None,
    prior_spent_usd: float = 0.0,
    suite_budget_usd: float | None = None,
) -> BenchmarkComparison:
    total_run_cost = round(sum(e.estimated_cost_usd for e in evaluations), 6)
    rem = (
        round(max(0.0, suite_budget_usd - prior_spent_usd - total_run_cost), 6)
        if suite_budget_usd is not None
        else None
    )
    return BenchmarkComparison(
        three_role=_summarize("three_role", evaluations),
        single_agent=_summarize("single_agent", evaluations),
        cases=list(evaluations),
        aborted_reason=aborted_reason,
        prior_spent_usd=round(prior_spent_usd, 6),
        suite_budget_usd=suite_budget_usd,
        remaining_allowance_usd=rem,
    )


def _make_not_executed_eval(
    case: BenchmarkCase,
    mode: HarnessMode,
    reason: str,
) -> CaseEvaluation:
    return CaseEvaluation(
        case_id=case.case_id,
        harness_mode=mode,
        execution_status="not_executed",
        outcome=Outcome.BLOCKED,
        reproduction_status=ReproductionStatus.NOT_REPRODUCED,
        hidden_passed=False,
        false_verified_claim=False,
        regression_detected=False,
        useful_fallback=False,
        duration_seconds=0.0,
        estimated_cost_usd=0.0,
        cost_estimation_status="not_executed",
        tool_calls=0,
        summary=f"Not executed: {reason}",
        error_detail=reason,
    )


def run_benchmark_suite(
    cases: list[BenchmarkCase],
    *,
    work_root: Path,
    config: EngineConfig,
    runner: DockerSandboxRunner,
    model_factory: Callable[[BenchmarkCase, HarnessMode], BaseChatModel],
    incremental_json_path: Path | None = None,
    incremental_markdown_path: Path | None = None,
    stop_on_provider_outage: bool = True,
    provider_outage_threshold: int = 1,
    suite_budget_usd: float | None = None,
    prior_spent_usd: float = 0.0,
) -> BenchmarkComparison:
    """Execute controlled cases incrementally, isolating failures and enforcing suite budget."""
    if prior_spent_usd < 0:
        raise ConfigError("prior_spent_usd must be non-negative")
    if suite_budget_usd is not None and suite_budget_usd <= 0:
        raise ConfigError("suite_budget_usd must be positive")

    root = work_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    artifacts = ArtifactStore(root / "artifacts")
    evaluations: list[CaseEvaluation] = []
    aborted_reason: str | None = None
    consecutive_outages = 0
    active_case_idx = 0
    active_mode: HarnessMode = "three_role"

    def _remaining_allowance() -> float | None:
        if suite_budget_usd is None:
            return None
        spent = prior_spent_usd + sum(e.estimated_cost_usd for e in evaluations)
        return round(suite_budget_usd - spent, 6)

    def _persist_incremental() -> None:
        comp = _make_comparison(
            evaluations,
            aborted_reason=aborted_reason,
            prior_spent_usd=prior_spent_usd,
            suite_budget_usd=suite_budget_usd,
        )
        if incremental_json_path is not None:
            _atomic_write_text(incremental_json_path, comp.model_dump_json(indent=2))
        if incremental_markdown_path is not None:
            _atomic_write_text(incremental_markdown_path, render_benchmark_markdown(comp))

    def _append_unexecuted_from(start_idx: int, *, skip_three_role_current: bool) -> None:
        reason = aborted_reason or "Interrupted before execution"
        for idx in range(start_idx, len(cases)):
            c = cases[idx]
            if not (idx == start_idx and skip_three_role_current):
                evaluations.append(_make_not_executed_eval(c, "three_role", reason))
            evaluations.append(_make_not_executed_eval(c, "single_agent", reason))

    try:
        for case_idx, case in enumerate(cases):
            active_case_idx = case_idx
            rem = _remaining_allowance()
            if rem is not None and rem < config.budgets.max_estimated_cost_usd:
                aborted_reason = (
                    f"Stopped cleanly: remaining aggregate allowance (${rem:.4f}) is below "
                    f"per-run cap (${config.budgets.max_estimated_cost_usd:.4f})."
                )
                _append_unexecuted_from(case_idx, skip_three_role_current=False)
                _persist_incremental()
                break

            repo_dir, buggy_sha, profile = materialize_case_repo(case, root / "repos")
            try:
                # 1. Three-role harness
                active_mode = "three_role"
                t0 = time.monotonic()
                run_id_3 = f"bench-3role-{case.case_id}"
                try:
                    req = RunRequest(
                        run_id=run_id_3,
                        repository_id=case.case_id,
                        base_commit_override=buggy_sha,
                        issue=case.issue,
                    )
                    deps = WorkflowDependencies(
                        config=config,
                        artifacts=artifacts,
                        runner=runner,
                        workspace_root=root / "workspaces",
                        model=model_factory(case, "three_role"),
                        allow_local_remote=True,
                        remote_override=f"file://{repo_dir}",
                    )
                    res_3 = run_bugfix_workflow(req, profile, deps, checkpointer=InMemorySaver())
                    dur_3 = time.monotonic() - t0
                    ev_3 = evaluate_patch_with_hidden_tests(
                        case=case,
                        repo_dir=repo_dir,
                        buggy_sha=buggy_sha,
                        profile=profile,
                        runner=runner,
                        artifacts=artifacts,
                        run_id=run_id_3,
                        patch_ref=res_3.patch_ref,
                        eval_root=root / f"eval-3-{case.case_id}",
                    )
                    exec_status_3: ExecutionStatus = (
                        "budget_exhausted"
                        if (
                            res_3.outcome in (Outcome.BLOCKED, Outcome.FAILED)
                            and "budget" in res_3.summary.lower()
                        )
                        else "completed"
                    )
                    consecutive_outages = 0
                    evaluations.append(
                        CaseEvaluation(
                            case_id=case.case_id,
                            harness_mode="three_role",
                            execution_status=exec_status_3,
                            outcome=res_3.outcome,
                            reproduction_status=res_3.reproduction_status,
                            hidden_passed=ev_3.passed,
                            false_verified_claim=(
                                res_3.outcome == Outcome.VERIFIED_CANDIDATE and not ev_3.passed
                            ),
                            regression_detected=ev_3.regression_detected,
                            useful_fallback=(
                                case.expected_outcome == Outcome.RESEARCH_COMPLETED
                                and res_3.outcome == Outcome.RESEARCH_COMPLETED
                            ),
                            duration_seconds=dur_3,
                            estimated_cost_usd=res_3.usage.estimated_cost_usd,
                            cost_estimation_status=res_3.usage.cost_estimation_status,
                            tool_calls=res_3.usage.tool_calls,
                            model_calls=res_3.usage.model_calls,
                            input_tokens=res_3.usage.input_tokens,
                            output_tokens=res_3.usage.output_tokens,
                            summary=res_3.summary,
                            limitations=list(res_3.limitations),
                        )
                    )
                except Exception as exc:
                    dur_3 = time.monotonic() - t0
                    err_status = _classify_exception(exc)
                    evaluations.append(
                        CaseEvaluation(
                            case_id=case.case_id,
                            harness_mode="three_role",
                            execution_status=err_status,
                            outcome=(
                                Outcome.FAILED
                                if err_status == "budget_exhausted"
                                else Outcome.BLOCKED
                            ),
                            reproduction_status=ReproductionStatus.NOT_REPRODUCED,
                            hidden_passed=False,
                            false_verified_claim=False,
                            regression_detected=False,
                            useful_fallback=False,
                            duration_seconds=dur_3,
                            estimated_cost_usd=0.0,
                            cost_estimation_status="interrupted_partial_usage_unknown",
                            tool_calls=0,
                            summary=f"{err_status}: {exc}",
                            error_detail=str(exc),
                        )
                    )
                    if err_status == "provider_outage":
                        consecutive_outages += 1
                    else:
                        consecutive_outages = 0
                _persist_incremental()

                if stop_on_provider_outage and consecutive_outages >= provider_outage_threshold:
                    aborted_reason = (
                        f"Stopped cleanly after persistent provider outage during {case.case_id} "
                        "(three_role)."
                    )
                    _append_unexecuted_from(case_idx, skip_three_role_current=True)
                    _persist_incremental()
                    break

                # 2. Single-agent baseline
                rem_after_3 = _remaining_allowance()
                if rem_after_3 is not None and rem_after_3 < config.budgets.max_estimated_cost_usd:
                    aborted_reason = (
                        f"Stopped cleanly after {case.case_id} (three_role): remaining aggregate "
                        f"allowance (${rem_after_3:.4f}) is below per-run cap."
                    )
                    _append_unexecuted_from(case_idx, skip_three_role_current=True)
                    _persist_incremental()
                    break
                active_mode = "single_agent"
                t1 = time.monotonic()
                try:
                    res_1 = run_single_agent_baseline(
                        case=case,
                        repo_dir=repo_dir,
                        buggy_sha=buggy_sha,
                        profile=profile,
                        model=model_factory(case, "single_agent"),
                        config=config,
                        runner=runner,
                        artifacts=artifacts,
                        work_root=root / "workspaces",
                    )
                    dur_1 = time.monotonic() - t1
                    ev_1 = evaluate_patch_with_hidden_tests(
                        case=case,
                        repo_dir=repo_dir,
                        buggy_sha=buggy_sha,
                        profile=profile,
                        runner=runner,
                        artifacts=artifacts,
                        run_id=res_1.run_id,
                        patch_ref=res_1.patch_ref,
                        eval_root=root / f"eval-1-{case.case_id}",
                    )
                    exec_status_1: ExecutionStatus = (
                        "budget_exhausted"
                        if (
                            res_1.outcome in (Outcome.BLOCKED, Outcome.FAILED)
                            and "budget" in res_1.summary.lower()
                        )
                        else "completed"
                    )
                    consecutive_outages = 0
                    evaluations.append(
                        CaseEvaluation(
                            case_id=case.case_id,
                            harness_mode="single_agent",
                            execution_status=exec_status_1,
                            outcome=res_1.outcome,
                            reproduction_status=res_1.reproduction_status,
                            hidden_passed=ev_1.passed,
                            false_verified_claim=(
                                res_1.outcome == Outcome.VERIFIED_CANDIDATE and not ev_1.passed
                            ),
                            regression_detected=ev_1.regression_detected,
                            useful_fallback=(
                                case.expected_outcome == Outcome.RESEARCH_COMPLETED
                                and res_1.outcome == Outcome.RESEARCH_COMPLETED
                            ),
                            duration_seconds=dur_1,
                            estimated_cost_usd=res_1.usage.estimated_cost_usd,
                            cost_estimation_status=res_1.usage.cost_estimation_status,
                            tool_calls=res_1.usage.tool_calls,
                            model_calls=res_1.usage.model_calls,
                            input_tokens=res_1.usage.input_tokens,
                            output_tokens=res_1.usage.output_tokens,
                            summary=res_1.summary,
                            limitations=list(res_1.limitations),
                        )
                    )
                except Exception as exc:
                    dur_1 = time.monotonic() - t1
                    err_status_1 = _classify_exception(exc)
                    evaluations.append(
                        CaseEvaluation(
                            case_id=case.case_id,
                            harness_mode="single_agent",
                            execution_status=err_status_1,
                            outcome=(
                                Outcome.FAILED
                                if err_status_1 == "budget_exhausted"
                                else Outcome.BLOCKED
                            ),
                            reproduction_status=ReproductionStatus.NOT_REPRODUCED,
                            hidden_passed=False,
                            false_verified_claim=False,
                            regression_detected=False,
                            useful_fallback=False,
                            duration_seconds=dur_1,
                            estimated_cost_usd=0.0,
                            cost_estimation_status="interrupted_partial_usage_unknown",
                            tool_calls=0,
                            summary=f"{err_status_1}: {exc}",
                            error_detail=str(exc),
                        )
                    )
                    if err_status_1 == "provider_outage":
                        consecutive_outages += 1
                    else:
                        consecutive_outages = 0
                _persist_incremental()

                if stop_on_provider_outage and consecutive_outages >= provider_outage_threshold:
                    aborted_reason = (
                        f"Stopped cleanly after persistent provider outage during {case.case_id} "
                        "(single_agent)."
                    )
                    _append_unexecuted_from(case_idx + 1, skip_three_role_current=False)
                    _persist_incremental()
                    break
            finally:
                remove_tree_force(repo_dir)
    except KeyboardInterrupt:
        aborted_reason = "Benchmark interrupted via KeyboardInterrupt; partial results preserved."
        if active_case_idx < len(cases):
            c = cases[active_case_idx]
            evaluations.append(
                CaseEvaluation(
                    case_id=c.case_id,
                    harness_mode=active_mode,
                    execution_status="interrupted",
                    outcome=Outcome.BLOCKED,
                    reproduction_status=ReproductionStatus.NOT_REPRODUCED,
                    hidden_passed=False,
                    false_verified_claim=False,
                    regression_detected=False,
                    useful_fallback=False,
                    duration_seconds=0.0,
                    estimated_cost_usd=0.0,
                    cost_estimation_status="interrupted_partial_usage_unknown",
                    tool_calls=0,
                    summary=aborted_reason,
                    error_detail="KeyboardInterrupt",
                )
            )
            if active_mode == "three_role":
                _append_unexecuted_from(active_case_idx, skip_three_role_current=True)
            else:
                _append_unexecuted_from(active_case_idx + 1, skip_three_role_current=False)
        _persist_incremental()
        raise

    return _make_comparison(
        evaluations,
        aborted_reason=aborted_reason,
        prior_spent_usd=prior_spent_usd,
        suite_budget_usd=suite_budget_usd,
    )


def render_benchmark_markdown(comparison: BenchmarkComparison) -> str:
    """Format side-by-side benchmark results with completed/attempted/unexecuted denominators."""
    t = comparison.three_role
    s = comparison.single_agent
    t_comp_denom = t.completed_count or t.executed_cases or t.total_cases
    s_comp_denom = s.completed_count or s.executed_cases or s.total_cases
    t_att_denom = t.executed_cases or t.total_cases
    s_att_denom = s.executed_cases or s.total_cases
    t_fix = f"{t.hidden_passed_count}/{t_comp_denom} ({t.completed_verified_fix_rate:.0%})"
    s_fix = f"{s.hidden_passed_count}/{s_comp_denom} ({s.completed_verified_fix_rate:.0%})"
    t_fix_att = f"{t.hidden_passed_count}/{t_att_denom} ({t.verified_fix_rate:.0%})"
    s_fix_att = f"{s.hidden_passed_count}/{s_att_denom} ({s.verified_fix_rate:.0%})"
    t_rep = f"{t.reproduced_count}/{t_comp_denom} ({t.completed_reproduction_rate:.0%})"
    s_rep = f"{s.reproduced_count}/{s_comp_denom} ({s.completed_reproduction_rate:.0%})"
    lines = [
        "# Orrry Synthetic Benchmark Report",
        "",
    ]
    if comparison.aborted_reason:
        lines.extend([f"**Suite status:** Aborted early — {comparison.aborted_reason}", ""])
    if comparison.suite_budget_usd is not None:
        lines.extend(
            [
                (
                    f"**Allowance tracking:** suite_cap=${comparison.suite_budget_usd:.4f}, "
                    f"prior_spent=${comparison.prior_spent_usd:.4f}, "
                    f"remaining=${comparison.remaining_allowance_usd or 0.0:.4f}"
                ),
                "",
            ]
        )
    lines.extend(
        [
            "| Metric | Three-Role Harness | Single-Agent Baseline |",
            "|---|---|---|",
            (
                f"| Completed cases | {t.completed_count}/{t.total_cases} | "
                f"{s.completed_count}/{s.total_cases} |"
            ),
            (
                f"| Attempted cases | {t.executed_cases}/{t.total_cases} | "
                f"{s.executed_cases}/{s.total_cases} |"
            ),
            (f"| Interrupted / outage runs | {t.interrupted_count} | {s.interrupted_count} |"),
            (
                f"| Not executed (skipped after abort) | {t.not_executed_count} | "
                f"{s.not_executed_count} |"
            ),
            f"| Verified fixes (of completed) | {t_fix} | {s_fix} |",
            f"| Verified fixes (of attempted) | {t_fix_att} | {s_fix_att} |",
            f"| Reproduction rate (of completed) | {t_rep} | {s_rep} |",
            (
                f"| False verified claims | {t.false_verified_claims}/{t_comp_denom} | "
                f"{s.false_verified_claims}/{s_comp_denom} |"
            ),
            (
                f"| Regressions introduced | {t.regression_count}/{t_comp_denom} | "
                f"{s.regression_count}/{s_comp_denom} |"
            ),
            (
                f"| Useful fallbacks | {t.useful_fallback_count}/{t_comp_denom} | "
                f"{s.useful_fallback_count}/{s_comp_denom} |"
            ),
            (
                f"| Provider outage failures | {t.provider_failure_count} | "
                f"{s.provider_failure_count} |"
            ),
            (
                f"| Budget exhausted runs | {t.budget_exhausted_count} | "
                f"{s.budget_exhausted_count} |"
            ),
            (f"| Infrastructure failures | {t.infra_failure_count} | {s.infra_failure_count} |"),
            f"| Estimated cost (USD) | ${t.total_cost_usd:.6f} | ${s.total_cost_usd:.6f} |",
            f"| Total model calls | {t.total_model_calls} | {s.total_model_calls} |",
            f"| Total tool calls | {t.total_tool_calls} | {s.total_tool_calls} |",
            (
                f"| Total duration (s) | {t.total_duration_seconds:.2f} | "
                f"{s.total_duration_seconds:.2f} |"
            ),
            "",
        ]
    )
    return "\n".join(lines)
