"""Unit tests for migrations discovery and LangGraph checkpoint crash/resume."""

from __future__ import annotations

from pathlib import Path
from typing import TypedDict

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from orrry.persistence import MigrationError, discover_migrations


class _DummyState(TypedDict):
    calls: list[str]
    done: bool


def test_discover_migrations_orders_numbered_files_and_rejects_invalid_names(
    tmp_path: Path,
) -> None:
    (tmp_path / "002_second.sql").write_text("SELECT 2;", encoding="utf-8")
    (tmp_path / "001_first.sql").write_text("SELECT 1;", encoding="utf-8")

    found = discover_migrations(tmp_path)
    assert [v for v, _, _ in found] == ["001_first", "002_second"]

    (tmp_path / "bad_name.sql").write_text("SELECT 3;", encoding="utf-8")
    with pytest.raises(MigrationError, match="Invalid migration filename"):
        discover_migrations(tmp_path)


def test_mocked_graph_crash_and_resume_skips_completed_stage() -> None:
    executions: list[str] = []
    should_crash = {"value": True}

    def stage_one(state: _DummyState) -> dict[str, object]:
        executions.append("stage_one")
        return {"calls": [*state["calls"], "stage_one"]}

    def stage_two(state: _DummyState) -> dict[str, object]:
        executions.append("stage_two")
        if should_crash["value"]:
            raise RuntimeError("simulated worker crash")
        return {"calls": [*state["calls"], "stage_two"], "done": True}

    builder = StateGraph(_DummyState)
    builder.add_node("stage_one", stage_one)
    builder.add_node("stage_two", stage_two)
    builder.add_edge(START, "stage_one")
    builder.add_edge("stage_one", "stage_two")
    builder.add_edge("stage_two", END)

    checkpointer = InMemorySaver()
    graph = builder.compile(checkpointer=checkpointer)
    config = {"configurable": {"thread_id": "run-crash-test"}}

    with pytest.raises(RuntimeError, match="simulated worker crash"):
        graph.invoke({"calls": [], "done": False}, config=config)

    assert executions == ["stage_one", "stage_two"]

    # On resume with None input, stage_one is NOT re-executed; stage_two resumes cleanly.
    should_crash["value"] = False
    resumed = graph.invoke(None, config=config)
    assert resumed["done"] is True
    assert resumed["calls"] == ["stage_one", "stage_two"]
    assert executions == ["stage_one", "stage_two", "stage_two"]
