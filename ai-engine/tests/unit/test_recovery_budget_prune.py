"""Unit tests for Milestone 3 per-request pricing, budget persistence, scopes, and pruning."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from orrry.ai import (
    BudgetModelCallbackHandler,
    BudgetRetryingChatModel,
    InvestigationOutput,
    classify_transient_model_error,
    create_structured_agent,
)
from orrry.app.process_control import derive_worker_scope_unit, verify_current_cgroup_scope
from orrry.config import BudgetConfig, ModelConfig
from orrry.domain import UsageSummary
from orrry.security import BudgetExceededError, RunBudgetEnforcer
from orrry.storage import ArtifactStore, OwnershipLostError


class _MultiTurnMockModel(BaseChatModel):
    responses: list[Any]
    idx: int = 0

    @property
    def _llm_type(self) -> str:
        return "multi-turn-mock"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _MultiTurnMockModel:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        item = self.responses[self.idx]
        self.idx += 1
        if isinstance(item, BaseException):
            raise item
        return ChatResult(generations=[ChatGeneration(message=item)])


def test_per_request_model_callback_reserves_each_turn_and_never_refunds_on_crash() -> None:
    persisted: list[UsageSummary] = []
    model_cfg = ModelConfig(
        provider="google_genai",
        model_name="gemini-3.5-flash-lite",
        max_tokens=2048,
        input_cost_per_1m_tokens=0.30,
        output_cost_per_1m_tokens=2.50,
    )
    reserved_per_req = model_cfg.conservative_request_reservation_usd()
    assert reserved_per_req is not None and reserved_per_req > 0.0

    budget = RunBudgetEnforcer(
        BudgetConfig(max_estimated_cost_usd=1.0),
        on_update=persisted.append,
    )
    handler = BudgetModelCallbackHandler(budget=budget, model_config=model_cfg)

    @tool
    def echo(text: str) -> str:
        """Echo test input."""
        return text

    # Turn 1 calls echo (100 in, 50 out); Turn 2 crashes mid-call -> reservation MUST remain!
    model = _MultiTurnMockModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "echo", "args": {"text": "hi"}, "id": "c1"}],
                usage_metadata={"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500},
            ),
            RuntimeError("simulated connection drop during turn 2"),
        ]
    )
    agent = create_structured_agent(
        name="budget_test_agent",
        model=model,
        tools=[echo],
        system_prompt="Use echo then respond.",
        response_format=InvestigationOutput,
    )

    with pytest.raises(RuntimeError, match="simulated connection drop"):
        agent.invoke(
            {"messages": [HumanMessage(content="test")]},
            config={"callbacks": [handler]},
        )

    snap = budget.snapshot()
    assert snap.model_calls == 2
    assert snap.input_tokens == 1000
    assert snap.output_tokens == 500
    assert snap.cost_estimation_status == "estimated"

    actual_turn1 = model_cfg.compute_cost_usd(1000, 500)
    assert actual_turn1 is not None
    reserved_turn2 = model_cfg.conservative_request_reservation_usd(estimated_input_tokens=4096)
    assert reserved_turn2 is not None and reserved_turn2 > 0.0
    expected_total = round(actual_turn1 + reserved_turn2, 8)
    assert snap.estimated_cost_usd == pytest.approx(expected_total, rel=1e-6)
    # Turn 2 reservation was persisted BEFORE the outbound call raised.
    assert any(u.model_calls == 2 for u in persisted)


def test_unknown_pricing_is_never_reported_as_zero_cost_enforcement() -> None:
    unpriced = ModelConfig(provider="google_genai", model_name="custom-unpriced")
    assert unpriced.has_pricing() is False
    assert unpriced.compute_cost_usd(100, 100) is None
    assert unpriced.conservative_request_reservation_usd() is None

    budget = RunBudgetEnforcer(BudgetConfig(max_estimated_cost_usd=1.0))
    budget.reserve_model_call(estimated_cost_usd=unpriced.conservative_request_reservation_usd())
    budget.record_model_usage(input_tokens=500, output_tokens=200)
    snap = budget.snapshot()
    assert snap.model_calls == 1
    assert snap.cost_estimation_status == "unknown_pricing"

    strict_budget = RunBudgetEnforcer(
        BudgetConfig(max_estimated_cost_usd=1.0, require_known_pricing=True)
    )
    with pytest.raises(BudgetExceededError, match="pricing is unconfigured"):
        strict_budget.reserve_model_call(
            estimated_cost_usd=unpriced.conservative_request_reservation_usd()
        )


def test_active_time_accumulates_across_restored_usage_and_flushes() -> None:
    now = {"t": 200.0}
    flushed: list[UsageSummary] = []
    initial = UsageSummary(
        model_calls=2,
        input_tokens=400,
        output_tokens=150,
        estimated_cost_usd=0.05,
        cost_estimation_status="estimated",
        active_seconds=42.5,
    )
    budget = RunBudgetEnforcer(
        BudgetConfig(max_active_minutes=10),
        initial_usage=initial,
        on_update=flushed.append,
        clock=lambda: now["t"],
    )
    now["t"] = 207.5
    snap = budget.flush_active_time()
    assert snap.active_seconds == pytest.approx(50.0, abs=1e-3)
    assert snap.model_calls == 2
    assert len(flushed) == 1


def test_worker_scope_unit_naming_and_cgroup_check() -> None:
    u1 = derive_worker_scope_unit("run/weird id:1", 1)
    u2 = derive_worker_scope_unit("run/weird id:1", 2)
    u3 = derive_worker_scope_unit("other-run", 1)
    assert u1.startswith("orrry-w-") and u1.endswith(".scope")
    assert u1 != u2 != u3
    with pytest.raises(RuntimeError):
        verify_current_cgroup_scope("orrry-nonexistent-999.scope")


def test_artifact_prune_protects_recently_modified_nested_files(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    store.write_text(
        "run-nested",
        artifact_id="res",
        kind="result",
        relative_path="attempts/2/result.json",
        text='{"ok": true}\n',
    )
    now = 1_700_000_000.0
    # Backdate ONLY the root run_dir, leaving nested attempts/2/result.json recent.
    os.utime(store.run_dir("run-nested"), (now - 40 * 86400, now - 40 * 86400))

    assert prune_res_check(store, now)


def prune_res_check(store: ArtifactStore, now: float) -> bool:
    seen_candidates: list[str] = []
    pruned = store.prune_expired_runs(
        older_than_days=30,
        dry_run=True,
        now_epoch=now,
        run_action=lambda rid, _c, _p, _d: seen_candidates.append(rid) or False,
    )
    return pruned == [] and seen_candidates == []


def test_callback_errors_prevent_model_call_scale_on_large_context_and_preserve_missing_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from orrry.ai import create_or_get_chat_model

    # 1. Provider retries default to 0 so SDK retries cannot bypass reservations.
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-xyz")
    mcfg = ModelConfig(
        provider="google_genai",
        model_name="gemini-3.5-flash-lite",
        max_tokens=2048,
        input_cost_per_1m_tokens=0.30,
        output_cost_per_1m_tokens=2.50,
    )
    chat_model = create_or_get_chat_model(mcfg)
    assert getattr(chat_model, "max_retries", None) == 0

    # 2. BudgetExceededError inside callback MUST propagate BEFORE _generate executes.
    calls = {"generated": 0}

    class _CountingMock(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "counting"

        def bind_tools(self, tools: Any, **kwargs: Any) -> _CountingMock:
            return self

        def _generate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> ChatResult:
            calls["generated"] += 1
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "InvestigationOutput",
                                    "args": {"summary": "done"},
                                    "id": "x1",
                                }
                            ],
                        )
                    )
                ]
            )

    strict_budget = RunBudgetEnforcer(
        BudgetConfig(max_estimated_cost_usd=0.01, require_known_pricing=True)
    )
    strict_handler = BudgetModelCallbackHandler(
        budget=strict_budget,
        model_config=ModelConfig(provider="google_genai", model_name="unpriced"),
    )
    assert strict_handler.raise_error is True
    agent = create_structured_agent(
        name="strict_agent",
        model=_CountingMock(),
        tools=[],
        system_prompt="sys",
        response_format=InvestigationOutput,
    )
    with pytest.raises(BudgetExceededError, match="pricing is unconfigured"):
        agent.invoke(
            {"messages": [HumanMessage(content="test")]},
            config={"callbacks": [strict_handler]},
        )
    assert calls["generated"] == 0

    # 3. Large input prompt scales reservation > $0.015 and missing usage preserves reservation.
    large_budget = RunBudgetEnforcer(BudgetConfig(max_estimated_cost_usd=1.0))
    large_handler = BudgetModelCallbackHandler(budget=large_budget, model_config=mcfg)
    huge_text = "x" * 300_000  # ~100k estimated tokens -> > $0.03 input reserve alone
    agent2 = create_structured_agent(
        name="large_agent",
        model=_CountingMock(),
        tools=[],
        system_prompt="sys",
        response_format=InvestigationOutput,
    )
    agent2.invoke(
        {"messages": [HumanMessage(content=huge_text)]},
        config={"callbacks": [large_handler]},
    )
    snap = large_budget.snapshot()
    assert snap.model_calls == 1
    # Must exceed minimal default reservation and MUST NOT be refunded to $0.00!
    assert snap.estimated_cost_usd > 0.03


class _HttpStatusError(RuntimeError):
    def __init__(self, status_code: int, message: str, *, retry_after: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.headers = {"Retry-After": retry_after} if retry_after is not None else {}


def test_transient_retry_classification_rejects_permanent_errors() -> None:
    assert classify_transient_model_error(_HttpStatusError(503, "503 UNAVAILABLE")) == (True, None)
    assert classify_transient_model_error(
        _HttpStatusError(429, "rate limit exceeded", retry_after="3.5")
    ) == (True, 3.5)
    assert classify_transient_model_error(
        _HttpStatusError(429, "free_tier_quota_exceeded limit: 0")
    ) == (False, None)
    assert classify_transient_model_error(_HttpStatusError(401, "API_KEY_INVALID")) == (
        False,
        None,
    )
    assert classify_transient_model_error(_HttpStatusError(400, "invalid argument")) == (
        False,
        None,
    )
    assert classify_transient_model_error(BudgetExceededError("over")) == (False, None)
    assert classify_transient_model_error(OwnershipLostError("lost")) == (False, None)


def test_budget_retrying_chat_model_bounds_retries_and_preserves_tool_calls() -> None:
    tool_runs = {"count": 0}

    @tool
    def probe_tool(arg: str) -> str:
        """Probe side-effect counter."""
        tool_runs["count"] += 1
        return f"probed:{arg}"

    mcfg = ModelConfig(
        provider="google_genai",
        model_name="gemini-3.5-flash-lite",
        input_cost_per_1m_tokens=0.30,
        output_cost_per_1m_tokens=2.50,
        max_tokens=128,
    )
    budget = RunBudgetEnforcer(BudgetConfig(max_estimated_cost_usd=1.0, max_active_minutes=5))
    # Call 1: invokes probe_tool once; Call 2: 2 transient errors (503, 429) without repeating tool!
    inner = _MultiTurnMockModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "probe_tool", "args": {"arg": "a"}, "id": "t1"}],
            ),
            _HttpStatusError(503, "503 UNAVAILABLE"),
            _HttpStatusError(429, "429 rate limited", retry_after="1.2"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "InvestigationOutput",
                        "args": {"summary": "done after transient retries"},
                        "id": "inv-final",
                    }
                ],
                usage_metadata={"input_tokens": 200, "output_tokens": 50, "total_tokens": 250},
            ),
        ]
    )
    slept: list[float] = []
    retrying = BudgetRetryingChatModel(
        inner=inner,
        budget=budget,
        runtime_model_config=mcfg,
        max_transient_retries=2,
        initial_backoff_seconds=2.0,
        sleep_fn=lambda s: slept.append(s),
        jitter_fn=lambda _: 0.0,
    )
    handler = BudgetModelCallbackHandler(budget=budget, model_config=mcfg)
    agent = create_structured_agent(
        name="retry_agent",
        model=retrying,
        tools=[probe_tool],
        system_prompt="sys",
        response_format=InvestigationOutput,
    )
    resp = agent.invoke(
        {"messages": [HumanMessage(content="test")]},
        config={"callbacks": [handler]},
    )
    assert isinstance(resp["structured_response"], InvestigationOutput)
    # Tool executed ONLY once (retry happened on model call #2, never replaying tool calls!).
    assert tool_runs["count"] == 1
    assert inner.idx == 4
    # 1 initial call (Call 1) + 1 initial call (Call 2) + 2 transient retries = 4 billable calls.
    snap = budget.snapshot()
    assert snap.model_calls == 4
    # Failed Call 2 attempts kept conservative reservations without refunding.
    assert snap.estimated_cost_usd > mcfg.compute_cost_usd(200, 50)
    assert slept  # backoff sleep occurred via interruptible wait


def test_budget_retrying_model_stops_at_max_retries_and_on_ownership_loss() -> None:
    mcfg = ModelConfig(
        provider="google_genai",
        model_name="gemini-3.5-flash-lite",
        input_cost_per_1m_tokens=0.30,
        output_cost_per_1m_tokens=2.50,
    )
    # 1. Persistent 503 fails after 3 total attempts (1 initial + 2 retries).
    budget1 = RunBudgetEnforcer(BudgetConfig(max_estimated_cost_usd=1.0))
    inner1 = _MultiTurnMockModel(
        responses=[
            _HttpStatusError(503, "503 down 1"),
            _HttpStatusError(503, "503 down 2"),
            _HttpStatusError(503, "503 down 3"),
            AIMessage(content="never reached"),
        ]
    )
    retrying1 = BudgetRetryingChatModel(
        inner=inner1,
        budget=budget1,
        runtime_model_config=mcfg,
        max_transient_retries=2,
        initial_backoff_seconds=0.05,
        sleep_fn=lambda _: None,
        jitter_fn=lambda _: 0.0,
    )
    h1 = BudgetModelCallbackHandler(budget=budget1, model_config=mcfg)
    with pytest.raises(_HttpStatusError, match="503 down 3"):
        retrying1.invoke([HumanMessage(content="hi")], config={"callbacks": [h1]})
    assert inner1.idx == 3
    assert budget1.snapshot().model_calls == 3

    # 2. Ownership loss interrupts wait immediately before retry executes.
    owned = {"flag": True}

    def fake_sleep(_seconds: float) -> None:
        owned["flag"] = False

    budget2 = RunBudgetEnforcer(BudgetConfig(max_estimated_cost_usd=1.0))
    inner2 = _MultiTurnMockModel(
        responses=[_HttpStatusError(503, "503 transient"), AIMessage(content="never")]
    )
    retrying2 = BudgetRetryingChatModel(
        inner=inner2,
        budget=budget2,
        runtime_model_config=mcfg,
        ownership_check=lambda: owned["flag"],
        max_transient_retries=2,
        initial_backoff_seconds=5.0,
        sleep_fn=fake_sleep,
        jitter_fn=lambda _: 0.0,
    )
    h2 = BudgetModelCallbackHandler(budget=budget2, model_config=mcfg)
    with pytest.raises(OwnershipLostError):
        retrying2.invoke([HumanMessage(content="hi")], config={"callbacks": [h2]})
    assert inner2.idx == 1

    # 3. Budget exhaustion prevents retry attempt from starting.
    mcfg_tight = ModelConfig(
        provider="google_genai",
        model_name="gemini-3.5-flash-lite",
        input_cost_per_1m_tokens=0.30,
        output_cost_per_1m_tokens=2.50,
        conservative_call_cost_usd=0.008,
    )
    budget3 = RunBudgetEnforcer(BudgetConfig(max_estimated_cost_usd=0.015))
    inner3 = _MultiTurnMockModel(
        responses=[_HttpStatusError(503, "503 transient"), AIMessage(content="never")]
    )
    retrying3 = BudgetRetryingChatModel(
        inner=inner3,
        budget=budget3,
        runtime_model_config=mcfg_tight,
        max_transient_retries=2,
        initial_backoff_seconds=0.05,
        sleep_fn=lambda _: None,
        jitter_fn=lambda _: 0.0,
    )
    h3 = BudgetModelCallbackHandler(budget=budget3, model_config=mcfg_tight)
    with pytest.raises(BudgetExceededError):
        retrying3.invoke([HumanMessage(content="hi")], config={"callbacks": [h3]})
    assert inner3.idx == 1
