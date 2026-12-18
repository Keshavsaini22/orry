"""Private atomic filesystem storage for immutable run artifacts with retention pruning."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from orrry.domain.run_contracts import ArtifactRef
from orrry.domain.validation import validate_relative_path, validate_safe_identifier
from orrry.storage.errors import ArtifactError


def _ensure_no_symlinks(root: Path, relative_parts: tuple[str, ...]) -> None:
    if root.is_symlink():
        raise ArtifactError(f"Artifact root must not be a symlink: {root}")
    current = root
    for part in relative_parts:
        current = current / part
        if current.is_symlink():
            raise ArtifactError(f"Refusing to traverse symlink in artifact path: {current}")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _newest_tree_mtime(directory: Path) -> float:
    newest = directory.stat().st_mtime
    for root, _, files in os.walk(directory):
        root_path = Path(root)
        if root_path.is_symlink():
            continue
        newest = max(newest, root_path.stat().st_mtime)
        for fname in files:
            fpath = root_path / fname
            if fpath.is_symlink():
                continue
            newest = max(newest, fpath.stat().st_mtime)
    return newest


class ArtifactStore:
    """Private (0700/0600), symlink-safe, SHA-256 verified artifact store."""

    def __init__(self, root_dir: Path) -> None:
        self._root = root_dir.resolve()
        self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self._root, 0o700)

    @property
    def root_dir(self) -> Path:
        return self._root

    def run_dir(self, run_id: str) -> Path:
        """Resolve and ensure the private directory for a single run."""
        safe_run = validate_safe_identifier(run_id, "run_id")
        _ensure_no_symlinks(self._root, (safe_run,))
        target = self._root / safe_run
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(target, 0o700)
        return target

    def resolve_artifact_path(self, run_id: str, relative_path: str) -> Path:
        """Safely resolve an artifact path inside a run directory without symlink traversal."""
        safe_rel = validate_relative_path(relative_path, "relative_path")
        base = self.run_dir(run_id)
        _ensure_no_symlinks(base, Path(safe_rel).parts)
        target = (base / safe_rel).resolve()
        if not target.is_relative_to(base.resolve()):
            raise ArtifactError(f"Artifact path escaped run directory: {relative_path}")
        return target

    def write_bytes(
        self,
        run_id: str,
        *,
        artifact_id: str,
        kind: str,
        relative_path: str,
        data: bytes,
        allow_overwrite: bool = False,
    ) -> ArtifactRef:
        """Atomically write bytes with 0600 permissions and SHA-256 immutability checks."""
        safe_id = validate_safe_identifier(artifact_id, "artifact_id")
        safe_kind = validate_safe_identifier(kind, "kind")
        safe_rel = validate_relative_path(relative_path, "relative_path")
        target = self.resolve_artifact_path(run_id, safe_rel)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(target.parent, 0o700)

        digest = _sha256_bytes(data)
        size = len(data)

        if target.exists():
            if not target.is_file():
                raise ArtifactError(f"Artifact target is not a regular file: {target}")
            existing = target.read_bytes()
            if _sha256_bytes(existing) == digest and len(existing) == size:
                os.chmod(target, 0o600)
                return ArtifactRef(
                    artifact_id=safe_id,
                    kind=safe_kind,
                    relative_path=safe_rel,
                    sha256=digest,
                    size_bytes=size,
                )
            if not allow_overwrite:
                raise ArtifactError(
                    f"Immutable artifact conflict for {safe_rel!r}: content differs from existing"
                )

        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=target.parent,
                prefix=".tmp-",
                delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

        return ArtifactRef(
            artifact_id=safe_id,
            kind=safe_kind,
            relative_path=safe_rel,
            sha256=digest,
            size_bytes=size,
        )

    def write_text(
        self,
        run_id: str,
        *,
        artifact_id: str,
        kind: str,
        relative_path: str,
        text: str,
        allow_overwrite: bool = False,
    ) -> ArtifactRef:
        """Atomically write UTF-8 text into the artifact store."""
        return self.write_bytes(
            run_id,
            artifact_id=artifact_id,
            kind=kind,
            relative_path=relative_path,
            data=text.encode("utf-8"),
            allow_overwrite=allow_overwrite,
        )

    def write_json(
        self,
        run_id: str,
        *,
        artifact_id: str,
        kind: str,
        relative_path: str,
        payload: dict[str, Any],
        allow_overwrite: bool = False,
    ) -> ArtifactRef:
        """Atomically write canonical indented JSON into the artifact store."""
        encoded = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
        return self.write_text(
            run_id,
            artifact_id=artifact_id,
            kind=kind,
            relative_path=relative_path,
            text=encoded,
            allow_overwrite=allow_overwrite,
        )

    def read_bytes(self, run_id: str, relative_path: str) -> bytes:
        """Safely read stored artifact bytes."""
        target = self.resolve_artifact_path(run_id, relative_path)
        if not target.is_file():
            raise ArtifactError(f"Artifact not found: {relative_path}")
        return target.read_bytes()

    def verify_artifact(self, run_id: str, ref: ArtifactRef) -> bool:
        """Verify stored artifact size and SHA-256 digest match its metadata reference."""
        target = self.resolve_artifact_path(run_id, ref.relative_path)
        if not target.is_file():
            return False
        data = target.read_bytes()
        return len(data) == ref.size_bytes and _sha256_bytes(data) == ref.sha256

    def prune_expired_runs(
        self,
        *,
        older_than_days: int,
        dry_run: bool = False,
        now_epoch: float | None = None,
        run_action: Callable[[str, float, Path, bool], bool] | None = None,
    ) -> list[str]:
        """Remove run artifact directories whose newest mtime is older than retention days."""
        if older_than_days < 0:
            raise ArtifactError("older_than_days must be >= 0")
        now = time.time() if now_epoch is None else now_epoch
        cutoff = now - (older_than_days * 86400.0)
        pruned: list[str] = []

        for entry in sorted(self._root.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_dir():
                continue
            if run_action is not None:
                if _newest_tree_mtime(entry) > cutoff:
                    continue
                if run_action(entry.name, cutoff, entry, dry_run):
                    pruned.append(entry.name)
            elif entry.stat().st_mtime <= cutoff:
                pruned.append(entry.name)
                if not dry_run:
                    shutil.rmtree(entry)
        return pruned
