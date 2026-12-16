"""Hardened non-root Docker sandbox container and network execution manager."""

from __future__ import annotations

import os
import re
import subprocess
import time
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Literal

from pydantic import Field

from orrry.config.repository_profile import CheckConfig, RepositoryProfile
from orrry.domain.validation import StrictModel, validate_safe_identifier
from orrry.security.secret_redaction import redact_secrets
from orrry.workspace.errors import SandboxError, SandboxSecurityError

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


class CommandOutput(StrictModel):
    """Bounded, secret-redacted result of a sandboxed command execution."""

    argv: list[str]
    exit_code: int
    stdout: str
    stderr: str
    duration_seconds: float = Field(ge=0.0)
    timed_out: bool = False
    truncated: bool = False


def truncate_and_redact_output(
    raw: bytes | str | None,
    *,
    max_bytes: int,
    secrets: Iterable[str],
) -> tuple[str, bool]:
    """Truncate command stream output to max_bytes and scrub known secret values."""
    if raw is None:
        return "", False
    data = raw.encode("utf-8", errors="replace") if isinstance(raw, str) else raw
    truncated = len(data) > max_bytes
    if truncated:
        data = data[:max_bytes]
    text = data.decode("utf-8", errors="replace")
    return redact_secrets(text, extra_secrets=secrets), truncated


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
            stdout, out_trunc = truncate_and_redact_output(
                proc.stdout, max_bytes=max_output_bytes, secrets=secrets_to_redact
            )
            stderr, err_trunc = truncate_and_redact_output(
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
            self._run_docker_cli(["rm", "-f", container_name], timeout_seconds=15)
            stdout, out_trunc = truncate_and_redact_output(
                exc.stdout, max_bytes=max_output_bytes, secrets=secrets_to_redact
            )
            stderr, err_trunc = truncate_and_redact_output(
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
