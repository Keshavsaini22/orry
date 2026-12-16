"""Approved Markdown skill loader with path, symlink, size, and hash checks."""

from __future__ import annotations

import hashlib
from pathlib import Path

from orrry.domain.validation import StrictModel, validate_relative_path

DEFAULT_MAX_SKILL_BYTES = 65536


class SkillError(RuntimeError):
    """Raised when an approved skill cannot be safely resolved or validated."""


class LoadedSkill(StrictModel):
    """Validated operator-approved Markdown skill with content digest."""

    skill_id: str
    relative_path: str
    sha256: str
    content: str


def _ensure_safe_skill_path(root: Path, rel_path: str) -> Path:
    if root.is_symlink():
        raise SkillError(f"Skills root must not be a symlink: {root}")
    current = root
    for segment in rel_path.split("/"):
        current = current / segment
        if current.is_symlink():
            raise SkillError(f"Skill path must not traverse a symlink: {current}")
    resolved = current.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise SkillError(f"Skill path escaped skills directory: {rel_path}")
    return resolved


def load_approved_skills(
    skills_dir: Path,
    skill_ids: list[str],
    *,
    max_bytes_per_skill: int = DEFAULT_MAX_SKILL_BYTES,
) -> tuple[list[LoadedSkill], dict[str, str]]:
    """Load profile-declared Markdown skills and return (skills, manifest_hashes)."""
    if not skill_ids:
        return [], {}

    root = skills_dir.resolve()
    if not root.is_dir():
        raise SkillError(f"Skills directory does not exist: {skills_dir}")

    loaded: list[LoadedSkill] = []
    manifest: dict[str, str] = {}

    for skill_id in skill_ids:
        safe_rel = validate_relative_path(skill_id, "skill_id")
        rel_with_ext = safe_rel if safe_rel.endswith(".md") else f"{safe_rel}.md"
        target = _ensure_safe_skill_path(root, rel_with_ext)

        if not target.is_file():
            raise SkillError(f"Approved skill not found: {rel_with_ext}")

        raw = target.read_bytes()
        if not raw.strip():
            raise SkillError(f"Approved skill is empty: {rel_with_ext}")
        if len(raw) > max_bytes_per_skill:
            raise SkillError(
                f"Approved skill {rel_with_ext!r} exceeds max size "
                f"({len(raw)} > {max_bytes_per_skill})"
            )

        digest = hashlib.sha256(raw).hexdigest()
        text = raw.decode("utf-8")
        loaded.append(
            LoadedSkill(
                skill_id=skill_id,
                relative_path=rel_with_ext,
                sha256=digest,
                content=text,
            )
        )
        manifest[skill_id] = digest

    return loaded, manifest
