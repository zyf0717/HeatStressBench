from __future__ import annotations

import os
import threading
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
    path = tmp_path / "state.json"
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
    assert not tuple(tmp_path.glob(".state.json.*.tmp"))


def test_atomic_write_exhaustion_preserves_target_and_cleans_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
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
    assert not tuple(tmp_path.glob(".state.json.*.tmp"))


def test_atomic_write_uses_unique_temporary_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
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
        name.startswith(".state.json.") and name.endswith(".tmp") for name in temporary_names
    )
    assert path.read_bytes() == b"two\n"


def test_state_read_retries_transient_windows_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path.mkdir(exist_ok=True)
    run_state.initialize(tmp_path, "run-test")
    state_path = tmp_path / "state.json"
    read_bytes = Path.read_bytes
    attempts = 0

    def transient(path: Path) -> bytes:
        nonlocal attempts
        if path == state_path:
            attempts += 1
            if attempts < 3:
                raise PermissionError("held by writer")
        return read_bytes(path)

    monkeypatch.setattr(run_state, "_WINDOWS", True)
    monkeypatch.setattr(Path, "read_bytes", transient)
    monkeypatch.setattr(run_state.time, "sleep", lambda _delay: None)

    assert run_state.read(tmp_path)["run_id"] == "run-test"
    assert attempts == 3


def test_state_read_does_not_retry_malformed_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "state.json").write_bytes(b"not-json\n")
    sleeps: list[float] = []
    monkeypatch.setattr(run_state, "_WINDOWS", True)
    monkeypatch.setattr(run_state.time, "sleep", sleeps.append)

    with pytest.raises(RunError, match="run state is invalid"):
        run_state.read(tmp_path)

    assert sleeps == []


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing semantics regression")
def test_atomic_write_waits_for_open_windows_reader(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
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


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing semantics regression")
def test_state_updates_tolerate_concurrent_windows_readers(tmp_path: Path) -> None:
    run_state.initialize(tmp_path, "run-test")
    stopped = threading.Event()
    errors: list[BaseException] = []

    def read_repeatedly() -> None:
        while not stopped.is_set():
            try:
                run_state.read(tmp_path)
            except BaseException as error:
                errors.append(error)
                return

    reader = threading.Thread(target=read_repeatedly)
    reader.start()
    try:
        for value in range(100):
            run_state.update(tmp_path, lambda state, value=value: state.update(counter=value))
    finally:
        stopped.set()
        reader.join(timeout=2)

    assert not errors
    assert run_state.read(tmp_path)["counter"] == 99
