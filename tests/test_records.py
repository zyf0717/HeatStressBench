from __future__ import annotations

import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from heatstressbench.app.run import state as run_state
from heatstressbench.errors import RunError
from heatstressbench.framework import records


def test_atomic_write_retries_transient_windows_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "record.json"
    path.write_bytes(b"old\n")
    replace = records.os.replace
    attempts = 0

    def transient(source: Path, destination: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("held by reader")
        replace(source, destination)

    monkeypatch.setattr(records, "_WINDOWS", True)
    monkeypatch.setattr(records.os, "replace", transient)
    monkeypatch.setattr(records.time, "sleep", lambda _delay: None)

    records.atomic_write(path, b"new\n")

    assert attempts == 3
    assert path.read_bytes() == b"new\n"
    assert not tuple(tmp_path.glob(".record.json.*.tmp"))


def test_atomic_write_exhaustion_preserves_target_and_cleans_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "record.json"
    path.write_bytes(b"old\n")

    monkeypatch.setattr(records, "_WINDOWS", True)
    monkeypatch.setattr(records, "_WINDOWS_REPLACE_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(
        records.os,
        "replace",
        lambda _source, _destination: (_ for _ in ()).throw(PermissionError("persistent")),
    )

    with pytest.raises(PermissionError, match="persistent"):
        records.atomic_write(path, b"new\n")

    assert path.read_bytes() == b"old\n"
    assert not tuple(tmp_path.glob(".record.json.*.tmp"))


def test_atomic_write_uses_unique_temporary_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "record.json"
    temporary_names: list[str] = []
    replace = records._replace

    def capture(source: Path, destination: Path) -> None:
        temporary_names.append(source.name)
        replace(source, destination)

    monkeypatch.setattr(records, "_replace", capture)

    records.atomic_write(path, b"one\n")
    records.atomic_write(path, b"two\n")

    assert len(set(temporary_names)) == 2
    assert all(
        name.startswith(".record.json.") and name.endswith(".tmp") for name in temporary_names
    )
    assert path.read_bytes() == b"two\n"


def _unit(shard: str, target: str, status: str = "running") -> dict[str, object]:
    return {
        "attempts": [],
        "failure": None,
        "manifest_type": "run-state",
        "manifest_version": "7.0",
        "projection": None,
        "result": None,
        "shard_id": shard,
        "status": status,
        "target_id": target,
        "verification": None,
    }


def test_sqlite_state_initializes_required_schema_and_pragmas(tmp_path: Path) -> None:
    state = run_state.initialize(tmp_path, "run-test")
    path = tmp_path / "state.sqlite"

    with sqlite3.connect(path) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

    assert tables == {"run_state", "units"}
    assert {"units_status_idx", "units_verified_idx"} <= indexes
    assert state["format_version"] == 4
    assert run_state.read_run_state(tmp_path) == state


def test_sqlite_state_initialization_failure_removes_partial_files(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(run_state, "_SCHEMA", ("INVALID SQL",))

    with pytest.raises(RunError, match="run state could not be initialized"):
        run_state.initialize(tmp_path, "run-test")

    assert not any(tmp_path.glob("state.sqlite*"))


def test_unit_writes_are_isolated_and_idempotent(tmp_path: Path) -> None:
    run_state.initialize(tmp_path, "run-test")
    first = _unit("shard-a", "target-a")
    second = _unit("shard-b", "target-b")
    run_state.write_unit(tmp_path, "shard-a::target-a", first)
    with sqlite3.connect(tmp_path / "state.sqlite") as connection:
        before = connection.execute(
            "SELECT state_json, updated_at_utc FROM units WHERE unit_key='shard-a::target-a'"
        ).fetchone()

    run_state.write_unit(tmp_path, "shard-b::target-b", second)
    run_state.write_unit(tmp_path, "shard-b::target-b", second)

    with sqlite3.connect(tmp_path / "state.sqlite") as connection:
        after = connection.execute(
            "SELECT state_json, updated_at_utc FROM units WHERE unit_key='shard-a::target-a'"
        ).fetchone()
        count = connection.execute("SELECT COUNT(*) FROM units").fetchone()[0]
    assert after == before
    assert count == 2


def test_conditional_transition_fails_closed(tmp_path: Path) -> None:
    run_state.initialize(tmp_path, "run-test")
    key = "shard-a::target-a"
    running = _unit("shard-a", "target-a")
    run_state.transition_unit(tmp_path, key, running, expected_status=None)
    succeeded = {**running, "status": "succeeded", "verification": {"status": "succeeded"}}
    run_state.transition_unit(tmp_path, key, succeeded, expected_status="running")

    with pytest.raises(RunError, match="prior state differs"):
        run_state.transition_unit(tmp_path, key, running, expected_status="running")

    assert run_state.unit(tmp_path, key) == succeeded


def test_unit_records_require_one_exact_current_shape(tmp_path: Path) -> None:
    run_state.initialize(tmp_path, "run-test")
    comparison = _unit("shard-a", "target-a")
    comparison["extra"] = "unsupported"
    with pytest.raises(RunError, match="state differs"):
        run_state.write_unit(tmp_path, "shard-a::target-a", comparison)

    shard = "performance::observation::0001"
    key = f"{shard}::target-a"
    performance = {
        "attempts": [],
        "failure": None,
        "kind": "observation",
        "manifest_type": "run-state",
        "manifest_version": "7.0",
        "ordinal": 1,
        "result": {},
        "shard_id": shard,
        "status": "succeeded",
        "target_id": "target-a",
        "verification": None,
    }
    run_state.write_unit(tmp_path, key, performance)
    assert run_state.incomplete_units(tmp_path) == ((key, shard, "target-a"),)

    performance["verification"] = {"status": "succeeded"}
    run_state.write_unit(tmp_path, key, performance)
    assert run_state.incomplete_units(tmp_path) == ()


def test_concurrent_workers_checkpoint_distinct_units(tmp_path: Path) -> None:
    run_state.initialize(tmp_path, "run-test")

    def checkpoint(index: int) -> None:
        shard = f"shard-{index:03d}"
        run_state.write_unit(tmp_path, f"{shard}::target", _unit(shard, "target"))

    with ThreadPoolExecutor(max_workers=8) as executor:
        tuple(executor.map(checkpoint, range(50)))

    assert len(run_state.unit_keys(tmp_path)) == 50
    assert run_state.unit_counts(tmp_path) == {"failed": 0, "running": 50, "succeeded": 0}


def test_incomplete_queries_use_indexes_and_do_not_parse_successes(tmp_path: Path) -> None:
    run_state.initialize(tmp_path, "run-test")
    for index, status in enumerate(("running", "failed", "succeeded")):
        shard = f"shard-{index}"
        value = _unit(shard, "target", status)
        if status == "succeeded":
            value["verification"] = {"status": "succeeded"}
        run_state.write_unit(tmp_path, f"{shard}::target", value)

    assert {record[0] for record in run_state.incomplete_units(tmp_path)} == {
        "shard-0::target",
        "shard-1::target",
    }
    with sqlite3.connect(tmp_path / "state.sqlite") as connection:
        status_plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT unit_key FROM units INDEXED BY units_status_idx "
            "WHERE status IN ('failed', 'running')"
        ).fetchall()
        verified_plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT unit_key FROM units INDEXED BY units_verified_idx "
            "WHERE verified=0 AND status='succeeded'"
        ).fetchall()
    assert "units_status_idx" in " ".join(str(row) for row in status_plan)
    assert "units_verified_idx" in " ".join(str(row) for row in verified_plan)


