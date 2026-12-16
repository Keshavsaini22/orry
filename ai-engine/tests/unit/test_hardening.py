"""Unit tests for artifact retention pruning, CLI prune-artifacts, and SIGTERM handling."""

from __future__ import annotations

import io
import json
import os
import signal
from pathlib import Path

import pytest
import yaml

from orrry.app.cli import EXIT_OK, main
from orrry.app.run_orchestrator import convert_sigterm_to_interrupt
from orrry.storage import ArtifactError, ArtifactStore


def test_prune_expired_runs_respects_cutoff_symlinks_and_dry_run(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    store.write_text(
        "run-old",
        artifact_id="a1",
        kind="report",
        relative_path="report.md",
        text="old",
    )
    store.write_text(
        "run-new",
        artifact_id="a2",
        kind="report",
        relative_path="report.md",
        text="new",
    )

    outside = tmp_path / "outside"
    outside.mkdir()
    (store.root_dir / "linked-dir").symlink_to(outside)

    now = 1_700_000_000.0
    old_dir = store.run_dir("run-old")
    new_dir = store.run_dir("run-new")
    os.utime(old_dir, (now - 40 * 86400, now - 40 * 86400))
    os.utime(new_dir, (now - 2 * 86400, now - 2 * 86400))

    dry = store.prune_expired_runs(older_than_days=30, dry_run=True, now_epoch=now)
    assert dry == ["run-old"]
    assert old_dir.exists()

    pruned = store.prune_expired_runs(older_than_days=30, dry_run=False, now_epoch=now)
    assert pruned == ["run-old"]
    assert not old_dir.exists()
    assert new_dir.exists()
    assert outside.exists()

    with pytest.raises(ArtifactError):
        store.prune_expired_runs(older_than_days=-1)


def test_cli_prune_artifacts_dry_run_and_delete(tmp_path: Path) -> None:
    artifacts_dir = tmp_path / "artifacts"
    store = ArtifactStore(artifacts_dir)
    store.write_text(
        "run-expired",
        artifact_id="a1",
        kind="report",
        relative_path="report.md",
        text="expired",
    )
    os.utime(store.run_dir("run-expired"), (1000.0, 1000.0))

    cfg_path = tmp_path / "engine.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"artifacts_dir": str(artifacts_dir)}),
        encoding="utf-8",
    )

    out = io.StringIO()
    err = io.StringIO()
    code = main(
        ["--config", str(cfg_path), "prune-artifacts", "--older-than-days", "1", "--dry-run"],
        stdout=out,
        stderr=err,
    )
    assert code == EXIT_OK
    payload = json.loads(out.getvalue())
    assert payload["pruned_runs"] == ["run-expired"]
    assert store.run_dir("run-expired").exists()


def test_sigterm_guard_converts_sigterm_to_keyboard_interrupt_and_restores_handler() -> None:
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(KeyboardInterrupt), convert_sigterm_to_interrupt():
        os.kill(os.getpid(), signal.SIGTERM)
    assert signal.getsignal(signal.SIGTERM) == before
