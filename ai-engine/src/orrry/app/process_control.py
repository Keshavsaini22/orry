"""Linux process-group and systemd user-scope containment helpers."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field


class SpawnedProcessLike(Protocol):
    """Minimal process handle interface shared by multiprocessing and Popen adapters."""

    @property
    def pid(self) -> int | None: ...

    @property
    def exitcode(self) -> int | None: ...

    def is_alive(self) -> bool: ...

    def join(self, timeout: float | None = None) -> None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...


class PopenProcessAdapter:
    """Adapter presenting `subprocess.Popen` through the `SpawnedProcessLike` interface."""

    def __init__(self, popen: subprocess.Popen[bytes] | subprocess.Popen[str]) -> None:
        self._popen = popen

    @property
    def pid(self) -> int | None:
        return self._popen.pid

    @property
    def exitcode(self) -> int | None:
        return self._popen.poll()

    def is_alive(self) -> bool:
        return self._popen.poll() is None

    def join(self, timeout: float | None = None) -> None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._popen.wait(timeout=timeout)

    def terminate(self) -> None:
        if self.is_alive():
            self._popen.terminate()

    def kill(self) -> None:
        if self.is_alive():
            self._popen.kill()


class ContainmentCapabilities(BaseModel):
    """Observed host OS process/cgroup isolation capabilities for worker execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    os_setsid_supported: bool
    cgroup_v2_mounted: bool
    systemd_user_scope_available: bool
    current_cgroup_path: str | None = None
    running_under_systemd_unit: bool = False
    containment_mode: str = "process_group_only"
    unattended_recovery_safe: bool = False
    limitations: list[str] = Field(default_factory=list)


def derive_worker_scope_unit(run_id: str, execution_generation: int) -> str:
    """Derive a deterministic valid systemd scope unit name for one attempt."""
    if execution_generation < 1:
        raise ValueError(f"execution_generation must be >= 1, got {execution_generation}")
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", run_id).strip("-.")[:24] or "run"
    digest = hashlib.sha256(f"{run_id}:{execution_generation}".encode()).hexdigest()[:12]
    return f"orrry-w-{cleaned}-{digest}-g{execution_generation}.scope"


def read_current_cgroup_path() -> str | None:
    """Read the current process's unified cgroup v2 path from `/proc/self/cgroup`."""
    proc_cgroup = Path("/proc/self/cgroup")
    if not proc_cgroup.is_file():
        return None
    try:
        for line in proc_cgroup.read_text(encoding="utf-8").splitlines():
            parts = line.split(":", 2)
            if len(parts) == 3 and parts[2]:
                return parts[2]
    except OSError:
        return None
    return None


def verify_current_cgroup_scope(expected_scope_unit: str) -> str:
    """Fail closed if this worker process is not inside its expected systemd cgroup scope."""
    cgroup_path = read_current_cgroup_path()
    if not cgroup_path:
        raise RuntimeError(
            f"Cannot verify cgroup scope {expected_scope_unit!r}: /proc/self/cgroup unavailable"
        )
    actual_leaf = Path(cgroup_path).name
    if actual_leaf != expected_scope_unit:
        raise RuntimeError(
            f"Worker expected systemd scope {expected_scope_unit!r}, "
            f"but current cgroup is {cgroup_path!r}"
        )
    return cgroup_path


def _is_cgroup_v2_mounted() -> bool:
    if Path("/sys/fs/cgroup/cgroup.controllers").is_file():
        return True
    mounts = Path("/proc/mounts")
    if not mounts.is_file():
        return False
    try:
        return " cgroup2 " in mounts.read_text(encoding="utf-8")
    except OSError:
        return False


