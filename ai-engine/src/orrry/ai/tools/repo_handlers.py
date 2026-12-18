"""Policy-guarded workspace repository tools for file read, search, diff, patch, and checks."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Literal

from orrry.ai.tools.policy_gateway import (
    GuardedToolExecutor,
    ToolPolicyError,
    resolve_confined_path,
)
from orrry.domain.validation import PROTECTED_CONFIG_NAMES, is_within_allowed_write_paths
from orrry.workspace.git_snapshot import compute_git_diff

_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", "dist", "build"})


class WorkspaceToolKit:
    """High-level repository tools routed through a GuardedToolExecutor."""

    def __init__(self, executor: GuardedToolExecutor) -> None:
        self._exec = executor

    def list_files(self, subpath: str = ".", max_entries: int = 200) -> str:
        """List non-ignored repository files inside the active workspace."""
        return self._exec.execute_guarded(
            "list_files",
            ("investigate", "implement", "review"),
            lambda _: self._list_files_action(subpath, max_entries),
        )

    def _list_files_action(self, subpath: str, max_entries: int) -> tuple[str, str | None]:
        ws = self._exec.read_workspace()
        target = resolve_confined_path(ws, subpath, allow_root=True)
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

    def read_file(self, path: str, start_line: int = 1, end_line: int = 200) -> str:
        """Read a bounded line range from a text file in the active workspace."""
        return self._exec.execute_guarded(
            "read_file",
            ("investigate", "implement", "review"),
            lambda _: self._read_file_action(path, start_line, end_line),
        )

    def _read_file_action(
        self, path: str, start_line: int, end_line: int
    ) -> tuple[str, str | None]:
        ws = self._exec.read_workspace()
        target = resolve_confined_path(ws, path)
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

    def search_code(self, query: str, subpath: str = ".", max_matches: int = 50) -> str:
        """Search workspace text files for a literal substring match."""
        return self._exec.execute_guarded(
            "search_code",
            ("investigate", "implement", "review"),
            lambda _: self._search_code_action(query, subpath, max_matches),
        )

    def _search_code_action(
        self, query: str, subpath: str, max_matches: int
    ) -> tuple[str, str | None]:
        if not query or len(query) > 256:
            raise ToolPolicyError("query length must be between 1 and 256")
        ws = self._exec.read_workspace()
        target = resolve_confined_path(ws, subpath, allow_root=True)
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

    def read_history(self, max_commits: int = 10, path: str | None = None) -> str:
        """Read commit log entries up to the pinned baseline SHA."""
        return self._exec.execute_guarded(
            "read_history",
            ("investigate", "implement", "review"),
            lambda _: self._read_history_action(max_commits, path),
        )

    def _read_history_action(self, max_commits: int, path: str | None) -> tuple[str, str | None]:
        capped = max(1, min(max_commits, 25))
        cmd = ["git", "log", f"-n{capped}", "--oneline", "--no-decorate"]
        if path:
            resolve_confined_path(self._exec.baseline_dir, path)
            cmd.extend(["--", path])
        proc = subprocess.run(
            cmd,
            cwd=self._exec.baseline_dir,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_NOSYSTEM": "1"},
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            raise ToolPolicyError(f"git log failed: {proc.stderr.strip()}")
        return proc.stdout.strip() or "(no history)", None

    def write_reproduction(self, relative_path: str, content: str) -> str:
        """Write a targeted reproduction test in the isolated reproduction workspace."""
        return self._exec.execute_guarded(
            "write_reproduction",
            ("investigate",),
            lambda call_id: self._write_reproduction_action(call_id, relative_path, content),
        )

    def _write_reproduction_action(
        self, call_id: str, relative_path: str, content: str
    ) -> tuple[str, str | None]:
        if self._exec.reproduction_dir is None:
            raise ToolPolicyError("Reproduction workspace is not attached")
        target = resolve_confined_path(self._exec.reproduction_dir, relative_path)
        self._assert_writable_target(relative_path, target)
        if len(content.encode("utf-8")) > 256_000:
            raise ToolPolicyError("Reproduction file exceeds 256KB size limit")

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        ref = self._exec.save_evidence_text(
            call_id, "reproduction_file", Path(relative_path).name, content
        )
        return (
            f"Wrote reproduction file {relative_path} "
            f"(sha256={ref.sha256}, evidence_ref={ref.relative_path})",
            ref.relative_path,
        )

    def apply_patch(self, relative_path: str, old_text: str, new_text: str) -> str:
        """Apply a bounded exact-match edit or create a new file in candidate workspace."""
        return self._exec.execute_guarded(
            "apply_patch",
            ("implement",),
            lambda _: self._apply_patch_action(relative_path, old_text, new_text),
        )

    def _apply_patch_action(
        self, relative_path: str, old_text: str, new_text: str
    ) -> tuple[str, str | None]:
        if self._exec.candidate_dir is None:
            raise ToolPolicyError("Candidate workspace is not attached")
        target = resolve_confined_path(self._exec.candidate_dir, relative_path)
        if self._exec.frozen_repro_path and relative_path.strip(
            "/"
        ) == self._exec.frozen_repro_path.strip("/"):
            raise ToolPolicyError(
                f"Modifying frozen reproduction test is prohibited: {relative_path}"
            )
        self._assert_writable_target(relative_path, target)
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
        target.write_text(existing.replace(old_text, new_text, 1), encoding="utf-8")
        return f"Updated {relative_path}", None

    def _assert_writable_target(self, relative_path: str, target: Path) -> None:
        norm_rel = relative_path.strip("/")
        if target.name in PROTECTED_CONFIG_NAMES:
            raise ToolPolicyError(f"Modifying protected file is prohibited: {relative_path}")
        compose_cfg = self._exec.profile.compose
        if compose_cfg is not None:
            protected = {compose_cfg.compose_file.strip("/")}
            if compose_cfg.env_template is not None:
                protected.add(compose_cfg.env_template.strip("/"))
            protected.update(p.strip("/") for p in compose_cfg.read_only_paths)
            if norm_rel in protected:
                raise ToolPolicyError(
                    f"Modifying protected Compose file/path is prohibited: {relative_path}"
                )
        if not is_within_allowed_write_paths(relative_path, self._exec.profile.allowed_write_paths):
            raise ToolPolicyError(f"Path {relative_path!r} is outside profile allowed_write_paths")

    def inspect_diff(self) -> str:
        """Return unified diff of candidate workspace against pinned base commit."""
        return self._exec.execute_guarded(
            "inspect_diff",
            ("implement", "review"),
            lambda _: self._inspect_diff_action(),
        )

    def _inspect_diff_action(self) -> tuple[str, str | None]:
        if self._exec.candidate_dir is None:
            raise ToolPolicyError("Candidate workspace is not attached")
        diff_text, changed = compute_git_diff(self._exec.candidate_dir)
        if not diff_text.strip():
            return "(no changes)", None
        header = f"Changed files ({len(changed)}): {', '.join(changed)}\n"
        return header + diff_text, None

    def run_check(self, check_name: str) -> str:
        """Run a configured repository check inside a read-only Docker container."""
        return self._exec.execute_guarded(
            "run_check",
            ("investigate", "implement"),
            lambda call_id: self._run_check_action(call_id, check_name),
        )

    def _run_check_action(self, call_id: str, check_name: str) -> tuple[str, str | None]:
        target_ws = (
            self._exec.candidate_dir
            if self._exec.role == "implement" and self._exec.candidate_dir is not None
            else self._exec.baseline_dir
        )
        runner_role: Literal["baseline", "candidate"] = (
            "candidate" if self._exec.role == "implement" else "baseline"
        )
        check_kwargs: dict[str, Any] = {
            "run_id": self._exec.run_id,
            "role": runner_role,
            "workspace_dir": target_ws,
            "profile": self._exec.profile,
            "check_name": check_name,
            "read_only_workspace": True,
            "secrets_to_redact": self._exec.secrets,
            "max_output_bytes": self._exec.budget.limits.max_output_bytes,
        }
        if self._exec.generation is not None:
            check_kwargs["generation"] = self._exec.generation
        if self._exec.profile.sandbox_mode == "compose":
            check_kwargs["reuse_compose_stack"] = True
        out = self._exec.runner.run_profile_check(**check_kwargs)
        report_text = (
            f"check={check_name}\nrole={runner_role}\nexit_code={out.exit_code}\n"
            f"timed_out={out.timed_out}\nduration_seconds={out.duration_seconds:.3f}\n"
            f"--- STDOUT ---\n{out.stdout}\n--- STDERR ---\n{out.stderr}\n"
        )
        ref = self._exec.save_evidence_text(
            call_id, "check_output", f"{check_name}.log", report_text
        )
        return f"evidence_ref={ref.relative_path}\n{report_text}", ref.relative_path

    def run_reproduction(self, test_path: str) -> str:
        """Run the drafted reproduction test inside an isolated Docker sandbox."""
        return self._exec.execute_guarded(
            "run_reproduction",
            ("investigate",),
            lambda call_id: self._run_reproduction_action(call_id, test_path),
        )

    def _run_reproduction_action(self, call_id: str, test_path: str) -> tuple[str, str | None]:
        if self._exec.reproduction_dir is None:
            raise ToolPolicyError("Reproduction workspace is not attached")
        if not self._exec.profile.reproduction_runner:
            raise ToolPolicyError(
                "Profile does not configure reproduction_runner; cannot execute ad-hoc test"
            )
        target = resolve_confined_path(self._exec.reproduction_dir, test_path)
        if not target.is_file():
            raise ToolPolicyError(f"Reproduction test file not found: {test_path}")

        argv = [*self._exec.profile.reproduction_runner, test_path]
        repro_kwargs: dict[str, Any] = {
            "run_id": self._exec.run_id,
            "role": "reproduction",
            "workspace_dir": self._exec.reproduction_dir,
            "command_argv": argv,
            "profile": self._exec.profile,
            "read_only_workspace": False,
            "secrets_to_redact": self._exec.secrets,
            "max_output_bytes": self._exec.budget.limits.max_output_bytes,
        }
        if self._exec.generation is not None:
            repro_kwargs["generation"] = self._exec.generation
        if self._exec.profile.sandbox_mode == "compose":
            repro_kwargs["reuse_compose_stack"] = True
        out = self._exec.runner.execute_in_container(**repro_kwargs)
        report_text = (
            f"test_path={test_path}\nargv={argv}\nexit_code={out.exit_code}\n"
            f"timed_out={out.timed_out}\nduration_seconds={out.duration_seconds:.3f}\n"
            f"--- STDOUT ---\n{out.stdout}\n--- STDERR ---\n{out.stderr}\n"
        )
        ref = self._exec.save_evidence_text(call_id, "reproduction_log", "repro.log", report_text)
        return f"evidence_ref={ref.relative_path}\n{report_text}", ref.relative_path
