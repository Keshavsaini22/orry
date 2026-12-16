"""Unit tests for trusted configuration, profile loading, and secret redaction."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from orrry.config import (
    ConfigError,
    load_engine_config,
    load_env_file,
    load_repository_profile,
)
from orrry.security import redact_secrets

PINNED_IMAGE = (
    "registry.example.com/runtime/node@sha256:"
    "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
)


def _valid_profile_dict(repository_id: str = "sample-service") -> dict[str, object]:
    return {
        "schema_version": 1,
        "repository_id": repository_id,
        "remote": "https://gitlab.example.com/team/sample-service.git",
        "base_branch": "develop",
        "runtime_image": PINNED_IMAGE,
        "setup": [["npm", "ci"]],
        "checks": [
            {"name": "unit", "argv": ["npm", "test"], "required": True},
        ],
        "skills": ["common/testing"],
        "allowed_write_paths": ["src", "tests"],
        "secret_refs": ["TEST_DB_PASSWORD"],
    }


def test_load_engine_config_defaults_and_env_overrides(tmp_path: Path) -> None:
    cfg_file = tmp_path / "engine.yaml"
    cfg_file.write_text(
        yaml.safe_dump({"log_level": "DEBUG", "budgets": {"max_fix_attempts": 2}}),
        encoding="utf-8",
    )
    cfg = load_engine_config(
        cfg_file,
        environ={
            "ORRRY_PROFILES_DIR": str(tmp_path / "profiles"),
            "ORRRY_DATABASE_DSN": "postgresql://user:supersecret@localhost:5432/orrry",
        },
    )
    assert cfg.log_level == "DEBUG"
    assert cfg.budgets.max_fix_attempts == 2
    assert cfg.profiles_dir == tmp_path / "profiles"
    assert cfg.model.provider is None
    assert "postgresql://user:supersecret@localhost:5432/orrry" in cfg.collect_secret_values(
        {"ORRRY_DATABASE_DSN": "postgresql://user:supersecret@localhost:5432/orrry"}
    )


def test_load_repository_profile_valid_and_hashed(tmp_path: Path) -> None:
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    profile_path = profiles_dir / "sample-service.yaml"
    profile_path.write_text(yaml.safe_dump(_valid_profile_dict()), encoding="utf-8")

    profile, profile_hash = load_repository_profile(profiles_dir, "sample-service")
    assert profile.repository_id == "sample-service"
    assert len(profile_hash) == 64
    assert profile_hash == profile.canonical_hash()


def test_load_repository_profile_rejects_traversal_and_symlinks(tmp_path: Path) -> None:
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    outside = tmp_path / "outside.yaml"
    outside.write_text(yaml.safe_dump(_valid_profile_dict("evil")), encoding="utf-8")
    (profiles_dir / "evil.yaml").symlink_to(outside)

    with pytest.raises(ConfigError):
        load_repository_profile(profiles_dir, "../outside")

    with pytest.raises(ConfigError, match="symlink"):
        load_repository_profile(profiles_dir, "evil")


def test_load_repository_profile_rejects_unpinned_image_and_embedded_creds(tmp_path: Path) -> None:
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()

    unpinned = _valid_profile_dict()
    unpinned["runtime_image"] = "node:20-alpine"
    (profiles_dir / "sample-service.yaml").write_text(yaml.safe_dump(unpinned), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_repository_profile(profiles_dir, "sample-service")

    embedded_cred = _valid_profile_dict()
    embedded_cred["remote"] = "https://oauth2:secret-token@gitlab.example.com/team/repo.git"
    (profiles_dir / "sample-service.yaml").write_text(
        yaml.safe_dump(embedded_cred), encoding="utf-8"
    )
    with pytest.raises(ConfigError):
        load_repository_profile(profiles_dir, "sample-service")


def test_load_repository_profile_rejects_mismatched_id(tmp_path: Path) -> None:
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "expected-id.yaml").write_text(
        yaml.safe_dump(_valid_profile_dict("other-id")), encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="does not match"):
        load_repository_profile(profiles_dir, "expected-id")


def test_redact_secrets_scrubs_explicit_and_pattern_credentials() -> None:
    raw = (
        "Connecting to postgresql://orrry:myPass123@db:5432/app "
        "with Authorization: Bearer abcdef1234567890 and custom=myCustomSecretValue"
    )
    scrubbed = redact_secrets(raw, extra_secrets=["myCustomSecretValue"])
    assert "myPass123" not in scrubbed
    assert "abcdef1234567890" not in scrubbed
    assert "myCustomSecretValue" not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_load_env_file_and_model_env_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n"
        'ORRRY_MODEL_PROVIDER="google_genai"\n'
        "ORRRY_MODEL_NAME=gemini-2.5-flash\n"
        "ORRRY_MODEL_API_KEY_ENV_VAR=GEMINI_API_KEY\n"
        "GEMINI_API_KEY=\n",
        encoding="utf-8",
    )
    for var in (
        "ORRRY_MODEL_PROVIDER",
        "ORRRY_MODEL_NAME",
        "ORRRY_MODEL_API_KEY_ENV_VAR",
        "GEMINI_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("ORRRY_MODEL_NAME", "already-set-in-shell")
    loaded = load_env_file(env_file)
    assert loaded["ORRRY_MODEL_PROVIDER"] == "google_genai"
    assert "GEMINI_API_KEY" not in loaded  # blank values are not injected

    cfg = load_engine_config()
    assert cfg.model.provider == "google_genai"
    assert cfg.model.model_name == "already-set-in-shell"
    assert cfg.model.api_key_env_var == "GEMINI_API_KEY"
