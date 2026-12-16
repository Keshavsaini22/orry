"""Engine configuration, budget limits, model selection, and .env loading."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, field_validator

from orrry.domain.validation import StrictModel

ENV_VAR_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


class ConfigError(ValueError):
    """Raised when configuration or repository profile validation fails."""


class ModelConfig(StrictModel):
    """Provider-independent LLM configuration."""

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
    """Trusted operator configuration for the Orrry engine."""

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
    env_mapping = {
        "ORRRY_ARTIFACTS_DIR": "artifacts_dir",
        "ORRRY_WORKSPACES_DIR": "workspaces_dir",
        "ORRRY_PROFILES_DIR": "profiles_dir",
        "ORRRY_SKILLS_DIR": "skills_dir",
        "ORRRY_MIGRATIONS_DIR": "migrations_dir",
        "ORRRY_LOG_LEVEL": "log_level",
        "ORRRY_LOG_FORMAT": "log_format",
    }
    for env_key, cfg_key in env_mapping.items():
        if env_key in env:
            env_overrides[cfg_key] = env[env_key]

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
