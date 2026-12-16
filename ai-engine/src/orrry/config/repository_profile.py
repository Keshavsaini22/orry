"""Repository profile schemas, verification command allowlists, and YAML loader."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yaml
from pydantic import Field, field_validator

from orrry.config.engine import ENV_VAR_NAME_RE, ConfigError
from orrry.domain.validation import (
    SafeIdentifier,
    StrictModel,
    canonical_json_sha256,
    validate_relative_path,
    validate_safe_identifier,
)

PINNED_IMAGE_DIGEST_RE = re.compile(r"^.+@sha256:[0-9a-f]{64}$")
BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(:[0-9]{1,5})?$")


def _validate_argv(argv: list[str], label: str) -> list[str]:
    if not argv:
        raise ValueError(f"{label} command argv must not be empty")
    for part in argv:
        if not part or "\x00" in part:
            raise ValueError(f"{label} argv contains empty or invalid argument")
    return argv


class CheckConfig(StrictModel):
    """Trusted verification command declared in a repository profile."""

    name: SafeIdentifier
    argv: list[str] = Field(min_length=1, max_length=64)
    required: bool = True
    timeout_seconds: int = Field(default=300, ge=1, le=3600)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return validate_safe_identifier(value, "check.name")

    @field_validator("argv")
    @classmethod
    def _check_argv(cls, value: list[str]) -> list[str]:
        return _validate_argv(value, "check")


class ResourceLimits(StrictModel):
    """Execution container limits enforced by the sandbox runner."""

    cpu_cores: float = Field(default=2.0, gt=0.0, le=16.0)
    memory_mb: int = Field(default=4096, ge=256, le=65536)
    disk_mb: int = Field(default=4096, ge=256, le=131072)
    pids_limit: int = Field(default=256, ge=32, le=4096)
    default_command_timeout_seconds: int = Field(default=300, ge=1, le=3600)


class NetworkPolicy(StrictModel):
    """Sandbox egress controls."""

    allow_egress_in_setup: bool = False
    allowed_setup_hosts: list[str] = Field(default_factory=list, max_length=50)
    allow_egress_in_runtime: Literal[False] = False

    @field_validator("allowed_setup_hosts")
    @classmethod
    def _check_hosts(cls, hosts: list[str]) -> list[str]:
        for host in hosts:
            if not HOST_RE.match(host):
                raise ValueError(f"invalid setup host: {host!r}")
        return hosts


class RepositoryProfile(StrictModel):
    """Operator-owned, versioned profile for an authorized repository."""

    schema_version: Literal[1] = 1
    repository_id: SafeIdentifier
    remote: str = Field(min_length=1, max_length=512)
    base_branch: str = Field(min_length=1, max_length=128)
    runtime_image: str = Field(min_length=1, max_length=512)
    setup: list[list[str]] = Field(default_factory=list, max_length=32)
    fixture_reset: list[list[str]] = Field(default_factory=list, max_length=32)
    checks: list[CheckConfig] = Field(min_length=1, max_length=32)
    reproduction_runner: list[str] | None = Field(default=None, min_length=1, max_length=32)
    services: list[SafeIdentifier] = Field(default_factory=list, max_length=16)
    skills: list[str] = Field(default_factory=list, max_length=64)
    allowed_write_paths: list[str] = Field(default_factory=list, max_length=64)
    secret_refs: list[str] = Field(default_factory=list, max_length=32)
    limits: ResourceLimits = Field(default_factory=ResourceLimits)
    network: NetworkPolicy = Field(default_factory=NetworkPolicy)

    @field_validator("repository_id")
    @classmethod
    def _check_repo_id(cls, value: str) -> str:
        return validate_safe_identifier(value, "repository_id")

    @field_validator("remote")
    @classmethod
    def _check_remote(cls, value: str) -> str:
        if any(ch.isspace() for ch in value):
            raise ValueError("remote URL must not contain whitespace")
        parsed = urlparse(value)
        if parsed.scheme in ("https", "ssh"):
            if not parsed.netloc or not parsed.path:
                raise ValueError("remote URL must include host and path")
            if parsed.username or parsed.password:
                raise ValueError("remote URL must not embed credentials")
            return value
        if value.startswith("git@") and ":" in value:
            return value
        raise ValueError("remote must use https://, ssh://, or git@host:path format")

    @field_validator("base_branch")
    @classmethod
    def _check_base_branch(cls, value: str) -> str:
        if not BRANCH_NAME_RE.match(value) or ".." in value or value.endswith("/"):
            raise ValueError(f"invalid base_branch: {value!r}")
        return value

    @field_validator("runtime_image")
    @classmethod
    def _check_runtime_image(cls, value: str) -> str:
        if not PINNED_IMAGE_DIGEST_RE.match(value) or any(ch.isspace() for ch in value):
            raise ValueError("runtime_image must include a pinned @sha256:<64-hex> digest")
        return value

    @field_validator("setup", "fixture_reset")
    @classmethod
    def _check_command_lists(cls, commands: list[list[str]]) -> list[list[str]]:
        return [_validate_argv(cmd, "profile") for cmd in commands]

    @field_validator("reproduction_runner")
    @classmethod
    def _check_reproduction_runner(cls, cmd: list[str] | None) -> list[str] | None:
        if cmd is None:
            return None
        return _validate_argv(cmd, "reproduction_runner")

    @field_validator("services")
    @classmethod
    def _check_services(cls, services: list[str]) -> list[str]:
        return [validate_safe_identifier(svc, "service") for svc in services]

    @field_validator("skills")
    @classmethod
    def _check_skills(cls, skills: list[str]) -> list[str]:
        return [validate_relative_path(skill, "skill_id") for skill in skills]

    @field_validator("allowed_write_paths")
    @classmethod
    def _check_allowed_write_paths(cls, paths: list[str]) -> list[str]:
        return [validate_relative_path(path, "allowed_write_path") for path in paths]

    @field_validator("secret_refs")
    @classmethod
    def _check_secret_refs(cls, refs: list[str]) -> list[str]:
        for ref in refs:
            if not ENV_VAR_NAME_RE.match(ref):
                raise ValueError(f"secret_refs entry must be an env var name, got {ref!r}")
        return refs

    @field_validator("checks")
    @classmethod
    def _check_unique_check_names(cls, checks: list[CheckConfig]) -> list[CheckConfig]:
        names = [c.name for c in checks]
        if len(names) != len(set(names)):
            raise ValueError("check names in a repository profile must be unique")
        return checks

    def canonical_hash(self) -> str:
        """Return deterministic SHA-256 hash of this profile."""
        return canonical_json_sha256(self)


def load_repository_profile(
    profiles_dir: Path,
    repository_id: str,
) -> tuple[RepositoryProfile, str]:
    """Safely resolve, validate, and hash a trusted repository profile."""
    try:
        safe_id = validate_safe_identifier(repository_id, "repository_id")
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc

    root = profiles_dir.resolve()
    if not root.is_dir():
        raise ConfigError(f"Profiles directory does not exist: {profiles_dir}")

    candidate: Path | None = None
    for suffix in (".yaml", ".yml"):
        path = root / f"{safe_id}{suffix}"
        if path.exists() or path.is_symlink():
            candidate = path
            break

    if candidate is None:
        raise ConfigError(f"Repository profile not found for {safe_id!r} in {profiles_dir}")
    if candidate.is_symlink():
        raise ConfigError(f"Repository profile must not be a symlink: {candidate}")

    resolved_candidate = candidate.resolve()
    if resolved_candidate.parent != root:
        raise ConfigError(f"Repository profile escaped profiles directory: {candidate}")
    if not resolved_candidate.is_file():
        raise ConfigError(f"Repository profile is not a regular file: {candidate}")

    try:
        raw = yaml.safe_load(resolved_candidate.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Malformed YAML in repository profile {safe_id!r}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"Repository profile {safe_id!r} YAML root must be a mapping")

    try:
        profile = RepositoryProfile.model_validate(raw)
    except Exception as exc:
        raise ConfigError(f"Invalid repository profile {safe_id!r}: {exc}") from exc

    if profile.repository_id != safe_id:
        raise ConfigError(
            f"Profile repository_id {profile.repository_id!r} does not match requested {safe_id!r}"
        )

    return profile, profile.canonical_hash()
