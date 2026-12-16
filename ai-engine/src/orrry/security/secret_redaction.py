"""Credential pattern matching and secret redaction helpers."""

from __future__ import annotations

import re
from collections.abc import Iterable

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


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Redact known secret values and common credential patterns from text."""
    redacted = text
    for secret in sorted({s for s in extra_secrets if len(s) >= 4}, key=len, reverse=True):
        redacted = redacted.replace(secret, "[REDACTED]")
    for pattern, replacement in _CREDENTIAL_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted
