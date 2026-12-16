"""Structured logging formatters with correlation fields and secret scrubbing."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Literal, TextIO

from orrry.security.secret_redaction import redact_secrets

CORRELATION_FIELDS: tuple[str, ...] = (
    "run_id",
    "stage",
    "tool_id",
    "duration_ms",
    "error_class",
    "model_usage",
)


def _redact_value(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return redact_secrets(value, secrets)
    if isinstance(value, dict):
        return {str(k): _redact_value(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(item, secrets) for item in value]
    return value


class RedactingJsonFormatter(logging.Formatter):
    """Emit structured JSON log records with correlation fields and secret redaction."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(secrets)

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_secrets(record.getMessage(), self._secrets),
        }
        for field in CORRELATION_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = _redact_value(value, self._secrets)
        if record.exc_info:
            payload["exception"] = redact_secrets(
                self.formatException(record.exc_info), self._secrets
            )
        return json.dumps(payload, sort_keys=True, ensure_ascii=True)


class RedactingTextFormatter(logging.Formatter):
    """Emit concise human-readable logs with correlation fields and secret redaction."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(secrets)

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        message = redact_secrets(record.getMessage(), self._secrets)
        parts = [f"{ts} {record.levelname} {record.name}: {message}"]
        ctx_items = []
        for field in CORRELATION_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                ctx_items.append(f"{field}={_redact_value(value, self._secrets)}")
        if ctx_items:
            parts.append("[" + " ".join(ctx_items) + "]")
        rendered = " ".join(parts)
        if record.exc_info:
            rendered += "\n" + redact_secrets(self.formatException(record.exc_info), self._secrets)
        return rendered


def configure_logging(
    *,
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO",
    log_format: Literal["json", "text"] = "json",
    secrets: Iterable[str] = (),
    stream: TextIO | None = None,
) -> logging.Logger:
    """Configure the root 'orrry' logger cleanly without duplicate handlers."""
    logger = logging.getLogger("orrry")
    logger.setLevel(getattr(logging, level))
    logger.propagate = False
    logger.handlers.clear()

    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    formatter: logging.Formatter = (
        RedactingJsonFormatter(secrets) if log_format == "json" else RedactingTextFormatter(secrets)
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return logger
