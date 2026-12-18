"""Dedicated subprocess entrypoint wrapper for systemd-scoped worker launches."""

from __future__ import annotations

from orrry.app.worker import _main_from_cli

if __name__ == "__main__":
    _main_from_cli()
