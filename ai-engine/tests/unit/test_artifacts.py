"""Unit tests for private atomic artifact storage."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from orrry.artifacts import ArtifactError, ArtifactStore


def test_artifact_write_verify_and_permissions(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    ref = store.write_json(
        "run-001",
        artifact_id="art-1",
        kind="result",
        relative_path="reports/result.json",
        payload={"ok": True},
    )

    stored = store.resolve_artifact_path("run-001", "reports/result.json")
    assert stored.is_file()
    mode = stat.S_IMODE(stored.stat().st_mode)
    assert mode == 0o600
    assert store.verify_artifact("run-001", ref) is True

    # Tampering invalidates verification
    stored.write_bytes(b"tampered")
    assert store.verify_artifact("run-001", ref) is False


def test_artifact_write_is_idempotent_for_identical_bytes_and_blocks_mutation(
    tmp_path: Path,
) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    ref1 = store.write_text(
        "run-001",
        artifact_id="repro-1",
        kind="reproduction",
        relative_path="repro/test.spec.ts",
        text="assert(false);",
    )
    ref2 = store.write_text(
        "run-001",
        artifact_id="repro-1",
        kind="reproduction",
        relative_path="repro/test.spec.ts",
        text="assert(false);",
    )
    assert ref1 == ref2

    with pytest.raises(ArtifactError, match="Immutable artifact conflict"):
        store.write_text(
            "run-001",
            artifact_id="repro-1",
            kind="reproduction",
            relative_path="repro/test.spec.ts",
            text="assert(true);",
        )

    updated = store.write_text(
        "run-001",
        artifact_id="repro-1",
        kind="reproduction",
        relative_path="repro/test.spec.ts",
        text="assert(true);",
        allow_overwrite=True,
    )
    assert updated.sha256 != ref1.sha256


def test_artifact_rejects_traversal_and_symlinks(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    with pytest.raises(ValueError):
        store.write_bytes(
            "run-001",
            artifact_id="a1",
            kind="log",
            relative_path="../escape.txt",
            data=b"nope",
        )

    outside = tmp_path / "outside"
    outside.mkdir()
    run_dir = store.run_dir("run-001")
    (run_dir / "linked").symlink_to(outside)

    with pytest.raises(ArtifactError, match="symlink"):
        store.write_bytes(
            "run-001",
            artifact_id="a2",
            kind="log",
            relative_path="linked/evil.txt",
            data=b"nope",
        )
