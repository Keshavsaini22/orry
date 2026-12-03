"""Unit tests for shared persistent budget enforcement."""

from __future__ import annotations

import pytest

from orrry.budget import BudgetExceededError, BudgetTracker
from orrry.config import BudgetConfig
from orrry.models import UsageSummary


def test_budget_tracker_enforces_tool_cost_fix_hypothesis_and_time_limits() -> None:
    now = {"t": 100.0}
    updates: list[UsageSummary] = []
    tracker = BudgetTracker(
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
