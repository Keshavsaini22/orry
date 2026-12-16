"""Unit tests for structured redacting logging."""

from __future__ import annotations

import io
import json

from orrry.security import configure_logging


def test_json_logging_includes_correlation_fields_and_redacts_secrets() -> None:
    stream = io.StringIO()
    logger = configure_logging(
        level="INFO",
        log_format="json",
        secrets=["super-secret-api-key"],
        stream=stream,
    )
    logger.info(
        "Calling tool with key super-secret-api-key and Bearer tok12345678",
        extra={
            "run_id": "run-001",
            "stage": "investigate",
            "tool_id": "read_file",
            "duration_ms": 42,
        },
    )

    line = stream.getvalue().strip()
    record = json.loads(line)
    assert record["level"] == "INFO"
    assert record["run_id"] == "run-001"
    assert record["stage"] == "investigate"
    assert record["tool_id"] == "read_file"
    assert record["duration_ms"] == 42
    assert "super-secret-api-key" not in record["message"]
    assert "tok12345678" not in record["message"]
    assert "[REDACTED]" in record["message"]


def test_text_logging_formats_cleanly_and_redacts() -> None:
    stream = io.StringIO()
    logger = configure_logging(
        level="INFO",
        log_format="text",
        secrets=["db-secret-pass"],
        stream=stream,
    )
    logger.warning("Failed with db-secret-pass", extra={"run_id": "run-002", "error_class": "IO"})
    output = stream.getvalue()
    assert "db-secret-pass" not in output
    assert "run_id=run-002" in output
    assert "error_class=IO" in output
