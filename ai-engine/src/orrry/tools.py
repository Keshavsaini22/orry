"""Static LangChain tools with centralized policy, path, budget, and audit enforcement."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Literal

from langchain_core.tools import BaseTool, tool

from orrry.artifacts import ArtifactStore
from orrry.budget import BudgetExceededError, BudgetTracker
from orrry.config import RepositoryProfile, redact_secrets
from orrry.models import ArtifactRef, StrictModel, validate_relative_path
from orrry.sandbox import DockerSandboxRunner

ToolRole = Literal["investigate", "implement", "review"]

_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", "dist", "build"})
_PROTECTED_CONFIG_NAMES = frozenset(
    {
        ".env",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "uv.lock",
        "pyproject.toml",
        "tsconfig.json",
    }
)


class ToolPolicyError(RuntimeError):
    """Raised when a tool invocation violates role, path, or sandbox policy."""


class ToolAuditEntry(StrictModel):
    """Trusted audit record emitted for every tool invocation."""

    tool_call_id: str
    role: ToolRole
    tool_id: str
    status: Literal["ok", "denied", "error"]
    duration_ms: int
    evidence_ref: str | None = None
    error: str | None = None


def _resolve_confined_path(root: Path, user_path: str, *, allow_root: bool = False) -> Path:
    """Resolve a relative path safely inside root, blocking traversal, symlinks, and .git."""
    cleaned = user_path.strip()
    if cleaned in ("", "."):
        if not allow_root:
            raise ToolPolicyError("Path must reference a file or subdirectory, not '.'")
        if root.is_symlink():
            raise ToolPolicyError("Workspace root must not be a symlink")
        return root.resolve()

    try:
        rel = validate_relative_path(cleaned, "path")
    except ValueError as exc:
        raise ToolPolicyError(str(exc)) from exc

    parts = rel.split("/")
    if parts[0] == ".git" or ".git" in parts:
        raise ToolPolicyError("Access to .git metadata is prohibited")

    resolved_root = root.resolve()
    if root.is_symlink():
        raise ToolPolicyError("Workspace root must not be a symlink")

    current = root
    for segment in parts:
        current = current / segment
        if current.is_symlink():
            raise ToolPolicyError(f"Symlink traversal is prohibited: {rel}")

    resolved = current.resolve()
    if not resolved.is_relative_to(resolved_root):
        raise ToolPolicyError(f"Path escaped workspace root: {rel}")
    return resolved


def _is_within_allowed_write_paths(rel_path: str, allowed_prefixes: list[str]) -> bool:
    if not allowed_prefixes:
        return True
    norm = rel_path.strip("/")
    for prefix in allowed_prefixes:
        clean_prefix = prefix.strip("/")
        if norm == clean_prefix or norm.startswith(f"{clean_prefix}/"):
            return True
    return False


def compute_git_diff(workspace_dir: Path) -> tuple[str, list[str]]:
    """Compute unified diff and changed file paths against HEAD using a temp index."""
    resolved = workspace_dir.resolve()
    git_dir = resolved / ".git"
    if not git_dir.is_dir():
        raise ToolPolicyError(f"Workspace is not a Git repository: {workspace_dir}")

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
        raise ToolPolicyError(f"Failed to compute git diff: {exc.stderr.strip()}") from exc
    finally:
        tmp_idx.unlink(missing_ok=True)


class ToolGateway:
    """Centralized policy, budget, secret-redaction, and audit wrapper for role tools."""

    def __init__(
        self,
        *,
        run_id: str,
        role: ToolRole,
        stage: str,
        baseline_dir: Path,
        profile: RepositoryProfile,
        budget: BudgetTracker,
        artifacts: ArtifactStore,
        runner: DockerSandboxRunner,
        reproduction_dir: Path | None = None,
        candidate_dir: Path | None = None,
        frozen_repro_path: str | None = None,
        secrets_to_redact: Iterable[str] = (),
        logger: logging.Logger | None = None,
        lock_health_check: Callable[[], bool] | None = None,
    ) -> None:
        self.run_id = run_id
        self.role = role
        self.stage = stage
        self.baseline_dir = baseline_dir.resolve()
        self.reproduction_dir = reproduction_dir.resolve() if reproduction_dir is not None else None
        self.candidate_dir = candidate_dir.resolve() if candidate_dir is not None else None
        self.frozen_repro_path = frozen_repro_path
        self.profile = profile
        self.budget = budget
        self.artifacts = artifacts
        self.runner = runner
        self.secrets = tuple(secrets_to_redact)
        self.logger = logger or logging.getLogger("orrry.tools")
        self.lock_health_check = lock_health_check
        self._lock = threading.Lock()
        self.audit_log: list[ToolAuditEntry] = []
        self.evidence_refs: list[str] = []
        self.recorded_artifacts: list[ArtifactRef] = []

    def _read_workspace(self) -> Path:
        """Return workspace root visible to current role."""
        if self.role in ("implement", "review") and self.candidate_dir is not None:
            return self.candidate_dir
        return self.baseline_dir

    def _bound_output(self, text: str) -> str:
        scrubbed = redact_secrets(text, extra_secrets=self.secrets)
        max_bytes = self.budget.limits.max_output_bytes
        raw = scrubbed.encode("utf-8", errors="replace")
        if len(raw) <= max_bytes:
            return scrubbed
        truncated = raw[:max_bytes].decode("utf-8", errors="replace")
        return f"{truncated}\n...[truncated to {max_bytes} bytes]"

    def invoke_guarded(
        self,
        tool_id: str,
        allowed_roles: tuple[ToolRole, ...],
        fn: Callable[[str], tuple[str, str | None]],
    ) -> str:
        """Execute a tool action with role, lock, budget, redaction, and audit checks."""
        call_id = f"tc-{uuid.uuid4().hex[:12]}"
        started = time.monotonic()
        try:
            if self.role not in allowed_roles:
                raise ToolPolicyError(f"Tool {tool_id!r} is not permitted for role {self.role!r}")
            if self.lock_health_check is not None and not self.lock_health_check():
                raise ToolPolicyError("Advisory run lock connection lost; aborting tool call")
            self.budget.reserve_tool_call()

            output, evidence_ref = fn(call_id)
            duration_ms = int((time.monotonic() - started) * 1000)
            with self._lock:
                if evidence_ref:
                    self.evidence_refs.append(evidence_ref)

                self.audit_log.append(
                    ToolAuditEntry(
                        tool_call_id=call_id,
                        role=self.role,
                        tool_id=tool_id,
                        status="ok",
                        duration_ms=duration_ms,
                        evidence_ref=evidence_ref,
                    )
                )
            self.logger.info(
                f"Tool {tool_id} completed",
                extra={
                    "run_id": self.run_id,
                    "stage": self.stage,
                    "tool_id": tool_id,
                    "duration_ms": duration_ms,
                },
            )
            return self._bound_output(output)
        except (ToolPolicyError, BudgetExceededError) as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            msg = redact_secrets(str(exc), extra_secrets=self.secrets)
            with self._lock:
                self.audit_log.append(
                    ToolAuditEntry(
                        tool_call_id=call_id,
                        role=self.role,
                        tool_id=tool_id,
                        status="denied",
                        duration_ms=duration_ms,
                        error=msg,
                    )
                )
            self.logger.warning(
                f"Tool {tool_id} denied: {msg}",
                extra={
                    "run_id": self.run_id,
                    "stage": self.stage,
                    "tool_id": tool_id,
                    "duration_ms": duration_ms,
                    "error_class": type(exc).__name__,
                },
            )
            if isinstance(exc, BudgetExceededError):
                raise
            return f"POLICY_DENIED: {msg}"
        except Exception as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            msg = redact_secrets(str(exc), extra_secrets=self.secrets)
            with self._lock:
                self.audit_log.append(
                    ToolAuditEntry(
                        tool_call_id=call_id,
                        role=self.role,
                        tool_id=tool_id,
                        status="error",
                        duration_ms=duration_ms,
                        error=msg,
                    )
                )
            self.logger.warning(
                f"Tool {tool_id} failed: {msg}",
                extra={
                    "run_id": self.run_id,
                    "stage": self.stage,
                    "tool_id": tool_id,
                    "duration_ms": duration_ms,
                    "error_class": type(exc).__name__,
                },
            )
            return f"TOOL_ERROR: {msg}"

    def _save_evidence_text(self, call_id: str, kind: str, filename: str, text: str) -> ArtifactRef:
        scrubbed = redact_secrets(text, extra_secrets=self.secrets)
        ref = self.artifacts.write_text(
            self.run_id,
            artifact_id=f"{kind}-{call_id}",
            kind=kind,
            relative_path=f"evidence/{call_id}_{filename}",
            text=scrubbed,
        )
        with self._lock:
            self.recorded_artifacts.append(ref)
        return ref

    def list_files(self, subpath: str = ".", max_entries: int = 200) -> str:
        def _run(_: str) -> tuple[str, str | None]:
            ws = self._read_workspace()
            target = _resolve_confined_path(ws, subpath, allow_root=True)
            if not target.is_dir():
                raise ToolPolicyError(f"Not a directory: {subpath}")
            capped = max(1, min(max_entries, 500))
            entries: list[str] = []
            for current_root, dirs, files in os.walk(target):
                dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
                rel_dir = Path(current_root).relative_to(ws)
                for fname in sorted(files):
                    rel_file = (rel_dir / fname).as_posix()
                    if rel_file.startswith("./"):
                        rel_file = rel_file[2:]
                    entries.append(rel_file)
                    if len(entries) >= capped:
                        return "\n".join(entries) + "\n...[entry limit reached]", None
            return "\n".join(entries) if entries else "(empty)", None

        return self.invoke_guarded("list_files", ("investigate", "implement", "review"), _run)

    def read_file(self, path: str, start_line: int = 1, end_line: int = 200) -> str:
        def _run(_: str) -> tuple[str, str | None]:
            ws = self._read_workspace()
            target = _resolve_confined_path(ws, path)
            if not target.is_file():
                raise ToolPolicyError(f"File not found: {path}")
            if start_line < 1 or end_line < start_line:
                raise ToolPolicyError("Invalid line range")
            bounded_end = min(end_line, start_line + 399)
            raw = target.read_bytes()
            if b"\x00" in raw[:4096]:
                raise ToolPolicyError(f"Binary file cannot be read as text: {path}")
            lines = raw.decode("utf-8", errors="replace").splitlines()
            selected = lines[start_line - 1 : bounded_end]
            numbered = [f"{idx}: {line}" for idx, line in enumerate(selected, start=start_line)]
            header = f"# {path} (lines {start_line}-{min(bounded_end, len(lines))} of {len(lines)})"
            return header + "\n" + "\n".join(numbered), None

        return self.invoke_guarded("read_file", ("investigate", "implement", "review"), _run)

    def search_code(self, query: str, subpath: str = ".", max_matches: int = 50) -> str:
        def _run(_: str) -> tuple[str, str | None]:
            if not query or len(query) > 256:
                raise ToolPolicyError("query length must be between 1 and 256")
            ws = self._read_workspace()
            target = _resolve_confined_path(ws, subpath, allow_root=True)
            capped = max(1, min(max_matches, 200))

            rg_bin = shutil.which("rg")
            if rg_bin:
                proc = subprocess.run(
                    [rg_bin, "--line-number", "--no-heading", "--color=never", "-F", query, "."],
                    cwd=target,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                lines = [ln for ln in proc.stdout.splitlines() if ln.strip()][:capped]
                return "\n".join(lines) if lines else "(no matches)", None

            matches: list[str] = []
            for current_root, dirs, files in os.walk(target):
                dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
                for fname in sorted(files):
                    fpath = Path(current_root) / fname
                    if fpath.is_symlink():
                        continue
                    raw = fpath.read_bytes()
                    if b"\x00" in raw[:4096]:
                        continue
                    rel = fpath.relative_to(ws).as_posix()
                    for idx, line in enumerate(
                        raw.decode("utf-8", errors="replace").splitlines(), start=1
                    ):
                        if query in line:
                            matches.append(f"{rel}:{idx}:{line}")
                            if len(matches) >= capped:
                                return "\n".join(matches), None
            return "\n".join(matches) if matches else "(no matches)", None

        return self.invoke_guarded("search_code", ("investigate", "implement", "review"), _run)

    def read_history(self, max_commits: int = 10, path: str | None = None) -> str:
        def _run(_: str) -> tuple[str, str | None]:
            capped = max(1, min(max_commits, 25))
            cmd = ["git", "log", f"-n{capped}", "--oneline", "--no-decorate"]
            if path:
                _resolve_confined_path(self.baseline_dir, path)
                cmd.extend(["--", path])
            proc = subprocess.run(
                cmd,
                cwd=self.baseline_dir,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_NOSYSTEM": "1"},
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode != 0:
                raise ToolPolicyError(f"git log failed: {proc.stderr.strip()}")
            return proc.stdout.strip() or "(no history)", None

        return self.invoke_guarded("read_history", ("investigate", "implement", "review"), _run)

    def write_reproduction(self, relative_path: str, content: str) -> str:
        def _run(call_id: str) -> tuple[str, str | None]:
            if self.reproduction_dir is None:
                raise ToolPolicyError("Reproduction workspace is not attached")
            target = _resolve_confined_path(self.reproduction_dir, relative_path)
            if target.name in _PROTECTED_CONFIG_NAMES:
                raise ToolPolicyError(f"Modifying protected file is prohibited: {relative_path}")
            if not _is_within_allowed_write_paths(relative_path, self.profile.allowed_write_paths):
                raise ToolPolicyError(
                    f"Path {relative_path!r} is outside profile allowed_write_paths"
                )
            if len(content.encode("utf-8")) > 256_000:
                raise ToolPolicyError("Reproduction file exceeds 256KB size limit")

            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            ref = self._save_evidence_text(
                call_id, "reproduction_file", Path(relative_path).name, content
            )
            return (
                f"Wrote reproduction file {relative_path} "
                f"(sha256={ref.sha256}, evidence_ref={ref.relative_path})",
                ref.relative_path,
            )

        return self.invoke_guarded("write_reproduction", ("investigate",), _run)

    def apply_patch(self, relative_path: str, old_text: str, new_text: str) -> str:
        """Apply a bounded exact-match edit or create a new file in candidate workspace."""

        def _run(_: str) -> tuple[str, str | None]:
            if self.candidate_dir is None:
                raise ToolPolicyError("Candidate workspace is not attached")
            target = _resolve_confined_path(self.candidate_dir, relative_path)
            if target.name in _PROTECTED_CONFIG_NAMES:
                raise ToolPolicyError(f"Modifying protected file is prohibited: {relative_path}")
            if self.frozen_repro_path and relative_path.strip("/") == self.frozen_repro_path.strip(
                "/"
            ):
                raise ToolPolicyError(
                    f"Modifying frozen reproduction test is prohibited: {relative_path}"
                )
            if not _is_within_allowed_write_paths(relative_path, self.profile.allowed_write_paths):
                raise ToolPolicyError(
                    f"Path {relative_path!r} is outside profile allowed_write_paths"
                )
            if len(new_text.encode("utf-8")) > 256_000:
                raise ToolPolicyError("Patch content exceeds 256KB size limit")

            if old_text == "":
                if target.exists():
                    raise ToolPolicyError(
                        f"File {relative_path!r} already exists; provide non-empty old_text"
                    )
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(new_text, encoding="utf-8")
                return f"Created {relative_path}", None

            if not target.is_file():
                raise ToolPolicyError(f"Target file not found for patch: {relative_path}")
            existing = target.read_text(encoding="utf-8")
            occurrences = existing.count(old_text)
            if occurrences == 0:
                raise ToolPolicyError(f"old_text not found in {relative_path}")
            if occurrences > 1:
                raise ToolPolicyError(
                    f"old_text matched {occurrences} times in {relative_path}; provide more context"
                )
            updated = existing.replace(old_text, new_text, 1)
            target.write_text(updated, encoding="utf-8")
            return f"Updated {relative_path}", None

        return self.invoke_guarded("apply_patch", ("implement",), _run)

    def inspect_diff(self) -> str:
        """Return unified diff of candidate workspace against pinned base commit."""

        def _run(_: str) -> tuple[str, str | None]:
            if self.candidate_dir is None:
                raise ToolPolicyError("Candidate workspace is not attached")
            diff_text, changed = compute_git_diff(self.candidate_dir)
            if not diff_text.strip():
                return "(no changes)", None
            header = f"Changed files ({len(changed)}): {', '.join(changed)}\n"
            return header + diff_text, None

        return self.invoke_guarded("inspect_diff", ("implement", "review"), _run)

    def run_check(self, check_name: str) -> str:
        def _run(call_id: str) -> tuple[str, str | None]:
            target_ws = (
                self.candidate_dir
                if self.role == "implement" and self.candidate_dir is not None
                else self.baseline_dir
            )
            runner_role: Literal["baseline", "candidate"] = (
                "candidate" if self.role == "implement" else "baseline"
            )
            out = self.runner.run_profile_check(
                run_id=self.run_id,
                role=runner_role,
                workspace_dir=target_ws,
                profile=self.profile,
                check_name=check_name,
                read_only_workspace=True,
                secrets_to_redact=self.secrets,
                max_output_bytes=self.budget.limits.max_output_bytes,
            )
            report_text = (
                f"check={check_name}\nrole={runner_role}\nexit_code={out.exit_code}\n"
                f"timed_out={out.timed_out}\nduration_seconds={out.duration_seconds:.3f}\n"
                f"--- STDOUT ---\n{out.stdout}\n--- STDERR ---\n{out.stderr}\n"
            )
            ref = self._save_evidence_text(
                call_id, "check_output", f"{check_name}.log", report_text
            )
            return f"evidence_ref={ref.relative_path}\n{report_text}", ref.relative_path

        return self.invoke_guarded("run_check", ("investigate", "implement"), _run)

    def run_reproduction(self, test_path: str) -> str:
        def _run(call_id: str) -> tuple[str, str | None]:
            if self.reproduction_dir is None:
                raise ToolPolicyError("Reproduction workspace is not attached")
            if not self.profile.reproduction_runner:
                raise ToolPolicyError(
                    "Profile does not configure reproduction_runner; cannot execute ad-hoc test"
                )
            target = _resolve_confined_path(self.reproduction_dir, test_path)
            if not target.is_file():
                raise ToolPolicyError(f"Reproduction test file not found: {test_path}")

            argv = [*self.profile.reproduction_runner, test_path]
            out = self.runner.execute_in_container(
                run_id=self.run_id,
                role="reproduction",
                workspace_dir=self.reproduction_dir,
                command_argv=argv,
                profile=self.profile,
                read_only_workspace=False,
                secrets_to_redact=self.secrets,
                max_output_bytes=self.budget.limits.max_output_bytes,
            )
            report_text = (
                f"test_path={test_path}\nargv={argv}\nexit_code={out.exit_code}\n"
                f"timed_out={out.timed_out}\nduration_seconds={out.duration_seconds:.3f}\n"
                f"--- STDOUT ---\n{out.stdout}\n--- STDERR ---\n{out.stderr}\n"
            )
            ref = self._save_evidence_text(call_id, "reproduction_log", "repro.log", report_text)
            return f"evidence_ref={ref.relative_path}\n{report_text}", ref.relative_path

        return self.invoke_guarded("run_reproduction", ("investigate",), _run)


def _common_read_tools(gateway: ToolGateway) -> list[BaseTool]:
    @tool
    def list_files(subpath: str = ".", max_entries: int = 200) -> str:
        """List repository files inside the active workspace."""
        return gateway.list_files(subpath=subpath, max_entries=max_entries)

    @tool
    def read_file(path: str, start_line: int = 1, end_line: int = 200) -> str:
        """Read a bounded range of lines from a repository file."""
        return gateway.read_file(path=path, start_line=start_line, end_line=end_line)

    @tool
    def search_code(query: str, subpath: str = ".", max_matches: int = 50) -> str:
        """Search repository text files for an exact substring match."""
        return gateway.search_code(query=query, subpath=subpath, max_matches=max_matches)

    @tool
    def read_history(max_commits: int = 10, path: str | None = None) -> str:
        """Read recent Git commit history up to the pinned baseline commit."""
        return gateway.read_history(max_commits=max_commits, path=path)

    return [list_files, read_file, search_code, read_history]


def build_investigation_tools(gateway: ToolGateway) -> list[BaseTool]:
    """Bind static LangChain tools for the Investigation role."""

    @tool
    def write_reproduction(relative_path: str, content: str) -> str:
        """Write a targeted reproduction test in the isolated reproduction workspace."""
        return gateway.write_reproduction(relative_path=relative_path, content=content)

    @tool
    def run_check(check_name: str) -> str:
        """Run a configured repository check against the read-only baseline."""
        return gateway.run_check(check_name=check_name)

    @tool
    def run_reproduction(test_path: str) -> str:
        """Run a written reproduction test inside the isolated Docker sandbox."""
        return gateway.run_reproduction(test_path=test_path)

    return [*_common_read_tools(gateway), write_reproduction, run_check, run_reproduction]


def build_implementation_tools(gateway: ToolGateway) -> list[BaseTool]:
    """Bind static LangChain tools for the Implementation role."""

    @tool
    def apply_patch(relative_path: str, old_text: str, new_text: str) -> str:
        """Edit an existing file (unique old_text -> new_text) or create a new file."""
        return gateway.apply_patch(
            relative_path=relative_path, old_text=old_text, new_text=new_text
        )

    @tool
    def inspect_diff() -> str:
        """Inspect the current unified diff of candidate changes against base commit."""
        return gateway.inspect_diff()

    @tool
    def run_check(check_name: str) -> str:
        """Run a configured repository check against the candidate workspace."""
        return gateway.run_check(check_name=check_name)

    return [*_common_read_tools(gateway), apply_patch, inspect_diff, run_check]


def build_review_tools(gateway: ToolGateway) -> list[BaseTool]:
    """Bind strictly read-only tools for the Independent Review role."""

    @tool
    def inspect_diff() -> str:
        """Inspect the candidate unified diff against base commit."""
        return gateway.inspect_diff()

    return [*_common_read_tools(gateway), inspect_diff]


def extract_tool_usage_tokens(messages: list[Any]) -> tuple[int, int]:
    """Sum token counts from LangChain AIMessage usage_metadata if provided by model."""
    input_tokens = 0
    output_tokens = 0
    for msg in messages:
        meta = getattr(msg, "usage_metadata", None)
        if isinstance(meta, dict):
            input_tokens += int(meta.get("input_tokens", 0) or 0)
            output_tokens += int(meta.get("output_tokens", 0) or 0)
    return input_tokens, output_tokens
