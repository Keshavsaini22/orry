"""Unit tests for approved Markdown skill loading and security checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from orrry.skills import SkillError, load_approved_skills


def test_load_approved_skills_returns_content_and_hashes(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    (skills_dir / "common").mkdir(parents=True)
    (skills_dir / "common" / "testing.md").write_text("# Testing\nUse strict asserts.\n")

    loaded, manifest = load_approved_skills(skills_dir, ["common/testing"])
    assert len(loaded) == 1
    assert loaded[0].skill_id == "common/testing"
    assert len(loaded[0].sha256) == 64
    assert manifest == {"common/testing": loaded[0].sha256}


def test_load_approved_skills_rejects_symlinks_missing_empty_and_oversize(
    tmp_path: Path,
) -> None:
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("# Outside", encoding="utf-8")
    (skills_dir / "link.md").symlink_to(outside)

    with pytest.raises(SkillError, match="symlink"):
        load_approved_skills(skills_dir, ["link"])

    with pytest.raises(SkillError, match="not found"):
        load_approved_skills(skills_dir, ["missing"])

    (skills_dir / "empty.md").write_text("   \n", encoding="utf-8")
    with pytest.raises(SkillError, match="empty"):
        load_approved_skills(skills_dir, ["empty"])

    (skills_dir / "big.md").write_text("x" * 200, encoding="utf-8")
    with pytest.raises(SkillError, match="exceeds max size"):
        load_approved_skills(skills_dir, ["big"], max_bytes_per_skill=100)
