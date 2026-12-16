"""Thread-safe persistent execution budget enforcement across run retries."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from orrry.config.engine import BudgetConfig
from orrry.domain.run_contracts import UsageSummary


class BudgetExceededError(RuntimeError):
    """Raised when a configured run budget limit is reached."""


class RunBudgetEnforcer:
    """Enforces pre-call reservations and cumulative limits across a run."""

    def __init__(
        self,
        limits: BudgetConfig,
        *,
        initial_usage: UsageSummary | None = None,
        on_update: Callable[[UsageSummary], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limits = limits
        self._usage = (
            UsageSummary() if initial_usage is None else initial_usage.model_copy(deep=True)
        )
        self._base_active_seconds = self._usage.active_seconds
        self._started_at = clock()
        self._clock = clock
        self._on_update = on_update
        self._lock = threading.RLock()

    @property
    def limits(self) -> BudgetConfig:
        return self._limits

    def snapshot(self) -> UsageSummary:
        """Return current cumulative usage including elapsed active time."""
        with self._lock:
            elapsed = max(0.0, self._clock() - self._started_at)
            return self._usage.model_copy(
                update={"active_seconds": round(self._base_active_seconds + elapsed, 3)}
            )

    def _emit_update(self) -> None:
        if self._on_update is not None:
            self._on_update(self.snapshot())

    def check_time_budget(self) -> None:
        """Raise BudgetExceededError if elapsed active time exceeds max_active_minutes."""
        snap = self.snapshot()
        max_seconds = self._limits.max_active_minutes * 60.0
        if snap.active_seconds > max_seconds:
            raise BudgetExceededError(
                "Active execution time budget exceeded "
                f"({snap.active_seconds:.1f}s > {max_seconds:.1f}s)"
            )

    def reserve_tool_call(self) -> int:
        """Reserve one tool call before execution; fail closed if budget exhausted."""
        with self._lock:
            self.check_time_budget()
            if self._usage.tool_calls >= self._limits.max_tool_calls:
                raise BudgetExceededError(
                    "Tool call budget exhausted "
                    f"({self._usage.tool_calls}/{self._limits.max_tool_calls})"
                )
            self._usage.tool_calls += 1
            self._emit_update()
            return self._usage.tool_calls

    def reserve_model_call(self, *, estimated_cost_usd: float = 0.0) -> int:
        """Reserve one model call before invocation."""
        with self._lock:
            self.check_time_budget()
            projected = self._usage.estimated_cost_usd + max(0.0, estimated_cost_usd)
            if projected > self._limits.max_estimated_cost_usd:
                raise BudgetExceededError(
                    "Estimated model cost budget exceeded "
                    f"(${projected:.4f} > ${self._limits.max_estimated_cost_usd:.2f})"
                )
            self._usage.model_calls += 1
            self._usage.estimated_cost_usd = projected
            self._emit_update()
            return self._usage.model_calls

    def record_model_usage(
        self,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        actual_cost_usd: float = 0.0,
    ) -> UsageSummary:
        """Record observed token usage after a model invocation."""
        with self._lock:
            self._usage.input_tokens += max(0, input_tokens)
            self._usage.output_tokens += max(0, output_tokens)
            self._usage.estimated_cost_usd += max(0.0, actual_cost_usd)
            self._emit_update()
            return self.snapshot()

    def reserve_fix_attempt(self) -> int:
        """Reserve one implementation fix attempt."""
        with self._lock:
            self.check_time_budget()
            if self._usage.fix_attempts >= self._limits.max_fix_attempts:
                raise BudgetExceededError(
                    "Fix attempt budget exhausted "
                    f"({self._usage.fix_attempts}/{self._limits.max_fix_attempts})"
                )
            self._usage.fix_attempts += 1
            self._emit_update()
            return self._usage.fix_attempts

    def record_hypotheses(self, count: int) -> None:
        """Track cumulative hypotheses evaluated against max_hypotheses."""
        with self._lock:
            self._usage.hypotheses_evaluated += max(0, count)
            self._emit_update()
            if self._usage.hypotheses_evaluated > self._limits.max_hypotheses:
                raise BudgetExceededError(
                    "Hypothesis budget exhausted "
                    f"({self._usage.hypotheses_evaluated}/{self._limits.max_hypotheses})"
                )
