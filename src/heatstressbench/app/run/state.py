"""Transactional mutable state for resolved runs."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from time import perf_counter_ns

from heatstressbench.app.manifests import RUN_CONTRACT_VERSION
from heatstressbench.app.run.common import now
from heatstressbench.app.run.timings import record
from heatstressbench.errors import RunError
from heatstressbench.framework.records import canonical_json

STATE_FILENAME = "state.sqlite"
STATE_FORMAT_VERSION = 4
BUSY_TIMEOUT_MILLISECONDS = 30_000
_AGGREGATE_FIELDS = {
    "analysis",
    "execution",
    "finished_at_utc",
    "format_version",
    "phase",
    "run_id",
    "started_at_utc",
    "updated_at_utc",
    "verification",
}
_UNIT_FIELDS = {
    "attempts",
    "failure",
    "manifest_type",
    "manifest_version",
    "result",
    "shard_id",
    "status",
    "target_id",
    "verification",
}
_COMPARISON_UNIT_FIELDS = _UNIT_FIELDS | {"projection"}
_PERFORMANCE_UNIT_FIELDS = _UNIT_FIELDS | {"kind", "ordinal"}
_SCHEMA = (
    "CREATE TABLE run_state (key TEXT PRIMARY KEY, value_json TEXT NOT NULL)",
    """CREATE TABLE units (
        unit_key TEXT PRIMARY KEY,
        shard_id TEXT NOT NULL,
        target_id TEXT NOT NULL,
        status TEXT NOT NULL,
        verified INTEGER NOT NULL DEFAULT 0,
        state_json TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL
    )""",
    "CREATE INDEX units_status_idx ON units(status)",
    "CREATE INDEX units_verified_idx ON units(verified)",
)


def _path(root: Path) -> Path:
    return root / STATE_FILENAME


def _json_value(value: object) -> str:
    canonical_json({"value": value})
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _decode_value(content: object, *, label: str) -> object:
    if not isinstance(content, str):
        raise RunError(f"run state {label} is invalid")
    try:
        value = json.loads(content)
    except json.JSONDecodeError as error:
        raise RunError(f"run state {label} is invalid") from error
    if _json_value(value) != content:
        raise RunError(f"run state {label} is not canonical JSON")
    return value


def _require_database(root: Path) -> Path:
    path = _path(root)
    if path.is_symlink() or not path.is_file():
        raise RunError(f"run state is unavailable or unsafe: {path}")
    return path


def _connect(root: Path) -> sqlite3.Connection:
    path = _require_database(root)
    try:
        connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MILLISECONDS / 1_000)
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MILLISECONDS}")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        mode = connection.execute("PRAGMA journal_mode").fetchone()
        if mode is None or str(mode[0]).casefold() != "wal":
            connection.close()
            raise RunError(f"run state journal mode differs: {path}")
        return connection
    except sqlite3.Error as error:
        raise RunError(f"run state is invalid: {path}") from error


def _read_run_state(connection: sqlite3.Connection, root: Path) -> dict[str, object]:
    try:
        rows = connection.execute("SELECT key, value_json FROM run_state").fetchall()
    except sqlite3.Error as error:
        raise RunError(f"run state is invalid: {_path(root)}") from error
    value = {
        str(row["key"]): _decode_value(row["value_json"], label=str(row["key"])) for row in rows
    }
    if (
        set(value) != _AGGREGATE_FIELDS
        or value.get("format_version") != STATE_FORMAT_VERSION
        or not isinstance(value.get("run_id"), str)
        or not all(
            isinstance(value.get(field), dict)
            for field in ("analysis", "execution", "verification")
        )
    ):
        raise RunError(f"run state structure differs: {_path(root)}")
    return value


def _write_run_state(connection: sqlite3.Connection, value: dict[str, object]) -> None:
    if set(value) != _AGGREGATE_FIELDS:
        raise RunError("run state structure differs")
    rows = [(key, _json_value(item)) for key, item in sorted(value.items())]
    connection.execute("DELETE FROM run_state")
    connection.executemany("INSERT INTO run_state(key, value_json) VALUES (?, ?)", rows)


def initialize(root: Path, run_id: str) -> dict[str, object]:
    path = _path(root)
    if path.is_symlink() or path.exists():
        raise RunError(f"run state already exists or is unsafe: {path}")
    created = now()
    value: dict[str, object] = {
        "analysis": {"completed_at_utc": None, "failure": None, "status": "pending"},
        "execution": {"completed_at_utc": None, "failure": None, "status": "pending"},
        "finished_at_utc": None,
        "format_version": STATE_FORMAT_VERSION,
        "phase": "preparing",
        "run_id": run_id,
        "started_at_utc": created,
        "updated_at_utc": created,
        "verification": {"completed_at_utc": None, "failure": None, "status": "pending"},
    }
    started = perf_counter_ns()
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MILLISECONDS / 1_000)
        connection.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MILLISECONDS}")
        if str(connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]).casefold() != "wal":
            raise RunError(f"run state journal mode differs: {path}")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        for statement in _SCHEMA:
            connection.execute(statement)
        _write_run_state(connection, value)
        connection.commit()
    except (sqlite3.Error, OSError) as error:
        if connection is not None:
            connection.rollback()
            connection.close()
            connection = None
        for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
            candidate.unlink(missing_ok=True)
        raise RunError(f"run state could not be initialized: {path}") from error
    finally:
        if connection is not None:
            connection.close()
    record(root, "state_checkpoint_write", perf_counter_ns() - started)
    return value


def read_run_state(root: Path) -> dict[str, object]:
    with closing(_connect(root)) as connection:
        return _read_run_state(connection, root)


@contextmanager
def keepalive(root: Path) -> Iterator[None]:
    """Keep WAL active while operations use independent transactional connections."""

    connection = _connect(root)
    try:
        yield
    finally:
        connection.close()


def update_run_state(
    root: Path, mutation: Callable[[dict[str, object]], None]
) -> dict[str, object]:
    started = perf_counter_ns()
    try:
        with closing(_connect(root)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            value = _read_run_state(connection, root)
            mutation(value)
            value["updated_at_utc"] = now()
            _write_run_state(connection, value)
            connection.commit()
    except sqlite3.Error as error:
        raise RunError(f"run state update failed: {_path(root)}") from error
    record(root, "state_checkpoint_write", perf_counter_ns() - started)
    return value


def unit_key(shard_id: str, target: str) -> str:
    return f"{shard_id}::{target}"


def _unit_identity(key: str, value: dict[str, object]) -> tuple[str, str, str, int]:
    fields = set(value)
    status = value.get("status")
    target = value.get("target_id")
    shard = value.get("shard_id")
    verification = value.get("verification")
    if (
        fields not in (_COMPARISON_UNIT_FIELDS, _PERFORMANCE_UNIT_FIELDS)
        or value.get("manifest_type") != "run-state"
        or value.get("manifest_version") != RUN_CONTRACT_VERSION
        or status not in {"failed", "running", "succeeded"}
        or not isinstance(target, str)
        or not isinstance(shard, str)
        or not isinstance(value.get("attempts"), list)
        or (value.get("failure") is not None and not isinstance(value.get("failure"), str))
        or (value.get("result") is not None and not isinstance(value.get("result"), dict))
        or key != unit_key(shard, target)
        or (
            verification is not None
            and (not isinstance(verification, dict) or verification.get("status") != "succeeded")
        )
    ):
        raise RunError(f"run unit state differs: {key}")
    if (
        fields == _COMPARISON_UNIT_FIELDS
        and value.get("projection") is not None
        and not isinstance(value.get("projection"), dict)
    ):
        raise RunError(f"run unit state differs: {key}")
    if fields == _PERFORMANCE_UNIT_FIELDS and (
        not isinstance(value.get("kind"), str)
        or not isinstance(value.get("ordinal"), int)
        or isinstance(value.get("ordinal"), bool)
        or int(value["ordinal"]) < 1
    ):
        raise RunError(f"run unit state differs: {key}")
    verified = int(isinstance(verification, dict))
    return shard, target, status, verified


def _decode_unit(key: str, content: object) -> dict[str, object]:
    value = _decode_value(content, label=key)
    if not isinstance(value, dict) or canonical_json(value).decode("utf-8").rstrip("\n") != content:
        raise RunError(f"run unit state is invalid: {key}")
    _unit_identity(key, value)
    return value


def unit(root: Path, key: str) -> dict[str, object] | None:
    try:
        with closing(_connect(root)) as connection:
            row = connection.execute(
                "SELECT state_json FROM units WHERE unit_key = ?", (key,)
            ).fetchone()
    except sqlite3.Error as error:
        raise RunError(f"run unit state is invalid: {key}") from error
    return None if row is None else _decode_unit(key, row["state_json"])


def _checkpoint_unit(
    root: Path,
    key: str,
    value: dict[str, object],
    *,
    expected_status: str | object | None,
) -> None:
    shard, target, status, verified = _unit_identity(key, value)
    content = canonical_json(value).decode("utf-8").rstrip("\n")
    updated = now()
    started = perf_counter_ns()
    try:
        with closing(_connect(root)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if expected_status is _ANY_STATUS:
                connection.execute(
                    """INSERT INTO units(
                        unit_key, shard_id, target_id, status, verified, state_json, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(unit_key) DO UPDATE SET
                        shard_id=excluded.shard_id,
                        target_id=excluded.target_id,
                        status=excluded.status,
                        verified=excluded.verified,
                        state_json=excluded.state_json,
                        updated_at_utc=excluded.updated_at_utc""",
                    (key, shard, target, status, verified, content, updated),
                )
            elif expected_status is None:
                try:
                    connection.execute(
                        """INSERT INTO units(
                            unit_key, shard_id, target_id, status, verified, state_json,
                            updated_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (key, shard, target, status, verified, content, updated),
                    )
                except sqlite3.IntegrityError as error:
                    raise RunError(f"run unit prior state differs: {key}") from error
            else:
                cursor = connection.execute(
                    """UPDATE units SET
                        shard_id=?, target_id=?, status=?, verified=?, state_json=?, updated_at_utc=?
                    WHERE unit_key=? AND status=?""",
                    (shard, target, status, verified, content, updated, key, expected_status),
                )
                if cursor.rowcount != 1:
                    raise RunError(f"run unit prior state differs: {key}")
            connection.execute(
                "UPDATE run_state SET value_json=? WHERE key='updated_at_utc'",
                (_json_value(updated),),
            )
            connection.commit()
    except sqlite3.Error as error:
        raise RunError(f"run unit checkpoint failed: {key}") from error
    record(root, "unit_checkpoint_write", perf_counter_ns() - started)


_ANY_STATUS = object()


def write_unit(root: Path, key: str, value: dict[str, object]) -> None:
    _checkpoint_unit(root, key, value, expected_status=_ANY_STATUS)


def transition_unit(
    root: Path,
    key: str,
    value: dict[str, object],
    *,
    expected_status: str | None,
) -> None:
    _checkpoint_unit(root, key, value, expected_status=expected_status)


def iter_units(root: Path) -> Iterator[tuple[str, dict[str, object]]]:
    try:
        with closing(_connect(root)) as connection:
            rows = connection.execute(
                "SELECT unit_key, state_json FROM units ORDER BY unit_key"
            ).fetchall()
    except sqlite3.Error as error:
        raise RunError(f"run unit state is invalid: {_path(root)}") from error
    for row in rows:
        key = str(row["unit_key"])
        yield key, _decode_unit(key, row["state_json"])


def unit_keys(root: Path) -> set[str]:
    try:
        with closing(_connect(root)) as connection:
            return {
                str(row[0]) for row in connection.execute("SELECT unit_key FROM units").fetchall()
            }
    except sqlite3.Error as error:
        raise RunError(f"run unit state is invalid: {_path(root)}") from error


def unit_counts(root: Path) -> dict[str, int]:
    counts = {status: 0 for status in ("failed", "running", "succeeded")}
    try:
        with closing(_connect(root)) as connection:
            rows = connection.execute(
                "SELECT status, COUNT(*) FROM units GROUP BY status"
            ).fetchall()
    except sqlite3.Error as error:
        raise RunError(f"run unit state is invalid: {_path(root)}") from error
    for status, count in rows:
        if status not in counts:
            raise RunError(f"run unit status differs: {status}")
        counts[str(status)] = int(count)
    return counts


def incomplete_units(root: Path) -> tuple[tuple[str, str, str], ...]:
    queries = (
        """SELECT unit_key, shard_id, target_id FROM units INDEXED BY units_status_idx
        WHERE status IN ('failed', 'running')""",
        """SELECT unit_key, shard_id, target_id FROM units INDEXED BY units_verified_idx
        WHERE verified = 0 AND status = 'succeeded'""",
    )
    try:
        with closing(_connect(root)) as connection:
            rows = [row for query in queries for row in connection.execute(query).fetchall()]
    except sqlite3.Error as error:
        raise RunError(f"run unit state is invalid: {_path(root)}") from error
    return tuple(sorted((str(row[0]), str(row[1]), str(row[2])) for row in rows))


def backup(root: Path, destination: Path) -> None:
    if destination.is_symlink() or destination.exists():
        raise RunError(f"run state backup is unsafe: {destination}")
    try:
        with closing(_connect(root)) as source, closing(sqlite3.connect(destination)) as target:
            source.backup(target)
    except (OSError, sqlite3.Error) as error:
        destination.unlink(missing_ok=True)
        raise RunError(f"run state backup failed: {destination}") from error


def set_phase(
    root: Path,
    phase: str,
    *,
    section: str | None = None,
    status: str | None = None,
    failure: str | None = None,
    terminal: bool = False,
) -> dict[str, object]:
    def mutate(state: dict[str, object]) -> None:
        state["phase"] = phase
        if terminal:
            state["finished_at_utc"] = now()
        if section is not None:
            lifecycle = state[section]
            assert isinstance(lifecycle, dict)
            lifecycle["status"] = status
            lifecycle["failure"] = failure
            if status in {"failed", "succeeded"}:
                lifecycle["completed_at_utc"] = now()

    return update_run_state(root, mutate)


def _fail_running_execution(root: Path, failure: str) -> dict[str, object]:
    def mutate(state: dict[str, object]) -> None:
        execution = state["execution"]
        assert isinstance(execution, dict)
        if execution.get("status") != "running":
            return
        completed = now()
        state["phase"] = "failed"
        state["finished_at_utc"] = completed
        execution["status"] = "failed"
        execution["failure"] = failure
        execution["completed_at_utc"] = completed

    return update_run_state(root, mutate)


@contextmanager
def running_execution(root: Path) -> Iterator[None]:
    """Checkpoint any controlled escape from active execution as terminal failure."""

    try:
        set_phase(root, "running", section="execution", status="running")
        yield
    except BaseException as error:
        detail = str(error).strip()
        failure = type(error).__name__ + (f": {detail}" if detail else "")
        try:
            _fail_running_execution(root, failure)
        except Exception as checkpoint_error:
            error.add_note(f"could not checkpoint interrupted execution: {checkpoint_error}")
        raise
