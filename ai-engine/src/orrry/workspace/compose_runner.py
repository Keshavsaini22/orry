"""Hardened per-attempt Docker Compose sandbox lifecycle and policy validator."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field

from orrry.config.repository_profile import (
    BLOCKED_COMPOSE_ENV_KEYS,
    CheckConfig,
    ComposeReadinessCheck,
    RepositoryProfile,
)
from orrry.domain.validation import (
    StrictModel,
    validate_relative_path,
    validate_safe_identifier,
)
from orrry.workspace.docker_runner import (
    BLOCKED_CONTAINER_ENV_KEYS,
    PINNED_IMAGE_DIGEST_RE,
    SAFE_CONTAINER_ENV_KEY_RE,
    CommandOutput,
    DockerSandboxRunner,
    _validate_generation,
    truncate_and_redact_output,
)
from orrry.workspace.errors import SandboxError, SandboxSecurityError

ALL_BLOCKED_ENV_KEYS = BLOCKED_CONTAINER_ENV_KEYS | BLOCKED_COMPOSE_ENV_KEYS
DISALLOWED_SERVICE_KEYS = frozenset(
    {
        "extends",
        "container_name",
        "ports",
        "privileged",
        "network_mode",
        "pid",
        "ipc",
        "userns_mode",
        "cgroup",
        "cgroup_parent",
        "devices",
        "device_cgroup_rules",
        "cap_add",
        "env_file",
    }
)
FORBIDDEN_MOUNT_PREFIXES = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/proc",
    "/sys",
    "/dev",
    "/etc",
    "/root",
)
UNSAFE_BUILD_KEYS = frozenset(
    {
        "ssh",
        "additional_contexts",
        "privileged",
        "extra_hosts",
        "entitlements",
    }
)


def derive_compose_project_name(
    run_id: str,
    *,
    generation: int | None,
    role: str,
) -> str:
    """Derive deterministic, lowercase, collision-free Compose project identifier."""
    safe_run = validate_safe_identifier(run_id, "run_id")
    safe_gen = _validate_generation(generation) or 1
    safe_role = re.sub(r"[^a-z0-9]+", "-", role.lower()).strip("-")[:12] or "role"
    prefix = re.sub(r"[^a-z0-9]+", "-", safe_run.lower()).strip("-")[:20] or "run"
    digest = hashlib.sha256(f"{safe_run}|g{safe_gen}|{safe_role}".encode()).hexdigest()[:10]
    return f"orrry-{prefix}-g{safe_gen}-{safe_role}-{digest}"


class ComposeOwnershipRecord(StrictModel):
    """Durable pre-creation record enabling orphan discovery even when workspaces vanish."""

    run_id: str
    generation: int = Field(ge=1)
    role: str
    project_name: str
    compose_file_sha256: str
    env_template_sha256: str | None = None
    workspace_dir: str
    state: Literal["allocated", "up", "torn_down"] = "allocated"
    created_at_utc: str


class PreparedComposeStack(StrictModel):
    """Validated per-attempt, per-role Compose configuration ready for execution."""

    run_id: str
    generation: int = Field(ge=1)
    role: str
    project_name: str
    workspace_dir: str
    runtime_dir: str
    compose_file: str
    override_file: str
    env_file: str
    ownership_file: str
    compose_file_sha256: str
    env_template_sha256: str | None = None
    application_service: str
    workspace_workdir: str
    secrets_in_env: list[str] = Field(default_factory=list)


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _is_forbidden_mount_target(path_str: str) -> bool:
    norm = path_str.strip()
    if "docker.sock" in norm:
        return True
    return any(
        norm == prefix or norm.startswith(f"{prefix}/") for prefix in FORBIDDEN_MOUNT_PREFIXES
    )


def _validate_relative_build_path(raw_path: str, trusted_root: Path, label: str) -> None:
    if "://" in raw_path or raw_path.startswith(("git@", "/")):
        raise SandboxSecurityError(f"Unsafe build {label} reference: {raw_path!r}")
    if "${" in raw_path or "\x00" in raw_path:
        raise SandboxSecurityError(f"Unsafe variable/null in build {label}: {raw_path!r}")
    if raw_path != ".":
        try:
            validate_relative_path(raw_path, f"compose.build.{label}")
        except ValueError as exc:
            raise SandboxSecurityError(str(exc)) from exc
    resolved = (trusted_root / raw_path).resolve()
    root_resolved = trusted_root.resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise SandboxSecurityError(
            f"Compose build {label} {raw_path!r} escapes trusted root"
        ) from exc
    cur = root_resolved
    for part in Path(raw_path).parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            raise SandboxSecurityError(f"Compose build {label} traverses symlink: {raw_path!r}")


_DOCKERFILE_FROM_RE = re.compile(
    r"^\s*FROM\s+(?:--platform=\S+\s+)?(?P<img>\S+)(?:\s+AS\s+(?P<alias>\S+))?",
    re.IGNORECASE,
)


def _validate_dockerfile_pinned(df_path: Path, trusted_root: Path) -> None:
    resolved_root = trusted_root.resolve()
    resolved_df = df_path.resolve()
    try:
        resolved_df.relative_to(resolved_root)
    except ValueError as exc:
        raise SandboxSecurityError("Dockerfile escapes trusted root") from exc
    if df_path.is_symlink() or not resolved_df.is_file():
        raise SandboxSecurityError(f"Dockerfile must be a regular non-symlink file: {df_path}")

    stages: set[str] = {"scratch"}
    for raw_line in resolved_df.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _DOCKERFILE_FROM_RE.match(line)
        if not m:
            continue
        img = m.group("img")
        alias = m.group("alias")
        if img not in stages and not PINNED_IMAGE_DIGEST_RE.match(img):
            raise SandboxSecurityError(
                f"Dockerfile FROM image must be pinned by @sha256 digest: {img!r}"
            )
        if alias:
            stages.add(alias)


def _validate_source_service(
    svc_name: str,
    svc_cfg: Any,
    *,
    profile: RepositoryProfile,
    trusted_root: Path,
) -> None:
    if not isinstance(svc_cfg, dict):
        raise SandboxSecurityError(f"Compose service {svc_name!r} must be a mapping")
    compose_cfg = profile.compose
    assert compose_cfg is not None

    bad_keys = sorted(DISALLOWED_SERVICE_KEYS.intersection(svc_cfg.keys()))
    if bad_keys:
        raise SandboxSecurityError(f"Compose service {svc_name!r} uses disallowed keys: {bad_keys}")

    restart = svc_cfg.get("restart")
    if restart is not None and str(restart) != "no":
        raise SandboxSecurityError(
            f"Compose service {svc_name!r} restart policy must be omitted or 'no', got {restart!r}"
        )

    user = svc_cfg.get("user")
    if user is not None:
        user_str = str(user).strip()
        if user_str in ("0", "root", "0:0") or user_str.startswith(("0:", "root:")):
            raise SandboxSecurityError(
                f"Compose service {svc_name!r} must not declare root user {user!r}"
            )

    build_cfg = svc_cfg.get("build")
    image = svc_cfg.get("image")
    if build_cfg is not None:
        ctx = "."
        df: str | None = None
        if isinstance(build_cfg, str):
            ctx = build_cfg
            _validate_relative_build_path(build_cfg, trusted_root, "context")
        elif isinstance(build_cfg, dict):
            unsafe_bk = sorted(UNSAFE_BUILD_KEYS.intersection(build_cfg.keys()))
            if unsafe_bk:
                raise SandboxSecurityError(
                    f"Compose service {svc_name!r} build uses disallowed keys: {unsafe_bk}"
                )
            bnet = build_cfg.get("network")
            if bnet is not None and str(bnet) not in ("none", ""):
                raise SandboxSecurityError(
                    f"Compose service {svc_name!r} build.network must be 'none' or omitted"
                )
            ctx = str(build_cfg.get("context", "."))
            _validate_relative_build_path(ctx, trusted_root, "context")
            raw_df = build_cfg.get("dockerfile")
            if raw_df is not None:
                df = str(raw_df)
                _validate_relative_build_path(df, trusted_root, "dockerfile")
            if "dockerfile_inline" in build_cfg:
                raise SandboxSecurityError(
                    f"Compose service {svc_name!r} disallowed dockerfile_inline"
                )
        else:
            raise SandboxSecurityError(f"Compose service {svc_name!r} has invalid build config")
        df_candidate = trusted_root / ctx / (df or "Dockerfile")
        if df_candidate.exists() or df_candidate.is_symlink():
            _validate_dockerfile_pinned(df_candidate, trusted_root)
    else:
        if not isinstance(image, str) or not PINNED_IMAGE_DIGEST_RE.match(image.strip()):
            raise SandboxSecurityError(
                f"Compose service {svc_name!r} image must be pinned by @sha256 digest: {image!r}"
            )

    env_val = svc_cfg.get("environment")
    if isinstance(env_val, dict):
        bad_env = sorted(ALL_BLOCKED_ENV_KEYS.intersection(env_val.keys()))
        if bad_env:
            raise SandboxSecurityError(
                f"Compose service {svc_name!r} exposes prohibited env keys: {bad_env}"
            )
    elif isinstance(env_val, list):
        for item in env_val:
            key = str(item).split("=", 1)[0].strip()
            if key in ALL_BLOCKED_ENV_KEYS:
                raise SandboxSecurityError(
                    f"Compose service {svc_name!r} exposes prohibited env key: {key!r}"
                )

    ws_token = f"${{{compose_cfg.workspace_mount_env_var}}}"
    for vol in svc_cfg.get("volumes") or []:
        if isinstance(vol, str):
            parts = vol.split(":")
            src = parts[0].strip()
            if _is_forbidden_mount_target(src) or _is_forbidden_mount_target(
                parts[1] if len(parts) > 1 else ""
            ):
                raise SandboxSecurityError(
                    f"Compose service {svc_name!r} has forbidden mount {vol!r}"
                )
            if src == ws_token or (not src.startswith(("/", ".", "~", "$")) and "/" not in src):
                continue
            raise SandboxSecurityError(
                f"Compose service {svc_name!r} disallows host bind mount {vol!r}"
            )
        elif isinstance(vol, dict):
            vtype = str(vol.get("type", "volume"))
            src = str(vol.get("source", ""))
            tgt = str(vol.get("target", ""))
            if _is_forbidden_mount_target(src) or _is_forbidden_mount_target(tgt):
                raise SandboxSecurityError(
                    f"Compose service {svc_name!r} has forbidden volume mount {vol!r}"
                )
            if vtype == "bind" and src != ws_token:
                raise SandboxSecurityError(
                    f"Compose service {svc_name!r} disallows host bind {src!r}"
                )
            if vtype not in ("volume", "tmpfs", "bind"):
                raise SandboxSecurityError(
                    f"Compose service {svc_name!r} disallows volume type {vtype!r}"
                )
        else:
            raise SandboxSecurityError(f"Compose service {svc_name!r} invalid volume entry")


def validate_source_compose_yaml(
    raw: Any,
    *,
    profile: RepositoryProfile,
    trusted_root: Path,
) -> dict[str, Any]:
    """Validate untrusted-at-edge source Compose YAML before running docker compose."""
    if not isinstance(raw, dict):
        raise SandboxSecurityError("Compose YAML root must be a mapping")
    if profile.compose is None:
        raise SandboxSecurityError("Profile does not define compose configuration")

    if "include" in raw:
        raise SandboxSecurityError("Compose top-level 'include' is prohibited")
    if "name" in raw:
        raise SandboxSecurityError("Compose explicit top-level 'name' bypasses isolation")

    services = raw.get("services")
    if not isinstance(services, dict) or not services:
        raise SandboxSecurityError("Compose YAML must declare at least one service")
    if profile.compose.application_service not in services:
        raise SandboxSecurityError(
            f"Application service {profile.compose.application_service!r} missing from Compose"
        )

    for svc_name, svc_cfg in services.items():
        _validate_source_service(
            str(svc_name),
            svc_cfg,
            profile=profile,
            trusted_root=trusted_root,
        )

    for section in ("networks", "volumes", "secrets", "configs"):
        entries = raw.get(section)
        if entries is None:
            continue
        if not isinstance(entries, dict):
            raise SandboxSecurityError(f"Compose top-level {section!r} must be a mapping")
        for item_name, item_cfg in entries.items():
            if not isinstance(item_cfg, dict):
                continue
            if item_cfg.get("external"):
                raise SandboxSecurityError(
                    f"Compose {section}.{item_name} must not set external=true"
                )
            if "name" in item_cfg:
                raise SandboxSecurityError(
                    f"Compose {section}.{item_name} must not set explicit name"
                )
            if section == "networks" and "ipam" in item_cfg:
                raise SandboxSecurityError(
                    f"Compose network {item_name!r} static IPAM configuration is prohibited"
                )
    return raw


def validate_resolved_compose_config(
    resolved: dict[str, Any],
    *,
    expected_project: str,
    allowed_workspace_dir: Path,
    profile: RepositoryProfile,
) -> None:
    """Validate resolved `docker compose config --format json` before build or startup."""
    if str(resolved.get("name", "")) != expected_project:
        raise SandboxSecurityError(
            f"Resolved Compose project {resolved.get('name')!r} != expected {expected_project!r}"
        )

    ws_resolved = allowed_workspace_dir.resolve()
    services = resolved.get("services")
    if not isinstance(services, dict) or not services:
        raise SandboxSecurityError("Resolved Compose config has no services")

    for svc_name, svc_cfg in services.items():
        if not isinstance(svc_cfg, dict):
            raise SandboxSecurityError(f"Resolved service {svc_name!r} invalid")
        bad_keys = sorted(DISALLOWED_SERVICE_KEYS.intersection(svc_cfg.keys()))
        # docker compose config may normalize empty lists/dicts; inspect truthy security fields.
        for key in bad_keys:
            if svc_cfg.get(key):
                raise SandboxSecurityError(
                    f"Resolved service {svc_name!r} retained disallowed {key!r}"
                )
        if svc_cfg.get("restart") and str(svc_cfg.get("restart")) != "no":
            raise SandboxSecurityError(
                f"Resolved service {svc_name!r} invalid restart {svc_cfg.get('restart')!r}"
            )
        if "build" in svc_cfg:
            bcfg = svc_cfg.get("build")
            if not isinstance(bcfg, dict) or str(bcfg.get("network", "")) != "none":
                raise SandboxSecurityError(
                    f"Resolved service {svc_name!r} build must enforce network='none'"
                )
        else:
            img = str(svc_cfg.get("image", ""))
            if not PINNED_IMAGE_DIGEST_RE.match(img):
                raise SandboxSecurityError(
                    f"Resolved service {svc_name!r} image not pinned by @sha256: {img!r}"
                )
        if str(svc_cfg.get("pull_policy", "")) != "never":
            raise SandboxSecurityError(
                f"Resolved service {svc_name!r} must enforce pull_policy='never'"
            )
        env = svc_cfg.get("environment") or {}
        if isinstance(env, dict):
            bad_env = sorted(ALL_BLOCKED_ENV_KEYS.intersection(env.keys()))
            if bad_env:
                raise SandboxSecurityError(
                    f"Resolved service {svc_name!r} exposes prohibited env: {bad_env}"
                )
        for vol in svc_cfg.get("volumes") or []:
            if not isinstance(vol, dict):
                raise SandboxSecurityError(f"Unexpected non-dict resolved volume in {svc_name!r}")
            vtype = vol.get("type")
            src = str(vol.get("source", ""))
            tgt = str(vol.get("target", ""))
            if _is_forbidden_mount_target(src) or _is_forbidden_mount_target(tgt):
                raise SandboxSecurityError(
                    f"Resolved service {svc_name!r} mounts forbidden path {vol!r}"
                )
            if vtype == "bind":
                src_path = Path(src).resolve()
                if src_path != ws_resolved and not src_path.is_relative_to(ws_resolved):
                    raise SandboxSecurityError(
                        f"Resolved service {svc_name!r} bind mount {src!r} outside {ws_resolved}"
                    )

    networks = resolved.get("networks") or {}
    if not isinstance(networks, dict) or not networks:
        raise SandboxSecurityError("Resolved Compose config must define isolated internal network")
    for net_name, net_cfg in networks.items():
        if not isinstance(net_cfg, dict):
            raise SandboxSecurityError(f"Resolved network {net_name!r} invalid")
        if net_cfg.get("external"):
            raise SandboxSecurityError(f"Resolved network {net_name!r} must not be external")
        if not profile.network.allow_egress_in_runtime and not net_cfg.get("internal"):
            raise SandboxSecurityError(
                f"Resolved runtime network {net_name!r} must enforce internal=true"
            )

    volumes = resolved.get("volumes") or {}
    if isinstance(volumes, dict):
        for vol_name, vol_cfg in volumes.items():
            if isinstance(vol_cfg, dict) and vol_cfg.get("external"):
                raise SandboxSecurityError(f"Resolved volume {vol_name!r} must not be external")


def _parse_env_template(raw_text: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for idx, line in enumerate(raw_text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            raise SandboxSecurityError(f"Invalid line {idx} in compose env_template")
        key, val = stripped.split("=", 1)
        key = key.strip()
        val = val.strip().strip("'\"")
        if not SAFE_CONTAINER_ENV_KEY_RE.match(key):
            raise SandboxSecurityError(f"Invalid env key {key!r} in compose env_template")
        if key in ALL_BLOCKED_ENV_KEYS:
            raise SandboxSecurityError(f"Blocked env key {key!r} in compose env_template")
        if "${" in val or "\x00" in val:
            raise SandboxSecurityError(f"Unsafe interpolation/null in env_template key {key!r}")
        parsed[key] = val
    return parsed


class ComposeSandboxRunner:
    """Attempt-scoped Docker Compose lifecycle manager preserving non-interference."""

    def __init__(
        self,
        *,
        docker_bin: str = "docker",
        container_uid_gid: str | None = None,
        artifacts_root: Path | None = None,
    ) -> None:
        self._docker_bin = docker_bin
        self._docker_runner = DockerSandboxRunner(
            docker_bin=docker_bin, container_uid_gid=container_uid_gid
        )
        self._artifacts_root = artifacts_root.resolve() if artifacts_root is not None else None

    @property
    def docker_runner(self) -> DockerSandboxRunner:
        return self._docker_runner

    def check_available(self) -> str:
        docker_ver = self._docker_runner.check_available()
        proc = subprocess.run(
            [self._docker_bin, "compose", "version", "--short"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            raise SandboxError(f"Docker Compose unavailable: {proc.stderr.strip()}")
        return f"{docker_ver} (compose {proc.stdout.strip()})"

    def check_setup_network_policy(self, profile: RepositoryProfile) -> None:
        """Enforce NetworkPolicy: never permit unfilterable unrestricted setup egress."""
        if profile.network.allow_egress_in_setup:
            raise SandboxSecurityError(
                "Approved-host setup egress filtering cannot be enforced by unprivileged Docker "
                "Compose; configure prebuilt pinned images / cached dependencies with "
                "network.allow_egress_in_setup=false"
            )

    def _run_compose(
        self,
        argv: list[str],
        *,
        project_name: str,
        project_dir: Path,
        compose_file: Path | None = None,
        override_file: Path | None = None,
        env_file: Path | None = None,
        timeout_seconds: int = 120,
    ) -> subprocess.CompletedProcess[bytes]:
        cmd = [
            self._docker_bin,
            "compose",
            "--project-directory",
            str(project_dir),
            "-p",
            project_name,
        ]
        if compose_file is not None:
            cmd.extend(["-f", str(compose_file)])
        if override_file is not None:
            cmd.extend(["-f", str(override_file)])
        if env_file is not None:
            cmd.extend(["--env-file", str(env_file)])
        cmd.extend(argv)
        try:
            return subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": os.environ.get("HOME", "/tmp"),
                    "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG", ""),
                },
            )
        except subprocess.TimeoutExpired as exc:
            raise SandboxError(
                f"docker compose {argv[:2]} timed out after {timeout_seconds}s"
            ) from exc
        except OSError as exc:
            raise SandboxError(f"Failed executing docker compose: {exc}") from exc

    def _resolve_trusted_asset(
        self,
        *,
        rel_path: str,
        search_roots: Iterable[Path],
        expected_sha256: str | None,
        label: str,
    ) -> tuple[Path, bytes, str]:
        validate_relative_path(rel_path, label)
        for base in search_roots:
            base_resolved = base.resolve()
            candidate = base_resolved / rel_path
            if not (candidate.exists() or candidate.is_symlink()):
                continue
            cur = base_resolved
            for part in Path(rel_path).parts:
                cur = cur / part
                if cur.is_symlink():
                    raise SandboxSecurityError(f"Trusted {label} traverses symlink: {rel_path}")
            resolved = candidate.resolve()
            try:
                resolved.relative_to(base_resolved)
            except ValueError as exc:
                raise SandboxSecurityError(f"Trusted {label} escaped root: {rel_path}") from exc
            if not resolved.is_file():
                raise SandboxSecurityError(f"Trusted {label} is not a file: {rel_path}")
            data = resolved.read_bytes()
            actual_sha = hashlib.sha256(data).hexdigest()
            if expected_sha256 is not None and expected_sha256 != actual_sha:
                raise SandboxSecurityError(
                    f"Trusted {label} SHA-256 mismatch: "
                    f"expected {expected_sha256}, got {actual_sha}"
                )
            return base_resolved, data, actual_sha
        raise SandboxSecurityError(f"Trusted {label} {rel_path!r} not found in approved roots")

    def _build_override_yaml(
        self,
        *,
        source_raw: dict[str, Any],
        run_id: str,
        generation: int,
        role: str,
        project_name: str,
        workspace_dir: Path,
        read_only_workspace: bool,
        profile: RepositoryProfile,
    ) -> dict[str, Any]:
        limits = profile.limits
        labels = {
            "orrry.managed": "true",
            "orrry.run_id": run_id,
            "orrry.generation": str(generation),
            "orrry.role": role,
            "orrry.compose_project": project_name,
        }
        services_override: dict[str, Any] = {}
        app_svc = profile.compose.application_service if profile.compose else None
        for svc_name, svc_cfg in (source_raw.get("services") or {}).items():
            svc_ov: dict[str, Any] = {
                "labels": dict(labels),
                "pull_policy": "never",
                "security_opt": ["no-new-privileges:true"],
                "pids_limit": limits.pids_limit,
                "mem_limit": f"{limits.memory_mb}m",
                "cpus": limits.cpu_cores,
                "restart": "no",
            }
            if isinstance(svc_cfg, dict) and "build" in svc_cfg:
                svc_ov["build"] = {"network": "none"}
            if svc_name == app_svc or (isinstance(svc_cfg, dict) and "user" in svc_cfg):
                svc_ov["cap_drop"] = ["ALL"]
            if svc_name == app_svc and isinstance(svc_cfg, dict) and "user" not in svc_cfg:
                svc_ov["user"] = self._docker_runner.container_uid_gid
            if svc_name == app_svc and read_only_workspace and profile.compose is not None:
                svc_ov["volumes"] = [
                    {
                        "type": "bind",
                        "source": str(workspace_dir.resolve()),
                        "target": profile.compose.workspace_workdir,
                        "read_only": True,
                    }
                ]
            services_override[str(svc_name)] = svc_ov

        raw_networks = source_raw.get("networks")
        net_names = (
            list(raw_networks.keys())
            if isinstance(raw_networks, dict) and raw_networks
            else ["default"]
        )
        networks_override = {str(n): {"internal": True, "labels": dict(labels)} for n in net_names}

        raw_volumes = source_raw.get("volumes")
        volumes_override: dict[str, Any] = {}
        if isinstance(raw_volumes, dict):
            for v_name in raw_volumes:
                volumes_override[str(v_name)] = {"labels": dict(labels)}

        out: dict[str, Any] = {
            "services": services_override,
            "networks": networks_override,
        }
        if volumes_override:
            out["volumes"] = volumes_override
        return out

    def _update_ownership_state(
        self,
        ownership_file: Path,
        state: Literal["allocated", "up", "torn_down"],
    ) -> None:
        if not ownership_file.exists():
            return
        record = ComposeOwnershipRecord.model_validate_json(
            ownership_file.read_text(encoding="utf-8")
        )
        updated = record.model_copy(update={"state": state})
        _atomic_write_text(ownership_file, updated.model_dump_json(indent=2), mode=0o600)

    def prepare_stack(
        self,
        *,
        run_id: str,
        generation: int = 1,
        role: str,
        workspace_dir: Path,
        runtime_dir: Path,
        profile: RepositoryProfile,
        trusted_compose_roots: Iterable[Path],
        read_only_workspace: bool = False,
        extra_env: Mapping[str, str] | None = None,
    ) -> PreparedComposeStack:
        """Validate source + resolved Compose specs and persist ownership before creation."""
        if profile.sandbox_mode != "compose" or profile.compose is None:
            raise SandboxSecurityError("prepare_stack requires a compose-mode RepositoryProfile")
        safe_run = validate_safe_identifier(run_id, "run_id")
        safe_gen = _validate_generation(generation) or 1
        self.check_available()
        self.check_setup_network_policy(profile)

        compose_cfg = profile.compose
        ws_resolved = workspace_dir.resolve()
        trusted_root, compose_bytes, compose_sha = self._resolve_trusted_asset(
            rel_path=compose_cfg.compose_file,
            search_roots=trusted_compose_roots,
            expected_sha256=compose_cfg.compose_file_sha256,
            label="compose_file",
        )
        try:
            source_raw = yaml.safe_load(compose_bytes.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise SandboxSecurityError(f"Malformed Compose YAML: {exc}") from exc

        validate_source_compose_yaml(source_raw, profile=profile, trusted_root=trusted_root)

        env_vars: dict[str, str] = {}
        env_template_sha: str | None = None
        if compose_cfg.env_template is not None:
            _, env_bytes, env_template_sha = self._resolve_trusted_asset(
                rel_path=compose_cfg.env_template,
                search_roots=trusted_compose_roots,
                expected_sha256=compose_cfg.env_template_sha256,
                label="env_template",
            )
            env_vars.update(_parse_env_template(env_bytes.decode("utf-8")))

        env_vars.update(compose_cfg.env_overrides)
        if extra_env:
            for k, v in extra_env.items():
                if not SAFE_CONTAINER_ENV_KEY_RE.match(k) or k in ALL_BLOCKED_ENV_KEYS:
                    raise SandboxSecurityError(f"Disallowed runtime env key {k!r}")
                env_vars[k] = v

        env_vars[compose_cfg.workspace_mount_env_var] = str(ws_resolved)
        env_vars["ORRRY_WORKSPACE_MODE"] = "ro" if read_only_workspace else "rw"

        project_name = derive_compose_project_name(safe_run, generation=safe_gen, role=role)
        rt_dir = runtime_dir.resolve()
        rt_dir.mkdir(parents=True, exist_ok=True)
        compose_copy = rt_dir / "compose.yml"
        override_path = rt_dir / "orrry.override.yml"
        env_path = rt_dir / "sandbox.env"

        ownership_base = (
            self._artifacts_root / safe_run / "attempts" / str(safe_gen) / "compose_projects"
            if self._artifacts_root is not None
            else rt_dir
        )
        ownership_file = ownership_base / f"{project_name}.json"

        _atomic_write_text(compose_copy, compose_bytes.decode("utf-8"), mode=0o600)
        override_data = self._build_override_yaml(
            source_raw=source_raw,
            run_id=safe_run,
            generation=safe_gen,
            role=role,
            project_name=project_name,
            workspace_dir=ws_resolved,
            read_only_workspace=read_only_workspace,
            profile=profile,
        )
        _atomic_write_text(
            override_path,
            yaml.safe_dump(override_data, sort_keys=False),
            mode=0o600,
        )
        env_lines = [f"{k}={v}" for k, v in sorted(env_vars.items())]
        _atomic_write_text(env_path, "\n".join(env_lines) + "\n", mode=0o600)

        # Persist deterministic ownership BEFORE invoking compose config/build/up.
        ownership = ComposeOwnershipRecord(
            run_id=safe_run,
            generation=safe_gen,
            role=role,
            project_name=project_name,
            compose_file_sha256=compose_sha,
            env_template_sha256=env_template_sha,
            workspace_dir=str(ws_resolved),
            state="allocated",
            created_at_utc=datetime.now(UTC).isoformat(),
        )
        _atomic_write_text(ownership_file, ownership.model_dump_json(indent=2), mode=0o600)

        cfg_proc = self._run_compose(
            ["config", "--format", "json"],
            project_name=project_name,
            project_dir=trusted_root,
            compose_file=compose_copy,
            override_file=override_path,
            env_file=env_path,
            timeout_seconds=30,
        )
        if cfg_proc.returncode != 0:
            raise SandboxSecurityError(
                f"docker compose config failed: {cfg_proc.stderr.decode('utf-8', errors='replace')}"
            )
        try:
            resolved_cfg = json.loads(cfg_proc.stdout.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise SandboxSecurityError(f"Invalid docker compose config JSON: {exc}") from exc

        validate_resolved_compose_config(
            resolved_cfg,
            expected_project=project_name,
            allowed_workspace_dir=ws_resolved,
            profile=profile,
        )

        secret_vals = [v for k, v in env_vars.items() if k in profile.secret_refs and v]
        return PreparedComposeStack(
            run_id=safe_run,
            generation=safe_gen,
            role=role,
            project_name=project_name,
            workspace_dir=str(ws_resolved),
            runtime_dir=str(rt_dir),
            compose_file=str(compose_copy),
            override_file=str(override_path),
            env_file=str(env_path),
            ownership_file=str(ownership_file),
            compose_file_sha256=compose_sha,
            env_template_sha256=env_template_sha,
            application_service=compose_cfg.application_service,
            workspace_workdir=compose_cfg.workspace_workdir,
            secrets_in_env=secret_vals,
        )

    def _exec_stack_command(
        self,
        stack: PreparedComposeStack,
        *,
        service: str,
        command_argv: list[str],
        timeout_seconds: int,
        secrets_to_redact: Iterable[str] = (),
        max_output_bytes: int = 65536,
        check_nonzero: bool = False,
        stage_label: str = "command",
    ) -> CommandOutput:
        all_secrets = [*stack.secrets_in_env, *secrets_to_redact]
        cmd = [
            self._docker_bin,
            "compose",
            "-p",
            stack.project_name,
            "-f",
            stack.compose_file,
            "-f",
            stack.override_file,
            "--env-file",
            stack.env_file,
            "exec",
            "-T",
        ]
        if service == stack.application_service:
            cmd.extend(["-w", stack.workspace_workdir])
        cmd.extend([service, *command_argv])
        started = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
            )
            elapsed = time.monotonic() - started
            stdout, out_trunc = truncate_and_redact_output(
                proc.stdout, max_bytes=max_output_bytes, secrets=all_secrets
            )
            stderr, err_trunc = truncate_and_redact_output(
                proc.stderr, max_bytes=max_output_bytes, secrets=all_secrets
            )
            out = CommandOutput(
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
            stdout, out_trunc = truncate_and_redact_output(
                exc.stdout, max_bytes=max_output_bytes, secrets=all_secrets
            )
            stderr, err_trunc = truncate_and_redact_output(
                exc.stderr, max_bytes=max_output_bytes, secrets=all_secrets
            )
            out = CommandOutput(
                argv=list(command_argv),
                exit_code=124,
                stdout=stdout,
                stderr=stderr,
                duration_seconds=elapsed,
                timed_out=True,
                truncated=out_trunc or err_trunc,
            )
        if check_nonzero and (out.exit_code != 0 or out.timed_out):
            raise SandboxError(
                f"Compose {stage_label} failed in {service} "
                f"(exit={out.exit_code}, timed_out={out.timed_out}): "
                f"{out.stderr or out.stdout}"
            )
        return out

    def _wait_for_readiness_checks(
        self,
        stack: PreparedComposeStack,
        checks: list[ComposeReadinessCheck],
        *,
        secrets_to_redact: Iterable[str] = (),
    ) -> None:
        for chk in checks:
            deadline = time.monotonic() + float(chk.timeout_seconds)
            last_detail = ""
            while True:
                if chk.command is not None:
                    out = self._exec_stack_command(
                        stack,
                        service=chk.service,
                        command_argv=chk.command,
                        timeout_seconds=max(2, min(15, chk.timeout_seconds)),
                        secrets_to_redact=secrets_to_redact,
                    )
                    if out.exit_code == 0 and not out.timed_out:
                        break
                    last_detail = out.stderr or out.stdout or f"exit={out.exit_code}"
                elif chk.use_compose_healthcheck:
                    ps_proc = self._run_compose(
                        ["ps", "--format", "json", chk.service],
                        project_name=stack.project_name,
                        project_dir=Path(stack.runtime_dir),
                        compose_file=Path(stack.compose_file),
                        override_file=Path(stack.override_file),
                        env_file=Path(stack.env_file),
                        timeout_seconds=15,
                    )
                    raw_ps = ps_proc.stdout.decode("utf-8", errors="replace").strip()
                    healthy = False
                    for line in raw_ps.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            item = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        items = item if isinstance(item, list) else [item]
                        for row in items:
                            if row.get("Service") == chk.service and (
                                row.get("Health") == "healthy"
                                or (row.get("State") == "running" and not row.get("Health"))
                            ):
                                healthy = True
                                break
                    if healthy:
                        break
                    last_detail = raw_ps or ps_proc.stderr.decode("utf-8", errors="replace")

                if time.monotonic() >= deadline:
                    raise SandboxError(
                        f"Compose service {chk.service!r} failed readiness check within "
                        f"{chk.timeout_seconds}s: {last_detail}"
                    )
                time.sleep(min(chk.interval_seconds, max(0.05, deadline - time.monotonic())))

    def up_and_bootstrap(
        self,
        stack: PreparedComposeStack,
        *,
        profile: RepositoryProfile,
        include_setup: bool = False,
        secrets_to_redact: Iterable[str] = (),
        max_output_bytes: int = 65536,
    ) -> None:
        """Start stack, verify dependencies ready, and run approved migrations/seeds/start."""
        assert profile.compose is not None
        compose_cfg = profile.compose
        self._update_ownership_state(Path(stack.ownership_file), "up")
        try:
            source_raw = yaml.safe_load(Path(stack.compose_file).read_text(encoding="utf-8"))
            has_build = any(
                isinstance(sc, dict) and "build" in sc
                for sc in (source_raw.get("services") or {}).values()
            )
            if has_build:
                build_proc = self._run_compose(
                    ["build"],
                    project_name=stack.project_name,
                    project_dir=Path(stack.workspace_dir),
                    compose_file=Path(stack.compose_file),
                    override_file=Path(stack.override_file),
                    env_file=Path(stack.env_file),
                    timeout_seconds=profile.limits.default_command_timeout_seconds,
                )
                if build_proc.returncode != 0:
                    raise SandboxError(
                        "docker compose build failed: "
                        f"{build_proc.stderr.decode('utf-8', errors='replace')}"
                    )

            up_proc = self._run_compose(
                ["up", "-d", "--no-build"],
                project_name=stack.project_name,
                project_dir=Path(stack.workspace_dir),
                compose_file=Path(stack.compose_file),
                override_file=Path(stack.override_file),
                env_file=Path(stack.env_file),
                timeout_seconds=min(180, profile.limits.default_command_timeout_seconds),
            )
            if up_proc.returncode != 0:
                raise SandboxError(
                    f"docker compose up failed: {up_proc.stderr.decode('utf-8', errors='replace')}"
                )

            dep_checks = [
                c
                for c in compose_cfg.readiness_checks
                if c.service != compose_cfg.application_service
            ]
            app_checks = [
                c
                for c in compose_cfg.readiness_checks
                if c.service == compose_cfg.application_service
            ]
            if dep_checks:
                self._wait_for_readiness_checks(
                    stack, dep_checks, secrets_to_redact=secrets_to_redact
                )

            if include_setup:
                for argv in compose_cfg.setup_commands:
                    self._exec_stack_command(
                        stack,
                        service=compose_cfg.application_service,
                        command_argv=argv,
                        timeout_seconds=profile.limits.default_command_timeout_seconds,
                        secrets_to_redact=secrets_to_redact,
                        max_output_bytes=max_output_bytes,
                        check_nonzero=True,
                        stage_label="setup",
                    )

            for argv in compose_cfg.migration_commands:
                self._exec_stack_command(
                    stack,
                    service=compose_cfg.application_service,
                    command_argv=argv,
                    timeout_seconds=profile.limits.default_command_timeout_seconds,
                    secrets_to_redact=secrets_to_redact,
                    max_output_bytes=max_output_bytes,
                    check_nonzero=True,
                    stage_label="migration",
                )

            for argv in compose_cfg.seed_commands:
                self._exec_stack_command(
                    stack,
                    service=compose_cfg.application_service,
                    command_argv=argv,
                    timeout_seconds=profile.limits.default_command_timeout_seconds,
                    secrets_to_redact=secrets_to_redact,
                    max_output_bytes=max_output_bytes,
                    check_nonzero=True,
                    stage_label="seed",
                )

            for argv in compose_cfg.start_service_commands:
                self._exec_stack_command(
                    stack,
                    service=compose_cfg.application_service,
                    command_argv=argv,
                    timeout_seconds=profile.limits.default_command_timeout_seconds,
                    secrets_to_redact=secrets_to_redact,
                    max_output_bytes=max_output_bytes,
                    check_nonzero=True,
                    stage_label="start_service",
                )

            if app_checks:
                self._wait_for_readiness_checks(
                    stack, app_checks, secrets_to_redact=secrets_to_redact
                )
        except Exception:
            self.down_stack(stack, best_effort=True)
            raise

    def exec_in_application(
        self,
        stack: PreparedComposeStack,
        *,
        command_argv: list[str],
        profile: RepositoryProfile,
        timeout_seconds: int | None = None,
        secrets_to_redact: Iterable[str] = (),
        max_output_bytes: int = 65536,
    ) -> CommandOutput:
        """Execute command inside the prepared Compose application service."""
        effective_timeout = (
            profile.limits.default_command_timeout_seconds
            if timeout_seconds is None
            else timeout_seconds
        )
        return self._exec_stack_command(
            stack,
            service=stack.application_service,
            command_argv=command_argv,
            timeout_seconds=effective_timeout,
            secrets_to_redact=secrets_to_redact,
            max_output_bytes=max_output_bytes,
        )

    def run_profile_check_in_stack(
        self,
        stack: PreparedComposeStack,
        *,
        profile: RepositoryProfile,
        check_name: str,
        secrets_to_redact: Iterable[str] = (),
        max_output_bytes: int = 65536,
    ) -> CommandOutput:
        """Execute a trusted profile check against the running Compose application stack."""
        check: CheckConfig | None = next(
            (c for c in profile.checks if c.name == check_name),
            None,
        )
        if check is None:
            raise SandboxSecurityError(
                f"Check {check_name!r} is not configured in profile {profile.repository_id!r}"
            )
        return self.exec_in_application(
            stack,
            command_argv=check.argv,
            profile=profile,
            timeout_seconds=check.timeout_seconds,
            secrets_to_redact=secrets_to_redact,
            max_output_bytes=max_output_bytes,
        )

    def is_stack_running(self, stack: PreparedComposeStack) -> bool:
        """Return True if the stack's application service container is running."""
        proc = self._run_compose(
            ["ps", "--status", "running", "-q", stack.application_service],
            project_name=stack.project_name,
            project_dir=Path(stack.runtime_dir),
            compose_file=Path(stack.compose_file),
            override_file=Path(stack.override_file),
            env_file=Path(stack.env_file),
            timeout_seconds=15,
        )
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def down_stack(self, stack: PreparedComposeStack, *, best_effort: bool = False) -> None:
        """Tear down Compose stack containers, networks, and mutable volumes."""
        proc = self._run_compose(
            ["down", "--volumes", "--remove-orphans", "--timeout", "10"],
            project_name=stack.project_name,
            project_dir=Path(stack.runtime_dir),
            compose_file=Path(stack.compose_file),
            override_file=Path(stack.override_file),
            env_file=Path(stack.env_file),
            timeout_seconds=60,
        )
        if proc.returncode != 0 and not best_effort:
            raise SandboxError(
                f"Failed tearing down Compose project {stack.project_name!r}: "
                f"{proc.stderr.decode('utf-8', errors='replace')}"
            )
        self._remove_project_resources(stack.project_name)
        if proc.returncode == 0:
            self._update_ownership_state(Path(stack.ownership_file), "torn_down")

    def _discover_recorded_projects(
        self,
        *,
        run_id: str | None = None,
        generation: int | None = None,
    ) -> list[ComposeOwnershipRecord]:
        if self._artifacts_root is None or not self._artifacts_root.exists():
            return []
        run_dirs = (
            [self._artifacts_root / validate_safe_identifier(run_id, "run_id")]
            if run_id is not None
            else [p for p in self._artifacts_root.iterdir() if p.is_dir()]
        )
        records: list[ComposeOwnershipRecord] = []
        for rdir in run_dirs:
            attempts_dir = rdir / "attempts"
            if not attempts_dir.is_dir():
                continue
            gen_dirs = (
                [attempts_dir / str(generation)]
                if generation is not None
                else [p for p in attempts_dir.iterdir() if p.is_dir()]
            )
            for gdir in gen_dirs:
                proj_dir = gdir / "compose_projects"
                if not proj_dir.is_dir():
                    continue
                for rec_file in sorted(proj_dir.glob("*.json")):
                    try:
                        records.append(
                            ComposeOwnershipRecord.model_validate_json(
                                rec_file.read_text(encoding="utf-8")
                            )
                        )
                    except Exception:
                        continue
        return records

    def _list_project_resources(
        self,
        resource_kind: Literal["containers", "networks", "volumes"],
        filter_args: list[str],
    ) -> list[str]:
        if resource_kind == "containers":
            cmd = ["ps", "-a", *filter_args, "--format", "{{.Names}}"]
        elif resource_kind == "networks":
            cmd = ["network", "ls", *filter_args, "--format", "{{.Name}}"]
        else:
            cmd = ["volume", "ls", *filter_args, "--format", "{{.Name}}"]
        proc = self._docker_runner._run_docker_cli(cmd, timeout_seconds=15)
        if proc.returncode != 0:
            raise SandboxError(f"Failed listing Docker {resource_kind}: {proc.stderr.strip()}")
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    def _remove_project_resources(self, project_name: str) -> list[str]:
        removed: list[str] = []
        for label_key in ("orrry.compose_project", "com.docker.compose.project"):
            filt = ["--filter", f"label={label_key}={project_name}"]
            containers = self._list_project_resources("containers", filt)
            if containers:
                proc = self._docker_runner._run_docker_cli(
                    ["rm", "-f", *containers], timeout_seconds=30
                )
                if proc.returncode != 0:
                    raise SandboxError(
                        f"Failed removing containers for {project_name}: {proc.stderr.strip()}"
                    )
                removed.extend(containers)
            networks = self._list_project_resources("networks", filt)
            if networks:
                proc = self._docker_runner._run_docker_cli(
                    ["network", "rm", *networks], timeout_seconds=30
                )
                if proc.returncode != 0:
                    raise SandboxError(
                        f"Failed removing networks for {project_name}: {proc.stderr.strip()}"
                    )
                removed.extend(networks)
            volumes = self._list_project_resources("volumes", filt)
            if volumes:
                proc = self._docker_runner._run_docker_cli(
                    ["volume", "rm", "-f", *volumes], timeout_seconds=30
                )
                if proc.returncode != 0:
                    raise SandboxError(
                        f"Failed removing volumes for {project_name}: {proc.stderr.strip()}"
                    )
                removed.extend(volumes)
        img_proc = self._docker_runner._run_docker_cli(
            ["images", "--filter", f"reference={project_name}-*", "-q"], timeout_seconds=15
        )
        if img_proc.returncode == 0:
            built_ids = [line.strip() for line in img_proc.stdout.splitlines() if line.strip()]
            if built_ids:
                self._docker_runner._run_docker_cli(
                    ["image", "rm", "-f", *built_ids], timeout_seconds=30
                )
                removed.extend(built_ids)
        return removed

    def cleanup_compose_projects(
        self,
        run_id: str | None = None,
        *,
        generation: int | None = None,
    ) -> list[str]:
        """Remove attempt-scoped Compose project containers, networks, and volumes."""
        removed: list[str] = []
        safe_gen = _validate_generation(generation)
        filt = ["--filter", "label=orrry.managed=true"]
        if run_id is not None:
            safe_run = validate_safe_identifier(run_id, "run_id")
            filt.extend(["--filter", f"label=orrry.run_id={safe_run}"])
        if safe_gen is not None:
            filt.extend(["--filter", f"label=orrry.generation={safe_gen}"])

        projects: set[str] = {
            rec.project_name
            for rec in self._discover_recorded_projects(run_id=run_id, generation=safe_gen)
        }
        proc = self._docker_runner._run_docker_cli(
            ["ps", "-a", *filt, "--format", '{{.Label "orrry.compose_project"}}'],
            timeout_seconds=15,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if line.strip():
                    projects.add(line.strip())

        for project_name in sorted(projects):
            removed.extend(self._remove_project_resources(project_name))

        volumes = self._list_project_resources("volumes", filt)
        if volumes:
            proc_v = self._docker_runner._run_docker_cli(
                ["volume", "rm", "-f", *volumes], timeout_seconds=30
            )
            if proc_v.returncode != 0:
                raise SandboxError(f"Failed removing managed volumes {volumes}: {proc_v.stderr}")
            removed.extend(volumes)

        if self._artifacts_root is not None:
            for rec in self._discover_recorded_projects(run_id=run_id, generation=safe_gen):
                rec_path = (
                    self._artifacts_root
                    / rec.run_id
                    / "attempts"
                    / str(rec.generation)
                    / "compose_projects"
                    / f"{rec.project_name}.json"
                )
                self._update_ownership_state(rec_path, "torn_down")
        return removed

    def cleanup_orphans(
        self,
        run_id: str | None = None,
        *,
        generation: int | None = None,
    ) -> list[str]:
        """Clean up attempt-scoped containers, networks, and Compose volumes."""
        removed = self._docker_runner.cleanup_orphans(run_id, generation=generation)
        removed.extend(self.cleanup_compose_projects(run_id, generation=generation))
        return removed

    def verify_no_compose_orphans(
        self,
        run_id: str | None = None,
        *,
        generation: int | None = None,
        check_managed_volumes: bool = True,
    ) -> None:
        """Fail closed if any Compose project resources or managed volumes linger."""
        safe_gen = _validate_generation(generation)
        if check_managed_volumes:
            vol_kwargs: dict[str, Any] = {"run_id": run_id}
            if safe_gen is not None:
                vol_kwargs["generation"] = safe_gen
            leftover_vols = self._docker_runner.list_managed_volumes(**vol_kwargs)
            if leftover_vols:
                raise SandboxSecurityError(
                    f"Orphaned managed Compose volumes remain: {leftover_vols}"
                )
        for rec in self._discover_recorded_projects(run_id=run_id, generation=safe_gen):
            for label_key in ("orrry.compose_project", "com.docker.compose.project"):
                pfilt = ["--filter", f"label={label_key}={rec.project_name}"]
                c = self._list_project_resources("containers", pfilt)
                n = self._list_project_resources("networks", pfilt)
                v = self._list_project_resources("volumes", pfilt)
                if c or n or v:
                    raise SandboxSecurityError(
                        f"Orphaned Compose resources remain for {rec.project_name}: "
                        f"containers={c}, networks={n}, volumes={v}"
                    )

    def verify_no_orphans(
        self,
        run_id: str | None = None,
        *,
        generation: int | None = None,
    ) -> None:
        """Fail closed if any attempt-scoped Compose containers, networks, or volumes remain."""
        self._docker_runner.verify_no_orphans(run_id, generation=generation)
        self.verify_no_compose_orphans(run_id, generation=generation)
