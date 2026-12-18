"""Unit tests for the controlled benchmark suite and hidden-test evaluator."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from benchmarks.cases import BenchmarkCase, build_controlled_cases
from benchmarks.runner import (
    BenchmarkComparison,
    HarnessMode,
    evaluate_patch_with_hidden_tests,
    materialize_case_repo,
    render_benchmark_markdown,
    run_benchmark_suite,
)
from orrry.config import EngineConfig, RepositoryProfile
from orrry.domain import Outcome
from orrry.storage import ArtifactStore
from orrry.workspace import CommandOutput, DockerSandboxRunner, SandboxError


class _BenchScriptedModel(BaseChatModel):
    handler: Any

    @property
    def _llm_type(self) -> str:
        return "bench-scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _BenchScriptedModel:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self.handler(messages))])


def _is_case_fixed(case_id: str, ws: Path) -> bool:
    if case_id == "case-01-overbooking":
        return "available < requested" in (ws / "src" / "booking.ts").read_text(encoding="utf-8")
    if case_id == "case-02-discount-rounding":
        return "Math.round" in (ws / "src" / "pricing.ts").read_text(encoding="utf-8")
    if case_id == "case-03-empty-cart":
        return "prices.length === 0" in (ws / "src" / "cart.ts").read_text(encoding="utf-8")
    if case_id == "case-05-negative-quantity-guard":
        return "qty <= 0" in (ws / "src" / "qty.ts").read_text(encoding="utf-8")
    return True


class _BenchStubRunner(DockerSandboxRunner):
    def __init__(self) -> None:
        super().__init__(container_uid_gid="1000:1000")
        self.hidden_seen_by_agent = False

    def check_available(self) -> str:
        return "stub-28.0"

    def list_managed_containers(self, run_id: str | None = None) -> list[str]:
        return []

    def list_managed_networks(self, run_id: str | None = None) -> list[str]:
        return []

    def list_managed_volumes(
        self, run_id: str | None = None, *, generation: int | None = None
    ) -> list[str]:
        return []

    def cleanup_orphans(self, run_id: str | None = None) -> list[str]:
        return []

    def execute_in_container(
        self,
        *,
        run_id: str,
        role: Any,
        workspace_dir: Path,
        command_argv: list[str],
        profile: RepositoryProfile,
        read_only_workspace: bool,
        timeout_seconds: int | None = None,
        allow_network: bool = False,
        network_name: str | None = None,
        extra_env: Any = None,
        secrets_to_redact: Any = (),
        max_output_bytes: int = 65536,
    ) -> CommandOutput:
        is_eval = run_id.endswith("-eval")
        if not is_eval and (workspace_dir / "tests" / "hidden_eval.test.ts").exists():
            self.hidden_seen_by_agent = True

        fixed = _is_case_fixed(profile.repository_id, workspace_dir)
        if "tests/repro.test.ts" in command_argv or "tests/hidden_eval.test.ts" in command_argv:
            return CommandOutput(
                argv=list(command_argv),
                exit_code=0 if fixed else 1,
                stdout="# tests 1\n# pass 1\n" if fixed else "",
                stderr="" if fixed else "AssertionError: bug reproduced",
                duration_seconds=0.02,
            )
        return CommandOutput(
            argv=list(command_argv),
            exit_code=0,
            stdout="# tests 1\n# pass 1\n",
            stderr="",
            duration_seconds=0.02,
        )


def _patch_args_for_case(case: BenchmarkCase) -> dict[str, str] | None:
    if case.case_id == "case-01-overbooking":
        return {
            "relative_path": "src/booking.ts",
            "old_text": "if (available <= 0) throw new Error('full');",
            "new_text": "if (available < requested) throw new Error('full');",
        }
    if case.case_id == "case-02-discount-rounding":
        return {
            "relative_path": "src/pricing.ts",
            "old_text": "Math.floor",
            "new_text": "Math.round",
        }
    if case.case_id == "case-03-empty-cart":
        return {
            "relative_path": "src/cart.ts",
            "old_text": "  return prices.reduce((a, b) => a + b, 0);",
            "new_text": (
                "  if (prices.length === 0) throw new Error('empty cart');\n"
                "  return prices.reduce((a, b) => a + b, 0);"
            ),
        }
    if case.case_id == "case-05-negative-quantity-guard":
        return {
            "relative_path": "src/qty.ts",
            "old_text": "if (qty === 0)",
            "new_text": "if (qty <= 0)",
        }
    return None


def test_controlled_benchmark_suite_evaluates_three_role_vs_single_agent(
    tmp_path: Path,
) -> None:
    cases = build_controlled_cases()
    assert len(cases) == 5

    runner = _BenchStubRunner()
    skills_dir = Path(__file__).resolve().parents[2] / "skills"
    config = EngineConfig(artifacts_dir=tmp_path / "unused", skills_dir=skills_dir)

    def model_factory(case: BenchmarkCase, mode: HarnessMode) -> BaseChatModel:
        state = {"inv_wrote": False}

        def handler(messages: list[BaseMessage]) -> AIMessage:
            first_user = str(messages[1].content) if len(messages) > 1 else ""
            if "Independently review this candidate patch" in first_user:
                cand_hash = ""
                for msg in messages:
                    for line in str(msg.content).splitlines():
                        if line.startswith("Exact candidate_hash to include in ReviewReport: "):
                            cand_hash = line.split(": ", 1)[1].strip()
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "ReviewReport",
                            "args": {
                                "verdict": "APPROVED",
                                "candidate_hash": cand_hash,
                                "summary": "Clean minimal fix.",
                                "findings": [],
                            },
                            "id": "rev",
                        }
                    ],
                )

            if "Implement the smallest safe fix" in first_user or mode == "single_agent":
                patch_args = _patch_args_for_case(case)
                if len(messages) == 2 and patch_args is not None:
                    # Single-agent intentionally skips case-05 to demonstrate comparison delta.
                    if mode == "single_agent" and case.case_id == "case-05-negative-quantity-guard":
                        return AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "ImplementationOutput",
                                    "args": {
                                        "plan_summary": "Skipped fix",
                                        "change_summary": "No patch applied",
                                    },
                                    "id": "s-skip",
                                }
                            ],
                        )
                    return AIMessage(
                        content="",
                        tool_calls=[{"name": "apply_patch", "args": patch_args, "id": "ap"}],
                    )
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "ImplementationOutput",
                            "args": {
                                "plan_summary": "Minimal fix",
                                "change_summary": "Fixed defect",
                                "modified_files": [patch_args["relative_path"]]
                                if patch_args
                                else [],
                            },
                            "id": "impl-done",
                        }
                    ],
                )

            # Investigation stage
            if case.expected_outcome == Outcome.RESEARCH_COMPLETED:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "InvestigationOutput",
                            "args": {
                                "summary": "External gateway state unavailable locally.",
                                "confirmed_facts": ["parseEvent passes unit tests"],
                                "hypotheses": [
                                    {
                                        "description": "Upstream vendor timeout",
                                        "supporting_evidence": [],
                                        "missing_or_contradicting": ["No local repro"],
                                        "confidence": "LOW",
                                        "validation_experiment": "Inspect gateway logs",
                                        "status": "INCONCLUSIVE",
                                    }
                                ],
                            },
                            "id": "inv-fb",
                        }
                    ],
                )

            if not state["inv_wrote"]:
                state["inv_wrote"] = True
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "write_reproduction",
                            "args": {
                                "relative_path": "tests/repro.test.ts",
                                "content": "// failing repro\n",
                            },
                            "id": "wr",
                        }
                    ],
                )
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "InvestigationOutput",
                        "args": {
                            "summary": "Reproduced bug",
                            "root_cause": "Missing boundary check",
                            "reproduction_test_path": "tests/repro.test.ts",
                        },
                        "id": "inv-ok",
                    }
                ],
            )

        return _BenchScriptedModel(handler=handler)

    comparison = run_benchmark_suite(
        cases,
        work_root=tmp_path / "bench",
        config=config,
        runner=runner,
        model_factory=model_factory,
    )

    assert runner.hidden_seen_by_agent is False
    assert comparison.three_role.total_cases == 5
    assert comparison.three_role.verified_claimed_count == 4
    assert comparison.three_role.hidden_passed_count == 5  # 4 fixed + 1 fallback baseline pass
    assert comparison.three_role.false_verified_claims == 0
    assert comparison.three_role.useful_fallback_count == 1
    assert comparison.single_agent.hidden_passed_count == 4

    md = render_benchmark_markdown(comparison)
    assert "Three-Role Harness" in md
    assert "False verified claims | 0/5" in md


def test_hidden_evaluator_detects_unfixed_patch(tmp_path: Path) -> None:
    case = build_controlled_cases()[0]
    repo_dir, buggy_sha, profile = materialize_case_repo(case, tmp_path / "repos")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    runner = _BenchStubRunner()

    ev = evaluate_patch_with_hidden_tests(
        case=case,
        repo_dir=repo_dir,
        buggy_sha=buggy_sha,
        profile=profile,
        runner=runner,
        artifacts=artifacts,
        run_id="run-unfixed",
        patch_ref=None,
        eval_root=tmp_path / "eval",
    )
    assert ev.passed is False


class _BenchOutageError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def test_benchmark_persists_incrementally_and_stops_cleanly_on_provider_outage(
    tmp_path: Path,
) -> None:
    cases = build_controlled_cases()[:3]
    runner = _BenchStubRunner()
    skills_dir = Path(__file__).resolve().parents[2] / "skills"
    config = EngineConfig(artifacts_dir=tmp_path / "unused", skills_dir=skills_dir)
    json_out = tmp_path / "reports" / "bench.json"
    md_out = tmp_path / "reports" / "bench.md"

    def model_factory(case: BenchmarkCase, mode: HarnessMode) -> BaseChatModel:
        def handler(messages: list[BaseMessage]) -> AIMessage:
            if case.case_id == cases[0].case_id and mode == "single_agent":
                raise _BenchOutageError(503, "503 UNAVAILABLE persistent provider outage")
            if case.case_id == cases[1].case_id:
                raise AssertionError("Unexecuted cases must not invoke model after outage stop")
            if mode == "three_role":
                first_user = str(messages[1].content) if len(messages) > 1 else ""
                if "Independently review" in first_user:
                    cand_hash = ""
                    for msg in messages:
                        for line in str(msg.content).splitlines():
                            if line.startswith("Exact candidate_hash to include in ReviewReport: "):
                                cand_hash = line.split(": ", 1)[1].strip()
                    return AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "ReviewReport",
                                "args": {
                                    "verdict": "APPROVED",
                                    "candidate_hash": cand_hash,
                                    "summary": "Clean.",
                                    "findings": [],
                                },
                                "id": "rev",
                            }
                        ],
                    )
                if "Implement the smallest" in first_user:
                    patch_args = _patch_args_for_case(case)
                    if len(messages) == 2 and patch_args is not None:
                        return AIMessage(
                            content="",
                            tool_calls=[{"name": "apply_patch", "args": patch_args, "id": "ap"}],
                        )
                    return AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "ImplementationOutput",
                                "args": {
                                    "plan_summary": "Fix",
                                    "change_summary": "Fixed",
                                    "modified_files": ["src/booking.ts"],
                                },
                                "id": "impl",
                            }
                        ],
                    )
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "InvestigationOutput",
                            "args": {
                                "summary": "Fallback",
                                "confirmed_facts": ["fact"],
                            },
                            "id": "inv",
                        }
                    ],
                )
            return AIMessage(content="ok")

        return _BenchScriptedModel(handler=handler)

    comp = run_benchmark_suite(
        cases,
        work_root=tmp_path / "bench",
        config=config,
        runner=runner,
        model_factory=model_factory,
        incremental_json_path=json_out,
        incremental_markdown_path=md_out,
        stop_on_provider_outage=True,
        provider_outage_threshold=1,
    )
    assert comp.aborted_reason is not None
    assert "provider outage" in comp.aborted_reason
    # Case 0: three_role completed (1), single_agent provider outage (1);
    # remaining cases 1 & 2 marked not_executed (2 each).
    assert comp.three_role.total_cases == 3
    assert comp.three_role.executed_cases == 1
    assert comp.three_role.not_executed_count == 2
    assert comp.single_agent.executed_cases == 1
    assert comp.single_agent.provider_failure_count == 1
    assert comp.single_agent.not_executed_count == 2
    assert json_out.exists()
    persisted = BenchmarkComparison.model_validate_json(json_out.read_text(encoding="utf-8"))
    assert persisted.single_agent.not_executed_count == 2
    md_text = md_out.read_text(encoding="utf-8")
    assert "Not executed (skipped after abort)" in md_text


def test_benchmark_distinguishes_infra_failures_from_agent_outcomes(tmp_path: Path) -> None:
    case = build_controlled_cases()[0]

    class _InfraFailRunner(_BenchStubRunner):
        def execute_in_container(self, **kwargs: Any) -> CommandOutput:
            raise SandboxError("docker daemon socket missing")

    config = EngineConfig(
        artifacts_dir=tmp_path / "unused",
        skills_dir=Path(__file__).resolve().parents[2] / "skills",
    )

    def _model_factory(_c: BenchmarkCase, _m: HarnessMode) -> BaseChatModel:
        return _BenchScriptedModel(
            handler=lambda _msgs: AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "InvestigationOutput",
                        "args": {"summary": "none", "confirmed_facts": ["x"]},
                        "id": "inv",
                    }
                ],
            )
        )

    comp = run_benchmark_suite(
        [case],
        work_root=tmp_path / "bench-infra",
        config=config,
        runner=_InfraFailRunner(),
        model_factory=_model_factory,
    )
    assert comp.aborted_reason is None
    assert comp.three_role.infra_failure_count == 1 or comp.three_role.completed_count == 1
    # single_agent handles BudgetExceededError or SandboxError -> infra_error or blocked
    assert comp.three_role.provider_failure_count == 0
    assert comp.single_agent.provider_failure_count == 0


def test_benchmark_respects_aggregate_suite_allowance_and_denominators(tmp_path: Path) -> None:
    from orrry.config import BudgetConfig, ModelConfig

    cases = build_controlled_cases()[:3]
    runner = _BenchStubRunner()
    config = EngineConfig(
        artifacts_dir=tmp_path / "unused",
        skills_dir=Path(__file__).resolve().parents[2] / "skills",
        model=ModelConfig(
            provider="google_genai",
            model_name="gemini-3.5-flash-lite",
            input_cost_per_1m_tokens=0.30,
            output_cost_per_1m_tokens=2.50,
            max_tokens=1024,
        ),
        budgets=BudgetConfig(max_active_minutes=5, max_estimated_cost_usd=0.10),
    )

    def _model_factory(_c: BenchmarkCase, _m: HarnessMode) -> BaseChatModel:
        return _BenchScriptedModel(
            handler=lambda _msgs: AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "InvestigationOutput",
                        "args": {"summary": "none", "confirmed_facts": ["x"]},
                        "id": "inv",
                    }
                ],
                usage_metadata={"input_tokens": 500, "output_tokens": 200, "total_tokens": 700},
            )
        )

    # $1.00 allowance with $0.92 already consumed -> only $0.08 (< $0.10 per-run cap) remains.
    comp = run_benchmark_suite(
        cases,
        work_root=tmp_path / "bench-cap",
        config=config,
        runner=runner,
        model_factory=_model_factory,
        suite_budget_usd=1.00,
        prior_spent_usd=0.92,
    )
    assert comp.aborted_reason is not None
    assert "remaining aggregate allowance" in comp.aborted_reason
    assert comp.three_role.completed_count == 0
    assert comp.three_role.executed_cases == 0
    assert comp.three_role.not_executed_count == 3
    assert comp.single_agent.not_executed_count == 3
    md = render_benchmark_markdown(comp)
    assert "Completed cases" in md
    assert "Attempted cases" in md
    assert "Verified fixes (of completed)" in md
    assert "Verified fixes (of attempted)" in md