def test_interrupted_transaction_preserves_valid_database(tmp_path: Path) -> None:
    run_state.initialize(tmp_path, "run-test")
    path = tmp_path / "state.sqlite"
    connection = sqlite3.connect(path)
    connection.execute("BEGIN IMMEDIATE")
    connection.execute(
        "INSERT INTO units VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("partial::target", "partial", "target", "running", 0, "{}", "now"),
    )
    connection.rollback()
    connection.close()

    assert run_state.unit_keys(tmp_path) == set()
    with sqlite3.connect(path) as check:
        assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_aggregate_updates_do_not_touch_units_and_backup_is_consistent(tmp_path: Path) -> None:
    run_state.initialize(tmp_path, "run-test")
    value = _unit("shard", "target")
    run_state.write_unit(tmp_path, "shard::target", value)
    with sqlite3.connect(tmp_path / "state.sqlite") as connection:
        before = connection.execute("SELECT * FROM units").fetchall()

    run_state.update_run_state(tmp_path, lambda state: state.update(phase="running"))
    destination = tmp_path / "backup.sqlite"
    run_state.backup(tmp_path, destination)

    with sqlite3.connect(tmp_path / "state.sqlite") as connection:
        after = connection.execute("SELECT * FROM units").fetchall()
    with sqlite3.connect(destination) as connection:
        backed_up = connection.execute("SELECT unit_key FROM units").fetchall()
    assert after == before
    assert backed_up == [("shard::target",)]


def test_state_rejects_prior_format_and_aggregate_extensions(tmp_path: Path) -> None:
    initial = run_state.initialize(tmp_path, "run-test")

    with pytest.raises(RunError, match="structure differs"):
        run_state.update_run_state(tmp_path, lambda state: state.update(extra="unsupported"))
    assert run_state.read_run_state(tmp_path) == initial

    with sqlite3.connect(tmp_path / "state.sqlite") as connection:
        connection.execute("UPDATE run_state SET value_json='3' WHERE key='format_version'")
    with pytest.raises(RunError, match="structure differs"):
        run_state.read_run_state(tmp_path)


def test_state_mutation_requires_existing_database(tmp_path: Path) -> None:
    with pytest.raises(RunError, match="unavailable or unsafe"):
        run_state.set_phase(tmp_path, "running")

    assert not (tmp_path / "state.sqlite").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing semantics regression")
def test_atomic_write_waits_for_open_windows_reader(tmp_path: Path) -> None:
    path = tmp_path / "record.json"
    path.write_bytes(b"old\n")
    reader = path.open("rb")
    reader.read(1)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            write = executor.submit(records.atomic_write, path, b"new\n")
            time.sleep(0.05)
            assert not write.done()
            reader.close()
            write.result(timeout=2)
    finally:
        reader.close()

    assert path.read_bytes() == b"new\n"
