"""Atomic mutable state for resolved runs."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from time import perf_counter_ns

from heatstressbench.app.run.common import now
from heatstressbench.app.run.timings import record
from heatstressbench.errors import RunError
from heatstressbench.framework.records import atomic_write, canonical_json

STATE_FILENAME = "state.json"
_LOCKS: dict[Path, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_WINDOWS = os.name == "nt"
_WINDOWS_READ_TIMEOUT_SECONDS = 5.0
_WINDOWS_READ_INITIAL_DELAY_SECONDS = 0.01
_WINDOWS_READ_MAX_DELAY_SECONDS = 0.25


def _lock(root: Path) -> threading.RLock:
    key = root.resolve()
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


def _read_bytes(path: Path) -> bytes:
    if not _WINDOWS:
        return path.read_bytes()
    deadline = time.monotonic() + _WINDOWS_READ_TIMEOUT_SECONDS
    delay = _WINDOWS_READ_INITIAL_DELAY_SECONDS
    while True:
        try:
            return path.read_bytes()
        except (FileNotFoundError, PermissionError):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, _WINDOWS_READ_MAX_DELAY_SECONDS)


def read(root: Path) -> dict[str, object]:
    path = root / STATE_FILENAME
    try:
        content = _read_bytes(path)
        value = json.loads(content)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RunError(f"run state is invalid: {path}") from error
    if not isinstance(value, dict):
        raise RunError(f"run state is invalid: {path}")
    if canonical_json(value) != content:
        raise RunError(f"run state is not canonical JSON: {path}")
    if (
        value.get("format_version") != 2
        or not isinstance(value.get("run_id"), str)
        or not isinstance(value.get("units"), dict)
    ):
        raise RunError(f"run state structure differs: {path}")
    return value


def initialize(root: Path, run_id: str) -> dict[str, object]:
    created = now()
    value: dict[str, object] = {
        "analysis": {"completed_at_utc": None, "failure": None, "status": "pending"},
        "execution": {"completed_at_utc": None, "failure": None, "status": "pending"},
        "finished_at_utc": None,
        "format_version": 2,
        "phase": "preparing",
        "run_id": run_id,
        "started_at_utc": created,
        "units": {},
        "updated_at_utc": created,
        "verification": {"completed_at_utc": None, "failure": None, "status": "pending"},
    }
    started = perf_counter_ns()
    atomic_write(root / STATE_FILENAME, canonical_json(value))
    record(root, "checkpoint_write", perf_counter_ns() - started)
    return value


def update(root: Path, mutation: object) -> dict[str, object]:
    """Apply one in-process serialized mutation and atomically replace state.json."""

    with _lock(root):
        value = read(root)
        mutation(value)  # type: ignore[operator]
        value["updated_at_utc"] = now()
        started = perf_counter_ns()
        atomic_write(root / STATE_FILENAME, canonical_json(value))
        record(root, "checkpoint_write", perf_counter_ns() - started)
        return value


def unit_key(shard_id: str, target: str) -> str:
    return f"{shard_id}::{target}"


def unit(root: Path, key: str) -> dict[str, object] | None:
    units = read(root)["units"]
    assert isinstance(units, dict)
    value = units.get(key)
    if value is not None and not isinstance(value, dict):
        return None
    return value


def write_unit(root: Path, key: str, value: dict[str, object]) -> None:
    def mutate(state: dict[str, object]) -> None:
        units = state["units"]
        assert isinstance(units, dict)
        units[key] = value

    update(root, mutate)


def set_phase(
    root: Path,
    phase: str,
    *,
    section: str | None = None,
    status: str | None = None,
    failure: str | None = None,
    terminal: bool = False,
) -> dict[str, object]:
    if not (root / STATE_FILENAME).is_file():
        initialize(root, f"run-{root.name}")

    def mutate(state: dict[str, object]) -> None:
        state["phase"] = phase
        if terminal:
            state["finished_at_utc"] = now()
        if section is not None:
            record = state[section]
            assert isinstance(record, dict)
            record["status"] = status
            record["failure"] = failure
            if status in {"failed", "succeeded"}:
                record["completed_at_utc"] = now()

    return update(root, mutate)