def _probe_systemd_user_scope() -> bool:
    systemd_run = shutil.which("systemd-run")
    systemctl = shutil.which("systemctl")
    if not systemd_run or not systemctl:
        return False
    try:
        proc = subprocess.run(
            [systemd_run, "--user", "--scope", "--quiet", "true"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def detect_containment_capabilities(
    *,
    probe_systemd: bool = True,
    prefer_systemd_scope: bool = True,
) -> ContainmentCapabilities:
    """Inspect Linux cgroup/systemd/session support and report honest containment boundaries."""
    cgroup_v2 = _is_cgroup_v2_mounted()
    cgroup_path = read_current_cgroup_path()
    under_systemd = bool(cgroup_path and (".service" in cgroup_path or ".scope" in cgroup_path))
    systemd_user_scope = _probe_systemd_user_scope() if probe_systemd else False

    use_systemd_scope = bool(prefer_systemd_scope and cgroup_v2 and systemd_user_scope)
    limitations: list[str] = []
    if use_systemd_scope:
        containment_mode = "systemd_user_scope"
        unattended_recovery_safe = True
    else:
        containment_mode = "process_group_only"
        unattended_recovery_safe = False
        limitations.append(
            "Worker processes use os.setsid() process-group containment rather than per-worker "
            "cgroup scopes; a descendant process calling setsid() escapes os.killpg()."
        )
        if not cgroup_v2:
            limitations.append(
                "cgroup v2 filesystem is not mounted or accessible in this environment."
            )
        if not systemd_user_scope and not under_systemd:
            limitations.append(
                "systemd user/service unit management is unavailable in this environment."
            )
        elif not systemd_user_scope:
            limitations.append(
                "systemd user scope creation (systemd-run --user --scope) is unavailable."
            )

    limitations.append(
        "Docker containers spawned through the Docker daemon live in the container runtime's "
        "cgroup rather than the worker scope/process group and must be reconciled separately by "
        "(run_id, generation) labels."
    )

    return ContainmentCapabilities(
        os_setsid_supported=hasattr(os, "setsid") and hasattr(os, "killpg"),
        cgroup_v2_mounted=cgroup_v2,
        systemd_user_scope_available=systemd_user_scope,
        current_cgroup_path=cgroup_path,
        running_under_systemd_unit=under_systemd,
        containment_mode=containment_mode,
        unattended_recovery_safe=unattended_recovery_safe,
        limitations=limitations,
    )


def validate_containment_for_unattended_recovery(
    capabilities: ContainmentCapabilities | None = None,
) -> tuple[bool, list[str]]:
    """Return whether current containment suffices for unattended recovery plus reasons."""
    caps = capabilities or detect_containment_capabilities()
    return caps.unattended_recovery_safe, list(caps.limitations)


def establish_worker_containment() -> int:
    """Create an isolated session/process group for the spawned worker before repo commands run."""
    pid = os.getpid()
    try:
        os.setsid()
    except PermissionError:
        # Process is already a process-group leader; ensure pgid == pid when possible.
        if os.getpgid(0) != pid:
            os.setpgid(0, 0)
    pgid = os.getpgid(0)
    if pgid <= 1:
        raise RuntimeError(f"Refusing invalid worker process group id: {pgid}")
    return pgid


def is_pid_alive(pid: int) -> bool:
    """Return True if `pid` exists and is not an exited zombie process."""
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

    stat_path = Path(f"/proc/{pid}/stat")
    if not stat_path.is_file():
        return True
    try:
        raw = stat_path.read_text(encoding="utf-8")
        rparen = raw.rfind(")")
        if rparen != -1:
            fields = raw[rparen + 2 :].split()
            if fields and fields[0] in ("Z", "X"):
                return False
    except OSError:
        return False
    return True


def process_group_exists(pgid: int) -> bool:
    """Return True if at least one non-zombie process in `pgid` still exists."""
    if pgid <= 1:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        return True

    saw_proc_stat = False
    for entry in proc_dir.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "stat").read_text(encoding="utf-8")
        except OSError:
            continue
        saw_proc_stat = True
        rparen = raw.rfind(")")
        if rparen == -1:
            continue
        fields = raw[rparen + 2 :].split()
        if len(fields) < 3:
            continue
        state, _, pgrp_str = fields[0], fields[1], fields[2]
        if pgrp_str == str(pgid) and state not in ("Z", "X"):
            return True

    return not saw_proc_stat


def _signal_process_group(pgid: int | None, sig: signal.Signals) -> None:
    if pgid is None or pgid <= 1 or pgid == os.getpgid(0):
        return
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return


def _find_scope_cgroup_dir(scope_unit: str) -> Path | None:
    cgroup_root = Path("/sys/fs/cgroup")
    if not cgroup_root.is_dir():
        return None

    systemctl = shutil.which("systemctl")
    if systemctl:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc = subprocess.run(
                [systemctl, "--user", "show", scope_unit, "--property=ControlGroup", "--value"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            cg_rel = proc.stdout.strip()
            if proc.returncode == 0 and cg_rel.startswith("/") and len(cg_rel) > 1:
                candidate = cgroup_root / cg_rel.lstrip("/")
                if candidate.is_dir():
                    return candidate

    user_slice = cgroup_root / "user.slice"
    search_root = user_slice if user_slice.is_dir() else cgroup_root
    with contextlib.suppress(OSError):
        for match in search_root.rglob(scope_unit):
            if match.is_dir():
                return match
    return None


def list_scope_subtree_pids(scope_unit: str) -> list[int]:
    """List all live non-zombie PIDs inside `scope_unit` and its child cgroups."""
    cgroup_dir = _find_scope_cgroup_dir(scope_unit)
    if cgroup_dir is None:
        return []
    pids: set[int] = set()
    with contextlib.suppress(OSError):
        for procs_file in cgroup_dir.rglob("cgroup.procs"):
            with contextlib.suppress(OSError):
                for line in procs_file.read_text(encoding="utf-8").splitlines():
                    text = line.strip()
                    if text.isdigit():
                        pid = int(text)
                        if is_pid_alive(pid):
                            pids.add(pid)
    return sorted(pids)


def _systemd_scope_state(scope_unit: str) -> str | None:
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return None
    try:
        proc = subprocess.run(
            [systemctl, "--user", "is-active", scope_unit],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        return proc.stdout.strip() or ("inactive" if proc.returncode != 0 else "active")
    except (OSError, subprocess.SubprocessError):
        return "error"


def _find_scope_launcher_pids(scope_unit: str) -> list[int]:
    """Find live `systemd-run` or worker processes still referencing `scope_unit`."""
    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        return []
    self_pid = os.getpid()
    found: list[int] = []
    for entry in proc_dir.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid <= 1 or pid == self_pid or not is_pid_alive(pid):
            continue
        with contextlib.suppress(OSError):
            raw = (entry / "cmdline").read_bytes()
            argv = [part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part]
            if scope_unit in argv:
                found.append(pid)
    return sorted(found)


def _kill_cgroup_subtree(scope_unit: str) -> None:
    cgroup_dir = _find_scope_cgroup_dir(scope_unit)
    if cgroup_dir is None:
        return
    kill_file = cgroup_dir / "cgroup.kill"
    if kill_file.is_file():
        with contextlib.suppress(OSError):
            kill_file.write_text("1", encoding="utf-8")
    for pid in list_scope_subtree_pids(scope_unit):
        if pid != os.getpid():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)


def terminate_and_exclude_scope(
    scope_unit: str,
    *,
    grace_seconds: float,
    launch_settle_seconds: float = 0.0,
    process: SpawnedProcessLike | BaseProcess | None = None,
    pgid: int | None = None,
) -> tuple[bool, str | None]:
    """Stop a systemd scope unit and conclusively verify its cgroup subtree is empty/removed."""
    systemctl = shutil.which("systemctl")
    if not systemctl or not _is_cgroup_v2_mounted():
        return False, "systemd or cgroup v2 is unavailable to conclusively exclude scope"

    effective_grace = max(0.0, grace_seconds)

    # Guard against interrupted `systemd-run` launchers that have not yet registered the scope.
    launcher_pids = _find_scope_launcher_pids(scope_unit)
    for pid in launcher_pids:
        if process is None or pid != process.pid:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGTERM)

    if launch_settle_seconds > 0.0 and _find_scope_cgroup_dir(scope_unit) is None:
        settle_deadline = time.monotonic() + min(launch_settle_seconds, 2.0)
        while time.monotonic() < settle_deadline:
            for pid in _find_scope_launcher_pids(scope_unit):
                if process is None or pid != process.pid:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, signal.SIGKILL)
            if _find_scope_cgroup_dir(scope_unit) is not None:
                break
            state = _systemd_scope_state(scope_unit)
            if state in ("active", "activating", "deactivating"):
                break
            if not _find_scope_launcher_pids(scope_unit):
                time.sleep(0.05)
                break
            time.sleep(0.05)

    # 1. Graceful SIGTERM window across scope unit + local handle.
    if effective_grace > 0.0 and (
        list_scope_subtree_pids(scope_unit)
        or (process is not None and process.is_alive())
        or (pgid is not None and process_group_exists(pgid))
    ):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [systemctl, "--user", "kill", "--signal=SIGTERM", scope_unit],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
        if pgid is not None:
            _signal_process_group(pgid, signal.SIGTERM)
        if process is not None and process.is_alive():
            process.terminate()

        deadline = time.monotonic() + effective_grace
        while time.monotonic() < deadline:
            if process is not None and process.is_alive():
                process.join(timeout=min(0.05, max(0.0, deadline - time.monotonic())))
            remaining_pids = list_scope_subtree_pids(scope_unit)
            if not remaining_pids and (process is None or not process.is_alive()):
                break
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

    # 2. Force stop unit and escalate SIGKILL across entire cgroup subtree.
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            [systemctl, "--user", "stop", scope_unit],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )

    _kill_cgroup_subtree(scope_unit)
    if pgid is not None and process_group_exists(pgid):
        _signal_process_group(pgid, signal.SIGKILL)
    if process is not None:
        if process.is_alive():
            process.kill()
        process.join(timeout=2.0)

    # 3. Verify empty subtree, zero lingering launchers, and inactive systemd state.
    verify_deadline = time.monotonic() + 2.0
    while time.monotonic() < verify_deadline:
        for pid in _find_scope_launcher_pids(scope_unit):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        _kill_cgroup_subtree(scope_unit)
        subtree_pids = list_scope_subtree_pids(scope_unit)
        launchers = _find_scope_launcher_pids(scope_unit)
        unit_state = _systemd_scope_state(scope_unit)
        proc_dead = process is None or not process.is_alive()
        pg_dead = pgid is None or not process_group_exists(pgid)
        unit_stopped = unit_state not in ("active", "activating", "deactivating", "error", None)
        if not subtree_pids and not launchers and proc_dead and pg_dead and unit_stopped:
            return True, None
        time.sleep(0.05)

    remaining_pids = sorted(
        set(list_scope_subtree_pids(scope_unit)) | set(_find_scope_launcher_pids(scope_unit))
    )
    unit_state = _systemd_scope_state(scope_unit)
    return (
        False,
        f"Failed to conclusively exclude systemd scope {scope_unit!r} "
        f"(unit_state={unit_state!r}, remaining_pids={remaining_pids})",
    )


