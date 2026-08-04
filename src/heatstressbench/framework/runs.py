"""Atomic exploratory run state."""

from __future__ import annotations

from pathlib import Path

from heatstressbench.errors import RunError
from heatstressbench.framework.records import atomic_write, canonical_json, read_object


def load_state(workspace: Path) -> dict[str, object] | None:
    path = workspace / "state.json"
    return read_object(path) if path.exists() else None


def write_state(workspace: Path, state: dict[str, object]) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    atomic_write(workspace / "state.json", canonical_json(state))


def require_completed(workspace: Path) -> dict[str, object]:
    state = load_state(workspace)
    if state is None or state.get("completed") is not True:
        raise RunError(f"run is incomplete: {workspace}")
    return state
