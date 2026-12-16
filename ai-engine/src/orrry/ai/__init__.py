"""AI model factory, approved skills loader, prompts, and guarded tools."""

from orrry.ai.model_factory import (
    ImplementationOutput,
    InvestigationHypothesis,
    InvestigationOutput,
    create_or_get_chat_model,
    create_structured_agent,
    load_prompt_template,
)
from orrry.ai.skill_loader import (
    DEFAULT_MAX_SKILL_BYTES,
    LoadedSkill,
    SkillError,
    load_approved_skills,
)

__all__ = [
    "DEFAULT_MAX_SKILL_BYTES",
    "ImplementationOutput",
    "InvestigationHypothesis",
    "InvestigationOutput",
    "LoadedSkill",
    "SkillError",
    "create_or_get_chat_model",
    "create_structured_agent",
    "load_approved_skills",
    "load_prompt_template",
]