def terminate_worker_process_group(
    process: SpawnedProcessLike | BaseProcess,
    pgid: int | None,
    *,
    grace_seconds: float,
    poll_interval_seconds: float = 0.05,
    scope_unit: str | None = None,
) -> int | None:
    """Terminate a worker and its process group cleanly via SIGTERM -> SIGKILL escalation."""
    if scope_unit is not None:
        terminate_and_exclude_scope(
            scope_unit,
            grace_seconds=grace_seconds,
            process=process,
            pgid=pgid,
        )
        return process.exitcode

    supervisor_pgid = os.getpgid(0)
    safe_pgid = pgid if (pgid is not None and pgid > 1 and pgid != supervisor_pgid) else None
    effective_grace = max(0.0, grace_seconds)

    if effective_grace > 0.0 and (
        process.is_alive() or (safe_pgid is not None and process_group_exists(safe_pgid))
    ):
        if safe_pgid is not None:
            _signal_process_group(safe_pgid, signal.SIGTERM)
        if process.is_alive() and (safe_pgid is None or process.pid != safe_pgid):
            process.terminate()

        deadline = time.monotonic() + effective_grace
        while time.monotonic() < deadline:
            if process.is_alive():
                remaining = max(0.0, deadline - time.monotonic())
                process.join(timeout=min(poll_interval_seconds, remaining))
            if not process.is_alive() and (
                safe_pgid is None or not process_group_exists(safe_pgid)
            ):
                break
            time.sleep(min(poll_interval_seconds, max(0.0, deadline - time.monotonic())))

    # Escalate to SIGKILL for any remaining worker process or descendant in the process group.
    if safe_pgid is not None and process_group_exists(safe_pgid):
        _signal_process_group(safe_pgid, signal.SIGKILL)
    if process.is_alive():
        process.kill()

    process.join(timeout=2.0)

    # Confirm group cleanup briefly after SIGKILL.
    if safe_pgid is not None:
        kill_deadline = time.monotonic() + 1.0
        while process_group_exists(safe_pgid) and time.monotonic() < kill_deadline:
            _signal_process_group(safe_pgid, signal.SIGKILL)
            time.sleep(0.02)

    return process.exitcode


@dataclass
class ManagedWorkerHandle:
    """Supervisor-side live state for an active worker OS process attempt."""

    run_id: str
    execution_generation: int
    worker_id: str
    process: SpawnedProcessLike | BaseProcess
    pgid: int | None
    started_monotonic: float
    last_confirmed_lease_monotonic: float
    confirmed_lease_seconds: int
    max_execution_seconds: float
    scope_unit: str | None = None
    containment_established: bool = False
    termination_requested_at: float | None = None
    termination_reason: str | None = None
    cleanup_completed: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def conservative_lease_deadline_monotonic(self) -> float:
        return self.last_confirmed_lease_monotonic + float(self.confirmed_lease_seconds)

    def remaining_safe_lease_seconds(self, now_monotonic: float | None = None) -> float:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        return max(0.0, self.conservative_lease_deadline_monotonic - now)

    def elapsed_seconds(self, now_monotonic: float | None = None) -> float:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        return max(0.0, now - self.started_monotonic)
