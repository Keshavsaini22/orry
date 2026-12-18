"""Shared LangChain model/agent factory and Investigation/Implementation output schemas."""

from __future__ import annotations

import contextlib
import os
import random
import re
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal

from langchain.agents import create_agent
from langchain.chat_models import init_chat_model
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatResult
from langchain_core.runnables import RunnableBinding
from langchain_core.tools import BaseTool
from pydantic import Field, field_validator

from orrry.config.engine import ConfigError, ModelConfig
from orrry.domain.validation import StrictModel
from orrry.security.budget_guard import BudgetExceededError, RunBudgetEnforcer
from orrry.storage.errors import OwnershipLostError

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


class InvestigationHypothesis(StrictModel):
    """Single root-cause hypothesis tracked with supporting and missing evidence."""

    description: str
    supporting_evidence: list[str] = Field(default_factory=list)
    missing_or_contradicting: list[str] = Field(default_factory=list)
    confidence: Literal["LOW", "MEDIUM", "HIGH"]
    validation_experiment: str
    status: Literal["OPEN", "SUPPORTED", "REJECTED", "INCONCLUSIVE"]

    @field_validator("description", "validation_experiment")
    @classmethod
    def _check_text(cls, value: str) -> str:
        if not value or not value.strip() or len(value) > 2000:
            raise ValueError("must be 1..2000 non-blank characters")
        return value


class InvestigationOutput(StrictModel):
    """Structured output returned by the Investigation agent."""

    summary: str
    confirmed_facts: list[str] = Field(default_factory=list)
    hypotheses: list[InvestigationHypothesis] = Field(default_factory=list)
    root_cause: str | None = None
    reproduction_test_path: str | None = None
    missing_information: list[str] = Field(default_factory=list)
    recommended_next_steps: list[str] = Field(default_factory=list)

    @field_validator("summary")
    @classmethod
    def _check_summary(cls, value: str) -> str:
        if not value or not value.strip() or len(value) > 4000:
            raise ValueError("summary must be 1..4000 non-blank characters")
        return value

    @field_validator("hypotheses")
    @classmethod
    def _check_hypotheses_len(
        cls, value: list[InvestigationHypothesis]
    ) -> list[InvestigationHypothesis]:
        if len(value) > 20:
            raise ValueError("hypotheses must have <= 20 items")
        return value


class ImplementationOutput(StrictModel):
    """Structured output returned by the Implementation agent."""

    plan_summary: str
    change_summary: str
    modified_files: list[str] = Field(default_factory=list)
    tests_added_or_updated: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)

    @field_validator("plan_summary", "change_summary")
    @classmethod
    def _check_summaries(cls, value: str) -> str:
        if not value or not value.strip() or len(value) > 4000:
            raise ValueError("must be 1..4000 non-blank characters")
        return value


def load_prompt_template(name: str) -> str:
    """Load a versioned role prompt template from src/orrry/ai/prompts/."""
    path = PROMPTS_DIR / f"{name}.md"
    if not path.is_file():
        raise ConfigError(f"Prompt template not found: {path}")
    return path.read_text(encoding="utf-8")


def create_or_get_chat_model(
    model_config: ModelConfig,
    *,
    injected_model: BaseChatModel | None = None,
) -> BaseChatModel:
    """Return injected test/runtime model or initialize configured LangChain chat model."""
    if injected_model is not None:
        return injected_model

    if not model_config.provider or not model_config.model_name:
        raise ConfigError(
            "LLM model is not configured (set model.provider and model.model_name, "
            "or inject a BaseChatModel instance)"
        )

    kwargs: dict[str, Any] = {
        "model": model_config.model_name,
        "model_provider": model_config.provider,
        "max_tokens": model_config.max_tokens,
        "timeout": model_config.timeout_seconds,
        # Keep provider SDK retries disabled so every outbound attempt passes app-level
        # BudgetRetryingChatModel reservations, deadline, and ownership checks.
        "max_retries": 0,
    }
    if model_config.temperature is not None:
        kwargs["temperature"] = model_config.temperature
    if model_config.api_key_env_var is not None:
        api_key = os.environ.get(model_config.api_key_env_var, "")
        if not api_key:
            raise ConfigError(
                f"Configured model API key env var {model_config.api_key_env_var!r} is not set"
            )
        kwargs["api_key"] = api_key
    return init_chat_model(**kwargs)


