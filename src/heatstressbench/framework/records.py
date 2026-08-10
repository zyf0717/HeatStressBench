"""Canonical local records and content identity."""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

from heatstressbench.errors import RecordError

_WINDOWS = os.name == "nt"
_WINDOWS_REPLACE_TIMEOUT_SECONDS = 5.0
_WINDOWS_REPLACE_INITIAL_DELAY_SECONDS = 0.01
_WINDOWS_REPLACE_MAX_DELAY_SECONDS = 0.25


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _validate(value: object) -> None:
    if value is None or isinstance(value, (bool, str)):
        return
    if isinstance(value, int) and not isinstance(value, bool):
        if -(2**53) + 1 <= value <= (2**53) - 1:
            return
        raise RecordError("record integer is not exactly representable")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise RecordError("record object keys must be strings")
            _validate(key)
            _validate(item)
        return
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for item in value:
            _validate(item)
        return
    raise RecordError(f"unsupported record value: {type(value).__name__}")


def canonical_json(value: Mapping[str, object]) -> bytes:
    _validate(value)
    return (
        json.dumps(
            value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        )
        + "\n"
    ).encode("utf-8")


# Compact aliases used by the scientific modules.
canonical_json_bytes = canonical_json
sha256_hex = sha256_bytes


def read_object(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RecordError(f"invalid JSON record: {path}") from error
    if not isinstance(value, dict):
        raise RecordError(f"JSON record must be an object: {path}")
    return value


def _replace(temporary: Path, path: Path) -> None:
    if not _WINDOWS:
        os.replace(temporary, path)
        return
    deadline = time.monotonic() + _WINDOWS_REPLACE_TIMEOUT_SECONDS
    delay = _WINDOWS_REPLACE_INITIAL_DELAY_SECONDS
    while True:
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, _WINDOWS_REPLACE_MAX_DELAY_SECONDS)


def atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}-{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        _replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def write_json(path: Path, value: object) -> None:
    if not isinstance(value, Mapping):
        raise RecordError("JSON output must be an object")
    atomic_write(path, json.dumps(value, indent=2, sort_keys=True).encode("utf-8") + b"\n")


def write_exclusive(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(content)


def safe_relative(value: str) -> Path:
    path = Path(value)
    if not value or path.is_absolute() or ".." in path.parts:
        raise RecordError(f"unsafe relative path: {value}")
    return path


def file_inventory(root: Path) -> list[dict[str, object]]:
    if not root.is_dir():
        raise RecordError(f"artifact directory is unavailable: {root}")
    return [
        {
            "path": path.relative_to(root).as_posix(),
            "sha256": sha256_file(path),
            "size": path.stat().st_size,
        }
        for path in sorted(root.rglob("*"))
        if path.is_file()
    ]
