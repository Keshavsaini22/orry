"""Shared domain primitives: strict base models, identifier/path guards, and canonical hashing."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
SHORT_OR_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

PROTECTED_CONFIG_NAMES = frozenset(
    {
        ".env",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "uv.lock",
        "pyproject.toml",
        "tsconfig.json",
    }
)


def is_within_allowed_write_paths(rel_path: str, allowed_prefixes: list[str]) -> bool:
    """Return True if allowed_prefixes is empty or rel_path falls under an allowed prefix."""
    if not allowed_prefixes:
        return True
    norm = rel_path.strip("/")
    for prefix in allowed_prefixes:
        clean_prefix = prefix.strip("/")
        if norm == clean_prefix or norm.startswith(f"{clean_prefix}/"):
            return True
    return False


SafeIdentifier = Annotated[str, Field(min_length=1, max_length=128)]
BoundedText = Annotated[str, Field(min_length=1, max_length=2000)]


def validate_safe_identifier(value: str, field_name: str = "identifier") -> str:
    """Validate an identifier has no whitespace or path traversal characters."""
    if not IDENTIFIER_RE.match(value):
        raise ValueError(f"{field_name} must match {IDENTIFIER_RE.pattern!r} (got {value!r})")
    if ".." in value:
        raise ValueError(f"{field_name} must not contain '..'")
    return value


def validate_relative_path(value: str, field_name: str = "path") -> str:
    """Validate a safe relative POSIX path with no traversal or leading slash."""
    if not value or len(value) > 512:
        raise ValueError(f"{field_name} length must be between 1 and 512")
    if value.startswith("/") or "\\" in value or "\x00" in value:
        raise ValueError(f"{field_name} must be a relative POSIX path")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"{field_name} must not contain empty, '.', or '..' segments")
    return value


def canonical_json_sha256(model: Any) -> str:
    """Compute a deterministic SHA-256 hex digest of a Pydantic model or JSON mapping."""
    payload = model.model_dump(mode="json") if isinstance(model, BaseModel) else model
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class StrictModel(BaseModel):
    """Base contract model rejecting unknown fields."""

    model_config = ConfigDict(extra="forbid")
