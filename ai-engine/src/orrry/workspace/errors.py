"""Workspace isolation and sandbox security exception types."""

from __future__ import annotations


class SandboxError(RuntimeError):
    """Base error for sandbox provisioning and execution failures."""


class SandboxSecurityError(SandboxError):
    """Raised on security policy violations, orphan containers, or unsafe paths."""