def _extract_response_tokens(response: Any) -> tuple[int, int]:
    in_tok = 0
    out_tok = 0
    for gen_list in getattr(response, "generations", ()) or ():
        for gen in gen_list:
            msg = getattr(gen, "message", None)
            usage = getattr(msg, "usage_metadata", None)
            if isinstance(usage, dict):
                in_tok += int(usage.get("input_tokens") or 0)
                out_tok += int(usage.get("output_tokens") or 0)
    if in_tok == 0 and out_tok == 0:
        llm_out = getattr(response, "llm_output", None)
        if isinstance(llm_out, dict):
            tok_usage = llm_out.get("token_usage") or llm_out.get("usage_metadata")
            if isinstance(tok_usage, dict):
                in_tok += int(tok_usage.get("input_tokens") or tok_usage.get("prompt_tokens") or 0)
                out_tok += int(
                    tok_usage.get("output_tokens") or tok_usage.get("completion_tokens") or 0
                )
    return in_tok, out_tok


def _estimate_messages_input_tokens(messages: list[list[Any]]) -> int:
    total_chars = 0
    for batch in messages:
        for msg in batch:
            content = getattr(msg, "content", msg)
            if isinstance(content, str):
                total_chars += len(content)
            else:
                total_chars += len(str(content))
            additional = getattr(msg, "additional_kwargs", None)
            if isinstance(additional, dict) and additional:
                total_chars += len(str(additional))
    # Conservative ~3 chars/token plus tool/system schema overhead.
    return max(4096, (total_chars // 3) + 1024)


class BudgetModelCallbackHandler(BaseCallbackHandler):
    """Per-request model boundary callback enforcing conservative budget/ownership checks."""

    raise_error: bool = True

    def __init__(
        self,
        *,
        budget: RunBudgetEnforcer,
        model_config: ModelConfig,
        ownership_check: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__()
        self._budget = budget
        self._model_config = model_config
        self._ownership_check = ownership_check
        self._lock = threading.Lock()
        self._inflight: dict[str, float | None] = {}

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[Any]],
        *,
        run_id: Any,
        **kwargs: Any,
    ) -> Any:
        if self._ownership_check is not None and not self._ownership_check():
            raise OwnershipLostError("Run ownership or lease lost before outbound model request")
        est_input = _estimate_messages_input_tokens(messages)
        reserved = self._model_config.conservative_request_reservation_usd(
            estimated_input_tokens=est_input
        )
        self._budget.reserve_model_call(estimated_cost_usd=reserved)
        with self._lock:
            self._inflight[str(run_id)] = reserved

    def on_llm_end(self, response: Any, *, run_id: Any, **kwargs: Any) -> Any:
        with self._lock:
            reserved = self._inflight.pop(str(run_id), None)
        in_tok, out_tok = _extract_response_tokens(response)
        # Preserve conservative reservation when provider omits usage metadata (0, 0).
        actual_cost = (
            self._model_config.compute_cost_usd(in_tok, out_tok)
            if (in_tok > 0 or out_tok > 0)
            else None
        )
        self._budget.reconcile_model_usage(
            input_tokens=in_tok,
            output_tokens=out_tok,
            reserved_cost_usd=reserved,
            actual_cost_usd=actual_cost,
        )

    def on_llm_error(self, error: BaseException, *, run_id: Any, **kwargs: Any) -> Any:
        # Deliberately do NOT refund conservative reservation after a failed/aborted model request.
        with self._lock:
            self._inflight.pop(str(run_id), None)


_TRANSIENT_HTTP_CODES = frozenset({429, 503})
_NON_TRANSIENT_HTTP_CODES = frozenset({400, 401, 403, 404, 422})
_PERMANENT_QUOTA_MARKERS = (
    "insufficient_quota",
    "quota exceeded for",
    "free_tier_quota_exceeded",
    "billing",
    "daily limit",
    "requests per day",
    "limit: 0",
    "api_key_invalid",
    "unauthenticated",
    "permission_denied",
)
_RETRY_AFTER_RE = re.compile(r"retry[-_ ]?(?:after|in)[:=\s]+([0-9]+(?:\.[0-9]+)?)\s*s?", re.I)


def classify_transient_model_error(exc: BaseException) -> tuple[bool, float | None]:
    """Return `(is_transient_429_503, retry_after_seconds)` strictly rejecting permanent errors."""
    if isinstance(
        exc,
        (
            BudgetExceededError,
            OwnershipLostError,
            ConfigError,
            KeyboardInterrupt,
            SystemExit,
        ),
    ):
        return False, None

    text = str(exc)
    lowered = text.lower()
    if any(marker in lowered for marker in _PERMANENT_QUOTA_MARKERS):
        return False, None

    status_code: int | None = None
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            status_code = val
            break
    if status_code is None:
        resp = getattr(exc, "response", None)
        if resp is not None and isinstance(getattr(resp, "status_code", None), int):
            status_code = int(resp.status_code)

    retry_after: float | None = None
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) if resp is not None else getattr(exc, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        raw_ra = headers.get("retry-after") or headers.get("Retry-After")
        if raw_ra is not None:
            try:
                retry_after = max(0.0, float(str(raw_ra).strip()))
            except ValueError:
                retry_after = None
    if retry_after is None:
        m_ra = _RETRY_AFTER_RE.search(text)
        if m_ra:
            try:
                retry_after = max(0.0, float(m_ra.group(1)))
            except ValueError:
                retry_after = None

    if status_code in _NON_TRANSIENT_HTTP_CODES:
        return False, None
    if status_code in _TRANSIENT_HTTP_CODES:
        return True, retry_after
    if re.search(r"\b(429|503)\b", text) or (
        "unavailable" in lowered and ("high demand" in lowered or "temporarily" in lowered)
    ):
        return True, retry_after
    return False, None


class BudgetRetryingChatModel(BaseChatModel):
    """Per-request retrying chat model preserving reservations and interruptible waits."""

    inner: BaseChatModel
    budget: RunBudgetEnforcer
    runtime_model_config: ModelConfig
    ownership_check: Any = None
    max_transient_retries: int = 2
    initial_backoff_seconds: float = 2.0
    sleep_fn: Any = time.sleep
    jitter_fn: Any = None

    def model_post_init(self, __context: Any) -> None:
        if getattr(self.inner, "max_retries", 0):
            with contextlib.suppress(Exception):
                self.inner = self.inner.model_copy(update={"max_retries": 0})
        if self.profile is None:
            self.profile = getattr(self.inner, "profile", None)

    @property
    def _llm_type(self) -> str:
        return self.inner._llm_type

    @property
    def model_name(self) -> str | None:
        return (
            getattr(self.inner, "model_name", None)
            or getattr(self.inner, "model", None)
            or getattr(self.inner, "model_id", None)
        )

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> Any:
        bound_inner = self.inner.bind_tools(tools, **kwargs)
        if bound_inner is self.inner:
            return self
        if isinstance(bound_inner, RunnableBinding):
            return self.bind(**bound_inner.kwargs)
        return bound_inner

    def _check_ownership(self) -> None:
        if self.ownership_check is not None and not self.ownership_check():
            raise OwnershipLostError("Run ownership or cancellation halted model execution")

    def _interruptible_wait(self, total_seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, total_seconds)
        while True:
            self._check_ownership()
            self.budget.check_time_budget()
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return
            self.sleep_fn(min(0.1, remaining))

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        attempt = 0
        while True:
            try:
                return self.inner._generate(
                    messages,
                    stop=stop,
                    run_manager=run_manager,
                    **kwargs,
                )
            except BaseException as exc:
                transient, retry_after = classify_transient_model_error(exc)
                if not transient or attempt >= self.max_transient_retries:
                    raise

                self._check_ownership()
                self.budget.check_time_budget()
                snap = self.budget.snapshot()
                max_seconds = float(self.budget.limits.max_active_minutes * 60)
                remaining_exec = max(0.0, max_seconds - snap.active_seconds)

                base_delay = self.initial_backoff_seconds * (2**attempt)
                jitter = (
                    float(self.jitter_fn(base_delay))
                    if self.jitter_fn is not None
                    else random.uniform(0.0, 0.5 * base_delay)
                )
                wait_seconds = max(retry_after or 0.0, base_delay + jitter)
                if remaining_exec <= 0.2 or (
                    retry_after is not None and retry_after > remaining_exec
                ):
                    raise

                self._interruptible_wait(min(wait_seconds, max(0.0, remaining_exec - 0.1)))

                self._check_ownership()
                self.budget.check_time_budget()
                est_input = _estimate_messages_input_tokens([messages])
                est_cost = self.runtime_model_config.conservative_request_reservation_usd(
                    estimated_input_tokens=est_input
                )
                self.budget.reserve_model_call(estimated_cost_usd=est_cost)
                attempt += 1


def wrap_model_with_retry(
    model: BaseChatModel,
    *,
    model_config: ModelConfig,
    budget: RunBudgetEnforcer,
    ownership_check: Callable[[], bool] | None = None,
    max_retries: int = 2,
    initial_backoff_seconds: float = 2.0,
) -> BudgetRetryingChatModel:
    """Wrap a BaseChatModel with per-request transient retry and budget/ownership fencing."""
    if isinstance(model, BudgetRetryingChatModel):
        return model
    return BudgetRetryingChatModel(
        inner=model,
        budget=budget,
        runtime_model_config=model_config,
        ownership_check=ownership_check,
        max_transient_retries=max_retries,
        initial_backoff_seconds=initial_backoff_seconds,
    )


def create_structured_agent(
    *,
    name: str,
    model: BaseChatModel,
    tools: Sequence[BaseTool],
    system_prompt: str,
    response_format: type[Any],
) -> Any:
    """Create a role-scoped LangChain agent using the shared create_agent factory."""
    return create_agent(
        model=model,
        tools=list(tools),
        system_prompt=system_prompt,
        response_format=response_format,
        name=name,
    )
