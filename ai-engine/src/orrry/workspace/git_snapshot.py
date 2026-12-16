"""Isolated Git snapshot preparation, workspace copying, and temporary-index diffing."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path

from orrry.domain.validation import HEX_SHA_RE, StrictModel, validate_safe_identifier
from orrry.security.secret_redaction import redact_secrets
from orrry.workspace.errors import SandboxError, SandboxSecurityError


class PinnedSnapshot(StrictModel):
    """Immutable baseline Git snapshot pinned to a resolved 40-char commit SHA."""

    repository_id: str
    base_branch: str
    base_commit: str
    baseline_dir: Path


def _run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    extra_header: str | None = None,
    timeout_seconds: int = 120,
    secrets_to_redact: Iterable[str] = (),
) -> subprocess.CompletedProcess[str]:
    cmd = ["git"]
    if extra_header:
        cmd.extend(["-c", f"http.extraHeader={extra_header}"])
    cmd.extend(args)

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SandboxError(f"Git command timed out after {timeout_seconds}s: {args[:2]}") from exc

    if proc.returncode != 0:
        err = redact_secrets(proc.stderr.strip(), extra_secrets=secrets_to_redact)
        raise SandboxError(f"Git command {args[:2]} failed (exit {proc.returncode}): {err}")
    return proc


def _chmod_tree_readonly(root: Path) -> None:
    """Make all files read-only while keeping readable/executable bits."""
    for current_root, dirs, files in os.walk(root):
        root_path = Path(current_root)
        for fname in files:
            fpath = root_path / fname
            if fpath.is_symlink():
                continue
            mode = stat.S_IMODE(fpath.stat().st_mode)
            new_mode = (mode | stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH) & ~(
                stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
            )
            os.chmod(fpath, new_mode)
        for dname in dirs:
            dpath = root_path / dname
            if dpath.is_symlink():
                continue
            mode = stat.S_IMODE(dpath.stat().st_mode)
            new_mode = (mode | stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP) & ~(
                stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
            )
            os.chmod(dpath, new_mode)


def _chmod_tree_owner_writable(root: Path) -> None:
    """Restore owner write bits across a copied tree without altering execute bits."""
    for current_root, dirs, files in os.walk(root, topdown=False):
        root_path = Path(current_root)
        for name in files + dirs:
            path = root_path / name
            if path.is_symlink():
                continue
            mode = stat.S_IMODE(path.stat().st_mode)
            os.chmod(path, mode | stat.S_IWUSR | stat.S_IRUSR)
    root_mode = stat.S_IMODE(root.stat().st_mode)
    os.chmod(root, root_mode | stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR)


def remove_tree_force(path: Path) -> None:
    """Safely remove a workspace directory including read-only snapshot files."""
    if not path.exists():
        return
    _chmod_tree_owner_writable(path)
    shutil.rmtree(path)


def clone_and_pin_snapshot(
    *,
    repository_id: str,
    remote: str,
    base_branch: str,
    dest_dir: Path,
    base_commit_override: str | None = None,
    git_token: str | None = None,
    allow_local_remote: bool = False,
    hide_future_commits: bool = True,
) -> PinnedSnapshot:
    """Clone an approved repository on the trusted host and pin an immutable base SHA."""
    safe_repo = validate_safe_identifier(repository_id, "repository_id")
    if not allow_local_remote and (remote.startswith("file://") or remote.startswith("/")):
        raise SandboxSecurityError("Local file:// or path remotes are not allowed")

    baseline_dir = dest_dir.resolve() / "baseline"
    if baseline_dir.exists():
        raise SandboxError(f"Baseline snapshot directory already exists: {baseline_dir}")
    baseline_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    extra_header = f"AUTHORIZATION: bearer {git_token}" if git_token else None
    secrets = (git_token,) if git_token else ()

    try:
        _run_git(
            ["clone", "--no-hardlinks", "--branch", base_branch, remote, str(baseline_dir)],
            extra_header=extra_header,
            secrets_to_redact=secrets,
        )

        if base_commit_override is not None:
            resolved = _run_git(
                ["rev-parse", "--verify", f"{base_commit_override}^{{commit}}"],
                cwd=baseline_dir,
            ).stdout.strip()
            # Ensure overridden commit belongs to the configured base_branch lineage.
            _run_git(
                ["merge-base", "--is-ancestor", resolved, f"origin/{base_branch}"],
                cwd=baseline_dir,
            )
            _run_git(["checkout", "--detach", resolved], cwd=baseline_dir)
        else:
            _run_git(["checkout", "--detach", f"origin/{base_branch}"], cwd=baseline_dir)

        base_commit = _run_git(["rev-parse", "HEAD"], cwd=baseline_dir).stdout.strip().lower()
        if not HEX_SHA_RE.match(base_commit):
            raise SandboxError(f"Resolved invalid base commit SHA: {base_commit!r}")

        # Strip remote and any fetch metadata before workspace ever enters a sandbox.
        _run_git(["remote", "remove", "origin"], cwd=baseline_dir)
        fetch_head = baseline_dir / ".git" / "FETCH_HEAD"
        if fetch_head.exists():
            fetch_head.unlink()

        if hide_future_commits:
            refs_out = _run_git(
                ["for-each-ref", "--format=%(refname)"],
                cwd=baseline_dir,
            ).stdout.splitlines()
            for ref in refs_out:
                if ref.strip():
                    _run_git(["update-ref", "-d", ref.strip()], cwd=baseline_dir)
            _run_git(["reflog", "expire", "--expire=now", "--all"], cwd=baseline_dir)
            _run_git(["gc", "--prune=now"], cwd=baseline_dir)

        _chmod_tree_readonly(baseline_dir)
    except Exception:
        remove_tree_force(baseline_dir)
        raise

    return PinnedSnapshot(
        repository_id=safe_repo,
        base_branch=base_branch,
        base_commit=base_commit,
        baseline_dir=baseline_dir,
    )


def copy_snapshot_to_writable_workspace(snapshot: PinnedSnapshot, target_dir: Path) -> Path:
    """Create a fresh writable workspace copy from a pinned baseline snapshot."""
    resolved_target = target_dir.resolve()
    if resolved_target.exists():
        raise SandboxError(f"Target workspace already exists: {resolved_target}")
    resolved_target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    shutil.copytree(snapshot.baseline_dir, resolved_target, symlinks=True)
    _chmod_tree_owner_writable(resolved_target)
    return resolved_target


def compute_git_diff(workspace_dir: Path) -> tuple[str, list[str]]:
    """Compute unified diff and changed file paths against HEAD using a temp index."""
    resolved = workspace_dir.resolve()
    git_dir = resolved / ".git"
    if not git_dir.is_dir():
        raise SandboxError(f"Workspace is not a Git repository: {workspace_dir}")

    with tempfile.NamedTemporaryFile(prefix="orrry-idx-", delete=False) as tmp:
        tmp_idx = Path(tmp.name)
    # Remove the empty temp file so git writes a fresh index from HEAD.
    tmp_idx.unlink(missing_ok=True)
    try:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_INDEX_FILE": str(tmp_idx),
        }
        subprocess.run(
            ["git", "read-tree", "HEAD"],
            cwd=resolved,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        subprocess.run(
            ["git", "add", "-A"],
            cwd=resolved,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        diff_proc = subprocess.run(
            ["git", "diff", "--cached", "--no-ext-diff", "--binary", "HEAD"],
            cwd=resolved,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        names_proc = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "HEAD"],
            cwd=resolved,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        changed = [line.strip() for line in names_proc.stdout.splitlines() if line.strip()]
        return diff_proc.stdout, changed
    except subprocess.CalledProcessError as exc:
        raise SandboxError(f"Failed to compute git diff: {exc.stderr.strip()}") from exc
    finally:
        tmp_idx.unlink(missing_ok=True)
