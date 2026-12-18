"""AI model factory, approved skills loader, prompts, and guarded tools."""

from orrry.ai.model_factory import (
    BudgetModelCallbackHandler,
    BudgetRetryingChatModel,
    ImplementationOutput,
    InvestigationHypothesis,
    InvestigationOutput,
    classify_transient_model_error,
    create_or_get_chat_model,
    create_structured_agent,
    load_prompt_template,
    wrap_model_with_retry,
)
from orrry.ai.skill_loader import (
    DEFAULT_MAX_SKILL_BYTES,
    LoadedSkill,
    SkillError,
    load_approved_skills,
)

__all__ = [
    "BudgetModelCallbackHandler",
    "BudgetRetryingChatModel",
    "DEFAULT_MAX_SKILL_BYTES",
    "ImplementationOutput",
    "InvestigationHypothesis",
    "InvestigationOutput",
    "LoadedSkill",
    "SkillError",
    "classify_transient_model_error",
    "create_or_get_chat_model",
    "create_structured_agent",
    "load_approved_skills",
    "load_prompt_template",
    "wrap_model_with_retry",
]
