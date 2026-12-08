"""Shared LangChain agent factory and Investigation structured output schemas."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from langchain.agents import create_agent
from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool
from pydantic import Field

from orrry.config import ConfigError, ModelConfig
from orrry.models import BoundedText, StrictModel

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"


class InvestigationHypothesis(StrictModel):
    """Single root-cause hypothesis tracked with supporting and missing evidence."""

    description: BoundedText
    supporting_evidence: list[BoundedText] = Field(default_factory=list, max_length=25)
    missing_or_contradicting: list[BoundedText] = Field(default_factory=list, max_length=25)
    confidence: Literal["LOW", "MEDIUM", "HIGH"]
    validation_experiment: BoundedText
    status: Literal["OPEN", "SUPPORTED", "REJECTED", "INCONCLUSIVE"]


class InvestigationOutput(StrictModel):
    """Structured output returned by the Investigation agent."""

    summary: str = Field(min_length=1, max_length=4000)
    confirmed_facts: list[BoundedText] = Field(default_factory=list, max_length=50)
    hypotheses: list[InvestigationHypothesis] = Field(default_factory=list, max_length=20)
    root_cause: str | None = Field(default=None, min_length=1, max_length=2000)
    reproduction_test_path: str | None = Field(default=None, min_length=1, max_length=512)
    missing_information: list[BoundedText] = Field(default_factory=list, max_length=25)
    recommended_next_steps: list[BoundedText] = Field(default_factory=list, max_length=25)


class ImplementationOutput(StrictModel):
    """Structured output returned by the Implementation agent."""

    plan_summary: str = Field(min_length=1, max_length=4000)
    change_summary: str = Field(min_length=1, max_length=4000)
    modified_files: list[str] = Field(default_factory=list, max_length=100)
    tests_added_or_updated: list[str] = Field(default_factory=list, max_length=50)
    risks: list[BoundedText] = Field(default_factory=list, max_length=50)
    assumptions: list[BoundedText] = Field(default_factory=list, max_length=50)


def load_prompt(name: str) -> str:
    """Load a versioned role prompt template from src/orrry/prompts/."""
    path = PROMPTS_DIR / f"{name}.md"
    if not path.is_file():
        raise ConfigError(f"Prompt template not found: {path}")
    return path.read_text(encoding="utf-8")


def resolve_chat_model(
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
        "temperature": model_config.temperature,
        "max_tokens": model_config.max_tokens,
        "timeout": model_config.timeout_seconds,
    }
    if model_config.api_key_env_var is not None:
        api_key = os.environ.get(model_config.api_key_env_var, "")
        if not api_key:
            raise ConfigError(
                f"Configured model API key env var {model_config.api_key_env_var!r} is not set"
            )
        kwargs["api_key"] = api_key
    return init_chat_model(**kwargs)


def build_role_agent(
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
