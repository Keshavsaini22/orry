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
from orrry.ai import ImplementationOutput, create_structured_agent, load_prompt_template
from orrry.ai.tools import (
    GuardedToolExecutor,
    WorkspaceToolKit,
    create_implementation_tools,
    extract_model_usage_tokens,
)
from orrry.config import EngineConfig, RepositoryProfile
from orrry.domain import Outcome, ReproductionStatus, RunRequest, RunResult, StrictModel
from orrry.security import BudgetExceededError, RunBudgetEnforcer
from orrry.storage import ArtifactStore
from orrry.workflow import WorkflowDependencies, run_bugfix_workflow
from orrry.workspace import (
    DockerSandboxRunner,
    clone_and_pin_snapshot,
    compute_git_diff,
    copy_snapshot_to_writable_workspace,
    remove_tree_force,
)

HarnessMode = Literal["three_role", "single_agent"]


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
    outcome: Outcome
    reproduction_status: ReproductionStatus
    hidden_passed: bool
    false_verified_claim: bool
    regression_detected: bool
    useful_fallback: bool
    duration_seconds: float = Field(ge=0.0)
    estimated_cost_usd: float = Field(ge=0.0)
    tool_calls: int = Field(ge=0)


class BenchmarkSummary(StrictModel):
    """Aggregate benchmark metrics with explicit denominators (LLD Section 16)."""

    harness_mode: HarnessMode
    total_cases: int
    reproduced_count: int
    verified_claimed_count: int
    hidden_passed_count: int
    false_verified_claims: int
    regression_count: int
    useful_fallback_count: int
    total_duration_seconds: float
    total_cost_usd: float
    total_tool_calls: int

    @property
    def reproduction_rate(self) -> float:
        return self.reproduced_count / self.total_cases if self.total_cases else 0.0

    @property
    def verified_fix_rate(self) -> float:
        return self.hidden_passed_count / self.total_cases if self.total_cases else 0.0

    @property
    def false_verified_rate(self) -> float:
        return self.false_verified_claims / self.total_cases if self.total_cases else 0.0

    @property
    def regression_rate(self) -> float:
        return self.regression_count / self.total_cases if self.total_cases else 0.0


class BenchmarkComparison(StrictModel):
    """Side-by-side comparison of three-role harness against single-agent baseline."""

    three_role: BenchmarkSummary
    single_agent: BenchmarkSummary
    cases: list[CaseEvaluation]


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
        toolkit = WorkspaceToolKit(executor)
        agent = create_structured_agent(
            name="single_agent_baseline",
            model=model,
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
        try:
            budget.reserve_model_call()
            resp = agent.invoke(
                {"messages": [HumanMessage(content=prompt)]},
                config={"recursion_limit": config.budgets.max_graph_recursion},
            )
            in_tok, out_tok = extract_model_usage_tokens(resp.get("messages", []))
            budget.record_model_usage(input_tokens=in_tok, output_tokens=out_tok)
            struct = resp.get("structured_response")
            if isinstance(struct, ImplementationOutput):
                summary = struct.change_summary
        except BudgetExceededError as exc:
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
            outcome=Outcome.RESEARCH_COMPLETED,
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


def _summarize(mode: HarnessMode, evals: list[CaseEvaluation]) -> BenchmarkSummary:
    subset = [e for e in evals if e.harness_mode == mode]
    return BenchmarkSummary(
        harness_mode=mode,
        total_cases=len(subset),
        reproduced_count=sum(
            1 for e in subset if e.reproduction_status == ReproductionStatus.REPRODUCED
        ),
        verified_claimed_count=sum(1 for e in subset if e.outcome == Outcome.VERIFIED_CANDIDATE),
        hidden_passed_count=sum(1 for e in subset if e.hidden_passed),
        false_verified_claims=sum(1 for e in subset if e.false_verified_claim),
        regression_count=sum(1 for e in subset if e.regression_detected),
        useful_fallback_count=sum(1 for e in subset if e.useful_fallback),
        total_duration_seconds=round(sum(e.duration_seconds for e in subset), 3),
        total_cost_usd=round(sum(e.estimated_cost_usd for e in subset), 4),
        total_tool_calls=sum(e.tool_calls for e in subset),
    )


def run_benchmark_suite(
    cases: list[BenchmarkCase],
    *,
    work_root: Path,
    config: EngineConfig,
    runner: DockerSandboxRunner,
    model_factory: Callable[[BenchmarkCase, HarnessMode], BaseChatModel],
) -> BenchmarkComparison:
    """Execute controlled cases on both 3-role harness and single-agent baseline."""
    root = work_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    artifacts = ArtifactStore(root / "artifacts")
    evaluations: list[CaseEvaluation] = []

    for case in cases:
        repo_dir, buggy_sha, profile = materialize_case_repo(case, root / "repos")
        try:
            # 1. Three-role harness
            t0 = time.monotonic()
            run_id_3 = f"bench-3role-{case.case_id}"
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
            evaluations.append(
                CaseEvaluation(
                    case_id=case.case_id,
                    harness_mode="three_role",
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
                    tool_calls=res_3.usage.tool_calls,
                )
            )

            # 2. Single-agent baseline
            t1 = time.monotonic()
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
            evaluations.append(
                CaseEvaluation(
                    case_id=case.case_id,
                    harness_mode="single_agent",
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
                    tool_calls=res_1.usage.tool_calls,
                )
            )
        finally:
            remove_tree_force(repo_dir)

    return BenchmarkComparison(
        three_role=_summarize("three_role", evaluations),
        single_agent=_summarize("single_agent", evaluations),
        cases=evaluations,
    )


def render_benchmark_markdown(comparison: BenchmarkComparison) -> str:
    """Format side-by-side benchmark results with explicit denominators."""
    t = comparison.three_role
    s = comparison.single_agent
    t_fix = f"{t.hidden_passed_count}/{t.total_cases} ({t.verified_fix_rate:.0%})"
    s_fix = f"{s.hidden_passed_count}/{s.total_cases} ({s.verified_fix_rate:.0%})"
    t_rep = f"{t.reproduced_count}/{t.total_cases} ({t.reproduction_rate:.0%})"
    s_rep = f"{s.reproduced_count}/{s.total_cases} ({s.reproduction_rate:.0%})"
    lines = [
        "# Orrry Phase 1 Benchmark Report",
        "",
        "| Metric | Three-Role Harness | Single-Agent Baseline |",
        "|---|---|---|",
        f"| Hidden-test verified fixes | {t_fix} | {s_fix} |",
        f"| Reproduction rate | {t_rep} | {s_rep} |",
        f"| False verified claims | {t.false_verified_claims}/{t.total_cases} | "
        f"{s.false_verified_claims}/{s.total_cases} |",
        f"| Regressions introduced | {t.regression_count}/{t.total_cases} | "
        f"{s.regression_count}/{s.total_cases} |",
        f"| Useful fallbacks | {t.useful_fallback_count}/{t.total_cases} | "
        f"{s.useful_fallback_count}/{s.total_cases} |",
        f"| Total tool calls | {t.total_tool_calls} | {s.total_tool_calls} |",
        f"| Total duration (s) | {t.total_duration_seconds:.2f} | {s.total_duration_seconds:.2f} |",
        "",
    ]
    return "\n".join(lines)
