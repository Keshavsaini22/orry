"""Repository profile schemas, verification command allowlists, and YAML loader."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yaml
from pydantic import Field, field_validator, model_validator

from orrry.config.engine import ENV_VAR_NAME_RE, ConfigError
from orrry.domain.validation import (
    SHA256_HEX_RE,
    SafeIdentifier,
    StrictModel,
    canonical_json_sha256,
    validate_relative_path,
    validate_safe_identifier,
)

PINNED_IMAGE_DIGEST_RE = re.compile(r"^.+@sha256:[0-9a-f]{64}$")
BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(:[0-9]{1,5})?$")
BLOCKED_COMPOSE_ENV_KEYS = frozenset(
    {
        "ORRRY_DATABASE_DSN",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "DOCKER_HOST",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "GITHUB_TOKEN",
        "GITLAB_TOKEN",
        "GIT_ASKPASS",
    }
)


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

    @model_validator(mode="after")
    def _reject_unrestricted_setup_egress(self) -> NetworkPolicy:
        if self.allow_egress_in_setup and not self.allowed_setup_hosts:
            raise ValueError(
                "allow_egress_in_setup=True requires explicit allowed_setup_hosts; "
                "unrestricted setup egress is disallowed"
            )
        return self


class ComposeReadinessCheck(StrictModel):
    """Bounded readiness probe executed inside a Compose service before verification."""

    service: SafeIdentifier
    command: list[str] | None = Field(default=None, min_length=1, max_length=64)
    use_compose_healthcheck: bool = False
    timeout_seconds: int = Field(default=60, ge=2, le=600)
    interval_seconds: float = Field(default=1.0, gt=0.1, le=30.0)

    @field_validator("service")
    @classmethod
    def _check_service(cls, value: str) -> str:
        return validate_safe_identifier(value, "compose.readiness.service")

    @field_validator("command")
    @classmethod
    def _check_command(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return _validate_argv(value, "compose.readiness.command")

    @model_validator(mode="after")
    def _check_probe_mode(self) -> ComposeReadinessCheck:
        if self.command is None and not self.use_compose_healthcheck:
            raise ValueError(
                "ComposeReadinessCheck requires either command argv or use_compose_healthcheck=True"
            )
        return self


class ComposeProfileConfig(StrictModel):
    """Trusted Docker Compose sandbox configuration extending RepositoryProfile."""

    compose_file: str = Field(min_length=1, max_length=256)
    application_service: SafeIdentifier
    env_template: str | None = Field(default=None, min_length=1, max_length=256)
    env_overrides: dict[str, str] = Field(default_factory=dict, max_length=64)
    workspace_mount_env_var: str = Field(default="ORRRY_WORKSPACE_DIR", min_length=1, max_length=64)
    workspace_workdir: str = Field(default="/workspace", min_length=1, max_length=256)
    setup_commands: list[list[str]] = Field(default_factory=list, max_length=32)
    migration_commands: list[list[str]] = Field(default_factory=list, max_length=32)
    seed_commands: list[list[str]] = Field(default_factory=list, max_length=32)
    start_service_commands: list[list[str]] = Field(default_factory=list, max_length=16)
    readiness_checks: list[ComposeReadinessCheck] = Field(default_factory=list, max_length=16)
    read_only_paths: list[str] = Field(default_factory=list, max_length=64)
    compose_file_sha256: str | None = None
    env_template_sha256: str | None = None

    @field_validator("compose_file")
    @classmethod
    def _check_compose_file(cls, value: str) -> str:
        return validate_relative_path(value, "compose.compose_file")

    @field_validator("application_service")
    @classmethod
    def _check_app_service(cls, value: str) -> str:
        return validate_safe_identifier(value, "compose.application_service")

    @field_validator("env_template")
    @classmethod
    def _check_env_template(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_relative_path(value, "compose.env_template")

    @field_validator("workspace_mount_env_var")
    @classmethod
    def _check_ws_env_var(cls, value: str) -> str:
        if not ENV_VAR_NAME_RE.match(value):
            raise ValueError(f"Invalid env var name for workspace_mount_env_var: {value!r}")
        return value

    @field_validator("workspace_workdir")
    @classmethod
    def _check_workdir(cls, value: str) -> str:
        if not value.startswith("/") or any(c.isspace() for c in value) or "\x00" in value:
            raise ValueError(f"workspace_workdir must be an absolute POSIX path: {value!r}")
        return value

    @field_validator("env_overrides")
    @classmethod
    def _check_env_overrides(cls, mapping: dict[str, str]) -> dict[str, str]:
        for key, val in mapping.items():
            if not ENV_VAR_NAME_RE.match(key):
                raise ValueError(f"Invalid compose env_override key: {key!r}")
            if key in BLOCKED_COMPOSE_ENV_KEYS:
                raise ValueError(f"Env key {key!r} is prohibited in compose env_overrides")
            if "\n" in val or "\r" in val or "\x00" in val or "${" in val:
                raise ValueError(
                    f"Unsafe control sequence or interpolation in env_override {key!r}"
                )
        return mapping

    @field_validator(
        "setup_commands",
        "migration_commands",
        "seed_commands",
        "start_service_commands",
    )
    @classmethod
    def _check_compose_commands(cls, commands: list[list[str]]) -> list[list[str]]:
        return [_validate_argv(cmd, "compose") for cmd in commands]

    @field_validator("read_only_paths")
    @classmethod
    def _check_ro_paths(cls, paths: list[str]) -> list[str]:
        return [validate_relative_path(p, "compose.read_only_path") for p in paths]

    @field_validator("compose_file_sha256", "env_template_sha256")
    @classmethod
    def _check_sha256(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not SHA256_HEX_RE.match(value):
            raise ValueError(f"Expected 64-char hex SHA-256 digest, got {value!r}")
        return value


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
    sandbox_mode: Literal["docker", "compose"] = "docker"
    compose: ComposeProfileConfig | None = None

    @model_validator(mode="after")
    def _check_sandbox_mode_compose(self) -> RepositoryProfile:
        if self.sandbox_mode == "compose" and self.compose is None:
            raise ValueError("compose configuration is required when sandbox_mode='compose'")
        if self.sandbox_mode == "docker" and self.compose is not None:
            raise ValueError("compose configuration is only allowed when sandbox_mode='compose'")
        return self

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
        """Return deterministic SHA-256 hash preserving Phase 1 hashes for docker mode."""
        data = self.model_dump(mode="json")
        if self.sandbox_mode == "docker" and self.compose is None:
            data.pop("sandbox_mode", None)
            data.pop("compose", None)
        return canonical_json_sha256(data)


def _read_and_hash_profile_asset(root: Path, rel_path: str, label: str) -> str:
    validate_relative_path(rel_path, label)
    asset = root / rel_path
    cur = root
    for part in Path(rel_path).parts:
        cur = cur / part
        if cur.is_symlink():
            raise ConfigError(f"{label} must not traverse symlinks: {rel_path}")
    resolved = asset.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ConfigError(f"{label} escaped profiles directory: {rel_path}") from exc
    if not resolved.is_file():
        raise ConfigError(f"{label} is not a regular file: {resolved}")
    data = resolved.read_bytes()
    if len(data) > 1024 * 1024:
        raise ConfigError(f"{label} exceeds 1 MiB size limit: {rel_path}")
    return hashlib.sha256(data).hexdigest()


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

    if profile.sandbox_mode == "compose" and profile.compose is not None:
        compose_updates: dict[str, str] = {}
        cf_candidate = root / profile.compose.compose_file
        if cf_candidate.exists() or cf_candidate.is_symlink():
            cf_sha = _read_and_hash_profile_asset(
                root, profile.compose.compose_file, "compose.compose_file"
            )
            if (
                profile.compose.compose_file_sha256 is not None
                and profile.compose.compose_file_sha256 != cf_sha
            ):
                raise ConfigError("compose_file SHA-256 does not match profile compose_file_sha256")
            compose_updates["compose_file_sha256"] = cf_sha
        if profile.compose.env_template is not None:
            env_candidate = root / profile.compose.env_template
            if env_candidate.exists() or env_candidate.is_symlink():
                env_sha = _read_and_hash_profile_asset(
                    root, profile.compose.env_template, "compose.env_template"
                )
                if (
                    profile.compose.env_template_sha256 is not None
                    and profile.compose.env_template_sha256 != env_sha
                ):
                    raise ConfigError(
                        "env_template SHA-256 does not match profile env_template_sha256"
                    )
                compose_updates["env_template_sha256"] = env_sha
        if compose_updates:
            profile = profile.model_copy(
                update={"compose": profile.compose.model_copy(update=compose_updates)}
            )

    return profile, profile.canonical_hash()
