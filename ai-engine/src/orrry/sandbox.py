"""Isolated Git snapshot preparation and hardened Docker sandbox execution."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import time
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Literal

from pydantic import Field

from orrry.config import CheckConfig, RepositoryProfile, redact_secrets
from orrry.models import HEX_SHA_RE, StrictModel, validate_safe_identifier

PINNED_IMAGE_DIGEST_RE = re.compile(r"^.+@sha256:[0-9a-f]{64}$")
SAFE_CONTAINER_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
BLOCKED_CONTAINER_ENV_KEYS = frozenset(
    {
        "ORRRY_DATABASE_DSN",
        "DATABASE_URL",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "DOCKER_HOST",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
    }
)


class SandboxError(RuntimeError):
    """Base error for sandbox provisioning and execution failures."""


class SandboxSecurityError(SandboxError):
    """Raised on security policy violations, orphan containers, or unsafe paths."""


class CommandOutput(StrictModel):
    """Bounded, secret-redacted result of a sandboxed command execution."""

    argv: list[str]
    exit_code: int
    stdout: str
    stderr: str
    duration_seconds: float = Field(ge=0.0)
    timed_out: bool = False
    truncated: bool = False


class PinnedSnapshot(StrictModel):
    """Immutable baseline Git snapshot pinned to a resolved 40-char commit SHA."""

    repository_id: str
    base_branch: str
    base_commit: str
    baseline_dir: Path


def _truncate_and_redact(
    raw: bytes | str | None,
    *,
    max_bytes: int,
    secrets: Iterable[str],
) -> tuple[str, bool]:
    if raw is None:
        return "", False
    data = raw.encode("utf-8", errors="replace") if isinstance(raw, str) else raw
    truncated = len(data) > max_bytes
    if truncated:
        data = data[:max_bytes]
    text = data.decode("utf-8", errors="replace")
    return redact_secrets(text, extra_secrets=secrets), truncated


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


def prepare_pinned_snapshot(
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


def create_workspace_copy(snapshot: PinnedSnapshot, target_dir: Path) -> Path:
    """Create a fresh writable workspace copy from a pinned baseline snapshot."""
    resolved_target = target_dir.resolve()
    if resolved_target.exists():
        raise SandboxError(f"Target workspace already exists: {resolved_target}")
    resolved_target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    shutil.copytree(snapshot.baseline_dir, resolved_target, symlinks=True)
    _chmod_tree_owner_writable(resolved_target)
    return resolved_target


def _default_non_root_uid_gid() -> str:
    uid = os.getuid()
    gid = os.getgid()
    if uid == 0 or gid == 0:
        return "65534:65534"
    return f"{uid}:{gid}"


def _validate_uid_gid(uid_gid: str) -> str:
    parts = uid_gid.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise SandboxSecurityError(f"Invalid container uid:gid specification: {uid_gid!r}")
    if int(parts[0]) == 0 or int(parts[1]) == 0:
        raise SandboxSecurityError("Container execution as root (uid/gid 0) is prohibited")
    return uid_gid


class DockerSandboxRunner:
    """Hardened per-run Docker execution manager (no Docker socket inside containers)."""

    def __init__(
        self,
        *,
        docker_bin: str = "docker",
        container_uid_gid: str | None = None,
    ) -> None:
        self._docker_bin = docker_bin
        raw_uid_gid = (
            _default_non_root_uid_gid() if container_uid_gid is None else container_uid_gid
        )
        self._uid_gid = _validate_uid_gid(raw_uid_gid)

    @property
    def container_uid_gid(self) -> str:
        return self._uid_gid

    def _run_docker_cli(
        self,
        args: list[str],
        *,
        timeout_seconds: int = 30,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [self._docker_bin, *args],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except FileNotFoundError as exc:
            raise SandboxError(f"Docker CLI not found: {self._docker_bin}") from exc
        except subprocess.TimeoutExpired as exc:
            raise SandboxError(f"Docker CLI command timed out: {args[:2]}") from exc

    def check_available(self) -> str:
        """Verify Docker daemon is reachable and return server version (fail closed)."""
        proc = self._run_docker_cli(["info", "--format", "{{.ServerVersion}}"], timeout_seconds=15)
        if proc.returncode != 0 or not proc.stdout.strip():
            raise SandboxError(f"Docker runner unavailable: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def list_managed_containers(self, run_id: str | None = None) -> list[str]:
        """List all Orrry-managed containers (optionally filtered by run_id)."""
        args = ["ps", "-a", "--filter", "label=orrry.managed=true"]
        if run_id is not None:
            safe_run = validate_safe_identifier(run_id, "run_id")
            args.extend(["--filter", f"label=orrry.run_id={safe_run}"])
        args.extend(["--format", "{{.Names}}"])
        proc = self._run_docker_cli(args)
        if proc.returncode != 0:
            raise SandboxError(f"Failed to list managed containers: {proc.stderr.strip()}")
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    def list_managed_networks(self, run_id: str | None = None) -> list[str]:
        """List all Orrry-managed Docker networks (optionally filtered by run_id)."""
        args = ["network", "ls", "--filter", "label=orrry.managed=true"]
        if run_id is not None:
            safe_run = validate_safe_identifier(run_id, "run_id")
            args.extend(["--filter", f"label=orrry.run_id={safe_run}"])
        args.extend(["--format", "{{.Name}}"])
        proc = self._run_docker_cli(args)
        if proc.returncode != 0:
            raise SandboxError(f"Failed to list managed networks: {proc.stderr.strip()}")
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    def verify_no_orphans(self, run_id: str | None = None) -> None:
        """Fail closed if Docker is unreachable or managed orphan containers remain."""
        self.check_available()
        containers = self.list_managed_containers(run_id=run_id)
        networks = self.list_managed_networks(run_id=run_id)
        if containers or networks:
            raise SandboxSecurityError(
                "Orphaned sandbox resources detected; cleanup required before running "
                f"(containers={containers}, networks={networks})"
            )

    def cleanup_orphans(self, run_id: str | None = None) -> list[str]:
        """Force-remove managed containers and networks."""
        removed: list[str] = []
        containers = self.list_managed_containers(run_id=run_id)
        if containers:
            proc = self._run_docker_cli(["rm", "-f", *containers], timeout_seconds=60)
            if proc.returncode != 0:
                raise SandboxError(f"Failed to remove containers {containers}: {proc.stderr}")
            removed.extend(containers)

        networks = self.list_managed_networks(run_id=run_id)
        if networks:
            proc = self._run_docker_cli(["network", "rm", *networks], timeout_seconds=30)
            if proc.returncode != 0:
                raise SandboxError(f"Failed to remove networks {networks}: {proc.stderr}")
            removed.extend(networks)
        return removed

    def create_internal_network(self, run_id: str) -> str:
        """Create a per-run Docker --internal network with no external internet egress."""
        safe_run = validate_safe_identifier(run_id, "run_id")
        net_name = f"orrry-net-{safe_run}-{uuid.uuid4().hex[:8]}"
        proc = self._run_docker_cli(
            [
                "network",
                "create",
                "--driver",
                "bridge",
                "--internal",
                "--label",
                "orrry.managed=true",
                "--label",
                f"orrry.run_id={safe_run}",
                net_name,
            ]
        )
        if proc.returncode != 0:
            raise SandboxError(f"Failed to create internal network {net_name}: {proc.stderr}")
        return net_name

    def build_docker_run_argv(
        self,
        *,
        run_id: str,
        role: Literal["baseline", "reproduction", "candidate", "setup"],
        container_name: str,
        image: str,
        workspace_dir: Path,
        command_argv: list[str],
        profile: RepositoryProfile,
        read_only_workspace: bool,
        allow_network: bool = False,
        network_name: str | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> list[str]:
        """Construct a hardened `docker run` argv list without shell interpolation."""
        safe_run = validate_safe_identifier(run_id, "run_id")
        if not PINNED_IMAGE_DIGEST_RE.match(image):
            raise SandboxSecurityError(f"Container image must use pinned @sha256 digest: {image!r}")
        if not command_argv or any(not arg or "\x00" in arg for arg in command_argv):
            raise SandboxError("Container command_argv must be non-empty without NUL bytes")

        resolved_ws = workspace_dir.resolve()
        if not resolved_ws.is_dir() or resolved_ws == Path("/") or resolved_ws == Path.home():
            raise SandboxSecurityError(f"Unsafe workspace mount path: {workspace_dir}")

        if allow_network and not network_name:
            network_arg = "bridge"
        elif network_name:
            network_arg = network_name
        else:
            network_arg = "none"

        mount_mode = "ro" if read_only_workspace else "rw"
        limits = profile.limits

        argv = [
            self._docker_bin,
            "run",
            "--rm",
            "--init",
            "--name",
            container_name,
            "--label",
            "orrry.managed=true",
            "--label",
            f"orrry.run_id={safe_run}",
            "--label",
            f"orrry.role={role}",
            "--user",
            self._uid_gid,
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=256m",
            "--cpus",
            str(limits.cpu_cores),
            "--memory",
            f"{limits.memory_mb}m",
            "--pids-limit",
            str(limits.pids_limit),
            "--network",
            network_arg,
            "-v",
            f"{resolved_ws}:/workspace:{mount_mode}",
            "-w",
            "/workspace",
            "-e",
            "HOME=/tmp",
            "-e",
            "CI=true",
        ]

        allowed_extra = set(profile.secret_refs) | {"NODE_ENV"}
        if extra_env:
            for key, val in sorted(extra_env.items()):
                if not SAFE_CONTAINER_ENV_KEY_RE.match(key):
                    raise SandboxSecurityError(f"Invalid env var name: {key!r}")
                if key in BLOCKED_CONTAINER_ENV_KEYS or key not in allowed_extra:
                    raise SandboxSecurityError(
                        f"Env var {key!r} is not allowlisted for sandbox execution"
                    )
                argv.extend(["-e", f"{key}={val}"])

        argv.append(image)
        argv.extend(command_argv)
        return argv

    def execute_in_container(
        self,
        *,
        run_id: str,
        role: Literal["baseline", "reproduction", "candidate", "setup"],
        workspace_dir: Path,
        command_argv: list[str],
        profile: RepositoryProfile,
        read_only_workspace: bool,
        timeout_seconds: int | None = None,
        allow_network: bool = False,
        network_name: str | None = None,
        extra_env: Mapping[str, str] | None = None,
        secrets_to_redact: Iterable[str] = (),
        max_output_bytes: int = 65536,
    ) -> CommandOutput:
        """Execute a command inside a hardened disposable Docker container."""
        safe_run = validate_safe_identifier(run_id, "run_id")
        container_name = f"orrry-{safe_run}-{role}-{uuid.uuid4().hex[:8]}"
        effective_timeout = (
            profile.limits.default_command_timeout_seconds
            if timeout_seconds is None
            else timeout_seconds
        )

        docker_argv = self.build_docker_run_argv(
            run_id=safe_run,
            role=role,
            container_name=container_name,
            image=profile.runtime_image,
            workspace_dir=workspace_dir,
            command_argv=command_argv,
            profile=profile,
            read_only_workspace=read_only_workspace,
            allow_network=allow_network,
            network_name=network_name,
            extra_env=extra_env,
        )

        started = time.monotonic()
        try:
            proc = subprocess.run(
                docker_argv,
                capture_output=True,
                timeout=effective_timeout,
                check=False,
            )
            elapsed = time.monotonic() - started
            stdout, out_trunc = _truncate_and_redact(
                proc.stdout, max_bytes=max_output_bytes, secrets=secrets_to_redact
            )
            stderr, err_trunc = _truncate_and_redact(
                proc.stderr, max_bytes=max_output_bytes, secrets=secrets_to_redact
            )
            return CommandOutput(
                argv=list(command_argv),
                exit_code=proc.returncode,
                stdout=stdout,
                stderr=stderr,
                duration_seconds=elapsed,
                timed_out=False,
                truncated=out_trunc or err_trunc,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed = time.monotonic() - started
            # Force-remove container to kill entire container process tree cleanly.
            self._run_docker_cli(["rm", "-f", container_name], timeout_seconds=15)
            stdout, out_trunc = _truncate_and_redact(
                exc.stdout, max_bytes=max_output_bytes, secrets=secrets_to_redact
            )
            stderr, err_trunc = _truncate_and_redact(
                exc.stderr, max_bytes=max_output_bytes, secrets=secrets_to_redact
            )
            return CommandOutput(
                argv=list(command_argv),
                exit_code=124,
                stdout=stdout,
                stderr=stderr,
                duration_seconds=elapsed,
                timed_out=True,
                truncated=out_trunc or err_trunc,
            )

    def run_profile_check(
        self,
        *,
        run_id: str,
        role: Literal["baseline", "reproduction", "candidate"],
        workspace_dir: Path,
        profile: RepositoryProfile,
        check_name: str,
        read_only_workspace: bool | None = None,
        network_name: str | None = None,
        extra_env: Mapping[str, str] | None = None,
        secrets_to_redact: Iterable[str] = (),
        max_output_bytes: int = 65536,
    ) -> CommandOutput:
        """Run a trusted check defined in RepositoryProfile (no arbitrary shell)."""
        check: CheckConfig | None = next(
            (c for c in profile.checks if c.name == check_name),
            None,
        )
        if check is None:
            raise SandboxSecurityError(
                f"Check {check_name!r} is not configured in profile {profile.repository_id!r}"
            )

        effective_ro = (role == "baseline") if read_only_workspace is None else read_only_workspace
        return self.execute_in_container(
            run_id=run_id,
            role=role,
            workspace_dir=workspace_dir,
            command_argv=check.argv,
            profile=profile,
            read_only_workspace=effective_ro,
            timeout_seconds=check.timeout_seconds,
            allow_network=False,
            network_name=network_name,
            extra_env=extra_env,
            secrets_to_redact=secrets_to_redact,
            max_output_bytes=max_output_bytes,
        )
