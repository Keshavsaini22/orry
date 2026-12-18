"""Unit tests for provider-independent chat model resolution (including google_genai)."""

from __future__ import annotations

import pytest
from langchain_google_genai import ChatGoogleGenerativeAI

from orrry.ai import InvestigationOutput, create_or_get_chat_model, create_structured_agent
from orrry.config import ConfigError, ModelConfig


def test_resolve_chat_model_google_genai_uses_api_key_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-12345")
    cfg = ModelConfig(
        provider="google_genai",
        model_name="gemini-2.5-flash",
        temperature=0.0,
        max_tokens=2048,
        timeout_seconds=60,
        max_retries=3,
        api_key_env_var="GEMINI_API_KEY",
    )

    model = create_or_get_chat_model(cfg)
    assert isinstance(model, ChatGoogleGenerativeAI)
    assert model.model == "gemini-2.5-flash"
    assert model.max_output_tokens == 2048
    assert getattr(model, "max_retries", 0) == 0

    agent = create_structured_agent(
        name="investigation_agent",
        model=model,
        tools=[],
        system_prompt="Investigate carefully.",
        response_format=InvestigationOutput,
    )
    assert agent is not None


def test_resolve_chat_model_fails_closed_when_env_var_or_model_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    with pytest.raises(ConfigError, match="not configured"):
        create_or_get_chat_model(ModelConfig())

    with pytest.raises(ConfigError, match="GEMINI_API_KEY"):
        create_or_get_chat_model(
            ModelConfig(
                provider="google_genai",
                model_name="gemini-2.5-flash",
                api_key_env_var="GEMINI_API_KEY",
            )
        )
