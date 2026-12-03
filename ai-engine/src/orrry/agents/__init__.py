"""Role agents and shared LangChain factory."""

from orrry.agents.factory import (
    ImplementationOutput,
    InvestigationHypothesis,
    InvestigationOutput,
    build_role_agent,
    load_prompt,
    resolve_chat_model,
)

__all__ = [
    "ImplementationOutput",
    "InvestigationHypothesis",
    "InvestigationOutput",
    "build_role_agent",
    "load_prompt",
    "resolve_chat_model",
]
