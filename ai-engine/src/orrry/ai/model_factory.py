"""Shared LangChain model/agent factory and Investigation/Implementation output schemas."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from langchain.agents import create_agent
from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool
from pydantic import Field, field_validator

from orrry.config.engine import ConfigError, ModelConfig
from orrry.domain.validation import StrictModel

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
