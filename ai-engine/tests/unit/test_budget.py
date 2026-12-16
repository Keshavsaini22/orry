"""Unit tests for shared persistent budget enforcement."""

from __future__ import annotations

import pytest

from orrry.config import BudgetConfig
from orrry.domain import UsageSummary
from orrry.security import BudgetExceededError, RunBudgetEnforcer


def test_budget_tracker_enforces_tool_cost_fix_hypothesis_and_time_limits() -> None:
    now = {"t": 100.0}
    updates: list[UsageSummary] = []
    tracker = RunBudgetEnforcer(
        BudgetConfig(
            max_active_minutes=1,
            max_tool_calls=2,
            max_fix_attempts=1,
            max_hypotheses=3,
            max_estimated_cost_usd=1.0,
        ),
        on_update=updates.append,
        clock=lambda: now["t"],
    )

    assert tracker.reserve_tool_call() == 1
    assert tracker.reserve_tool_call() == 2
    with pytest.raises(BudgetExceededError, match="Tool call budget"):
        tracker.reserve_tool_call()

    assert tracker.reserve_model_call(estimated_cost_usd=0.6) == 1
    with pytest.raises(BudgetExceededError, match="cost budget"):
        tracker.reserve_model_call(estimated_cost_usd=0.5)

    assert tracker.reserve_fix_attempt() == 1
    with pytest.raises(BudgetExceededError, match="Fix attempt budget"):
        tracker.reserve_fix_attempt()

    tracker.record_hypotheses(2)
    with pytest.raises(BudgetExceededError, match="Hypothesis budget"):
        tracker.record_hypotheses(2)

    now["t"] = 200.0
    with pytest.raises(BudgetExceededError, match="time budget"):
        tracker.check_time_budget()
    assert len(updates) >= 4


def test_budget_tracker_serializes_concurrent_tool_reservations() -> None:
    import time
    from concurrent.futures import ThreadPoolExecutor

    active_callbacks = {"n": 0, "overlap": False}

    def _on_update(_: UsageSummary) -> None:
        active_callbacks["n"] += 1
        if active_callbacks["n"] > 1:
            active_callbacks["overlap"] = True
        time.sleep(0.005)
        active_callbacks["n"] -= 1

    tracker = RunBudgetEnforcer(BudgetConfig(max_tool_calls=50), on_update=_on_update)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: tracker.reserve_tool_call(), range(20)))

    assert sorted(results) == list(range(1, 21))
    assert active_callbacks["overlap"] is False
    assert tracker.snapshot().tool_calls == 20
