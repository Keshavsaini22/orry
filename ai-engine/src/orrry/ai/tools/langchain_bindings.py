"""LangChain @tool bindings scoped strictly by agent role."""

from __future__ import annotations

from typing import Any

from langchain_core.tools import BaseTool, tool

from orrry.ai.tools.repo_handlers import WorkspaceToolKit


def _common_read_tools(toolkit: WorkspaceToolKit) -> list[BaseTool]:
    @tool
    def list_files(subpath: str = ".", max_entries: int = 200) -> str:
        """List repository files inside the active workspace."""
        return toolkit.list_files(subpath=subpath, max_entries=max_entries)

    @tool
    def read_file(path: str, start_line: int = 1, end_line: int = 200) -> str:
        """Read a bounded range of lines from a repository file."""
        return toolkit.read_file(path=path, start_line=start_line, end_line=end_line)

    @tool
    def search_code(query: str, subpath: str = ".", max_matches: int = 50) -> str:
        """Search repository text files for an exact substring match."""
        return toolkit.search_code(query=query, subpath=subpath, max_matches=max_matches)

    @tool
    def read_history(max_commits: int = 10, path: str | None = None) -> str:
        """Read recent Git commit history up to the pinned baseline commit."""
        return toolkit.read_history(max_commits=max_commits, path=path)

    return [list_files, read_file, search_code, read_history]


def create_investigation_tools(toolkit: WorkspaceToolKit) -> list[BaseTool]:
    """Bind static LangChain tools for the Investigation role."""

    @tool
    def write_reproduction(relative_path: str, content: str) -> str:
        """Write a targeted reproduction test in the isolated reproduction workspace."""
        return toolkit.write_reproduction(relative_path=relative_path, content=content)

    @tool
    def run_check(check_name: str) -> str:
        """Run a configured repository check against the read-only baseline."""
        return toolkit.run_check(check_name=check_name)

    @tool
    def run_reproduction(test_path: str) -> str:
        """Run a written reproduction test inside the isolated Docker sandbox."""
        return toolkit.run_reproduction(test_path=test_path)

    return [*_common_read_tools(toolkit), write_reproduction, run_check, run_reproduction]


def create_implementation_tools(toolkit: WorkspaceToolKit) -> list[BaseTool]:
    """Bind static LangChain tools for the Implementation role."""

    @tool
    def apply_patch(relative_path: str, old_text: str, new_text: str) -> str:
        """Edit an existing file (unique old_text -> new_text) or create a new file."""
        return toolkit.apply_patch(
            relative_path=relative_path, old_text=old_text, new_text=new_text
        )

    @tool
    def inspect_diff() -> str:
        """Inspect the current unified diff of candidate changes against base commit."""
        return toolkit.inspect_diff()

    @tool
    def run_check(check_name: str) -> str:
        """Run a configured repository check against the candidate workspace."""
        return toolkit.run_check(check_name=check_name)

    return [*_common_read_tools(toolkit), apply_patch, inspect_diff, run_check]


def create_review_tools(toolkit: WorkspaceToolKit) -> list[BaseTool]:
    """Bind strictly read-only tools for the Independent Review role."""

    @tool
    def inspect_diff() -> str:
        """Inspect the candidate unified diff against base commit."""
        return toolkit.inspect_diff()

    return [*_common_read_tools(toolkit), inspect_diff]


def extract_model_usage_tokens(messages: list[Any]) -> tuple[int, int]:
    """Sum token counts from LangChain AIMessage usage_metadata if provided by model."""
    input_tokens = 0
    output_tokens = 0
    for msg in messages:
        meta = getattr(msg, "usage_metadata", None)
        if isinstance(meta, dict):
            input_tokens += int(meta.get("input_tokens", 0) or 0)
            output_tokens += int(meta.get("output_tokens", 0) or 0)
    return input_tokens, output_tokens
