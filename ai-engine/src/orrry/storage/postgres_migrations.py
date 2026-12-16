"""Numbered SQL migration discovery and tamper-checked PostgreSQL execution."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import psycopg

from orrry.storage.errors import MigrationError

MIGRATION_FILE_RE = re.compile(r"^(\d{3}_[A-Za-z0-9_]+)\.sql$")


def discover_migrations(migrations_dir: Path) -> list[tuple[str, Path, str]]:
    """Return sorted (version, path, sha256) tuples for numbered SQL migrations."""
    root = migrations_dir.resolve()
    if not root.is_dir():
        raise MigrationError(f"Migrations directory does not exist: {migrations_dir}")

    discovered: list[tuple[str, Path, str]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or not entry.is_file():
            continue
        match = MIGRATION_FILE_RE.match(entry.name)
        if not match:
            raise MigrationError(
                f"Invalid migration filename {entry.name!r}; expected NNN_name.sql"
            )
        sql_bytes = entry.read_bytes()
        sha256 = hashlib.sha256(sql_bytes).hexdigest()
        discovered.append((match.group(1), entry, sha256))
    return discovered


def apply_migrations(conn: psycopg.Connection[Any], migrations_dir: Path) -> list[str]:
    """Apply unrecorded numbered SQL migrations and verify previously applied checksums."""
    migrations = discover_migrations(migrations_dir)
    applied_now: list[str] = []

    with conn.transaction():
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version text PRIMARY KEY,
                sha256 text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        rows = conn.execute("SELECT version, sha256 FROM schema_migrations").fetchall()
        recorded = {
            row["version"] if isinstance(row, dict) else row[0]: (
                row["sha256"] if isinstance(row, dict) else row[1]
            )
            for row in rows
        }

        for version, path, sha256 in migrations:
            existing_hash = recorded.get(version)
            if existing_hash is not None:
                if existing_hash != sha256:
                    raise MigrationError(
                        f"Migration {version!r} checksum mismatch: "
                        f"expected {existing_hash}, found {sha256}"
                    )
                continue

            sql = path.read_text(encoding="utf-8")
            conn.execute(sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, sha256) VALUES (%s, %s)",
                (version, sha256),
            )
            applied_now.append(version)

    return applied_now
