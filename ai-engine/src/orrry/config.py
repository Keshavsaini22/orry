"""Trusted configuration, repository profile loading, and secret redaction."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yaml
from pydantic import Field, field_validator

from orrry.models import (
    SafeIdentifier,
    StrictModel,
    canonical_json_sha256,
    validate_relative_path,
    validate_safe_identifier,
)

ENV_VAR_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
PINNED_IMAGE_DIGEST_RE = re.compile(r"^.+@sha256:[0-9a-f]{64}$")
BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(:[0-9]{1,5})?$")

# Conservative scrubbing patterns for accidental secret exposure in logs/reports.
_CREDENTIAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)([a-z][a-z0-9+.-]*://[^:/@\s]+:)([^@\s/]+)(@)"), r"\1[REDACTED]\3"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|token|secret|password|passwd|auth|dsn)"
            r"(\s*[=:]\s*['\"]?)([^\s'\",;]{4,})"
        ),
        r"\1\2[REDACTED]",
    ),
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
)


class ConfigError(ValueError):
    """Raised when configuration or repository profile validation fails."""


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


class ModelConfig(StrictModel):
    """Provider-independent LLM configuration (actual SDK binding deferred)."""

    provider: str | None = Field(default=None, min_length=1, max_length=64)
    model_name: str | None = Field(default=None, min_length=1, max_length=128)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int = Field(default=4096, ge=128, le=128000)
    timeout_seconds: int = Field(default=120, ge=5, le=900)
    api_key_env_var: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("api_key_env_var")
    @classmethod
    def _check_api_key_env_var(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not ENV_VAR_NAME_RE.match(value):
            raise ValueError(f"api_key_env_var must be an env var name, got {value!r}")
        return value


class BudgetConfig(StrictModel):
    """Provisional pilot budget limits (Phase 1 LLD §13)."""

    max_active_minutes: int = Field(default=60, ge=1, le=480)
    max_tool_calls: int = Field(default=150, ge=1, le=2000)
    max_fix_attempts: int = Field(default=3, ge=1, le=20)
    max_hypotheses: int = Field(default=10, ge=1, le=50)
    max_estimated_cost_usd: float = Field(default=5.0, gt=0.0, le=500.0)
    max_output_bytes: int = Field(default=65536, ge=1024, le=1048576)
    max_graph_recursion: int = Field(default=50, ge=5, le=500)


class EngineConfig(StrictModel):
    """Trusted operator configuration for the Orrry Phase 1 engine."""

    schema_version: Literal[1] = 1
    database_dsn_env_var: str = Field(default="ORRRY_DATABASE_DSN", min_length=1, max_length=64)
    artifacts_dir: Path = Path("var/artifacts")
    workspaces_dir: Path = Path("var/workspaces")
    profiles_dir: Path = Path("profiles")
    skills_dir: Path = Path("skills")
    migrations_dir: Path = Path("migrations")
    model: ModelConfig = Field(default_factory=ModelConfig)
    budgets: BudgetConfig = Field(default_factory=BudgetConfig)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["json", "text"] = "json"

    @field_validator("database_dsn_env_var")
    @classmethod
    def _check_dsn_env_var(cls, value: str) -> str:
        if not ENV_VAR_NAME_RE.match(value):
            raise ValueError(f"database_dsn_env_var must be an env var name, got {value!r}")
        return value

    def resolve_database_dsn(self, environ: Mapping[str, str] | None = None) -> str | None:
        """Resolve database DSN from environment at runtime without storing it in config."""
        env = os.environ if environ is None else environ
        value = env.get(self.database_dsn_env_var)
        return value if value else None

    def collect_secret_values(self, environ: Mapping[str, str] | None = None) -> list[str]:
        """Collect known secret values from referenced environment variables for redaction."""
        env = os.environ if environ is None else environ
        values: list[str] = []
        for var_name in (self.database_dsn_env_var, self.model.api_key_env_var):
            if var_name:
                val = env.get(var_name)
                if val:
                    values.append(val)
        return values


def load_env_file(env_path: Path, *, override: bool = False) -> dict[str, str]:
    """Parse KEY=VALUE lines from a .env file into os.environ (never fails if absent)."""
    if not env_path.is_file():
        return {}
    loaded: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if not key or not val:
            continue
        if override or key not in os.environ:
            os.environ[key] = val
            loaded[key] = val
    return loaded


def load_engine_config(
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> EngineConfig:
    """Load EngineConfig from optional YAML file and environment overrides."""
    env = os.environ if environ is None else environ
    data: dict[str, object] = {}

    if config_path is not None:
        resolved = config_path.resolve()
        if not resolved.is_file():
            raise ConfigError(f"Engine config file not found: {config_path}")
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ConfigError("Engine config YAML root must be a mapping")
        data.update(raw)

    env_overrides: dict[str, object] = {}
    if "ORRRY_ARTIFACTS_DIR" in env:
        env_overrides["artifacts_dir"] = env["ORRRY_ARTIFACTS_DIR"]
    if "ORRRY_WORKSPACES_DIR" in env:
        env_overrides["workspaces_dir"] = env["ORRRY_WORKSPACES_DIR"]
    if "ORRRY_PROFILES_DIR" in env:
        env_overrides["profiles_dir"] = env["ORRRY_PROFILES_DIR"]
    if "ORRRY_SKILLS_DIR" in env:
        env_overrides["skills_dir"] = env["ORRRY_SKILLS_DIR"]
    if "ORRRY_MIGRATIONS_DIR" in env:
        env_overrides["migrations_dir"] = env["ORRRY_MIGRATIONS_DIR"]
    if "ORRRY_LOG_LEVEL" in env:
        env_overrides["log_level"] = env["ORRRY_LOG_LEVEL"]
    if "ORRRY_LOG_FORMAT" in env:
        env_overrides["log_format"] = env["ORRRY_LOG_FORMAT"]

    model_data: dict[str, object] = {}
    raw_model = data.get("model")
    if isinstance(raw_model, dict):
        model_data.update(raw_model)
    if env.get("ORRRY_MODEL_PROVIDER"):
        model_data["provider"] = env["ORRRY_MODEL_PROVIDER"]
    if env.get("ORRRY_MODEL_NAME"):
        model_data["model_name"] = env["ORRRY_MODEL_NAME"]
    if env.get("ORRRY_MODEL_API_KEY_ENV_VAR"):
        model_data["api_key_env_var"] = env["ORRRY_MODEL_API_KEY_ENV_VAR"]
    if model_data:
        data["model"] = model_data

    data.update(env_overrides)
    try:
        return EngineConfig.model_validate(data)
    except Exception as exc:
        raise ConfigError(f"Invalid engine configuration: {exc}") from exc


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


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Redact known secret values and common credential patterns from text."""
    redacted = text
    for secret in sorted({s for s in extra_secrets if len(s) >= 4}, key=len, reverse=True):
        redacted = redacted.replace(secret, "[REDACTED]")
    for pattern, replacement in _CREDENTIAL_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted
