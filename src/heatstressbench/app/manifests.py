"""Small, open manifest contracts used at application boundaries."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from heatstressbench.errors import RecordError
from heatstressbench.framework.records import read_object, safe_relative, sha256_file

RUN_CONTRACT_VERSION = "3.0"
_CONTRACT_VERSION = re.compile(r"^(?P<major>[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)$")


def compatible_run_contract(value: object) -> bool:
    """Accept this run-contract major up to the reader's current minor."""

    current = _CONTRACT_VERSION.fullmatch(RUN_CONTRACT_VERSION)
    candidate = _CONTRACT_VERSION.fullmatch(value) if isinstance(value, str) else None
    assert current is not None
    return bool(
        candidate
        and candidate["major"] == current["major"]
        and int(candidate["minor"]) <= int(current["minor"])
    )


def require_fields(
    value: Mapping[str, object],
    required: Mapping[str, type | tuple[type, ...]],
    *,
    label: str,
) -> None:
    """Validate fields consumed by a handler while allowing extensions."""

    for name, expected in required.items():
        item = value.get(name)
        if not isinstance(item, expected) or (isinstance(item, bool) and expected is int):
            raise RecordError(f"{label} field is invalid: {name}")


def load_manifest(
    path: Path,
    *,
    required: Mapping[str, type | tuple[type, ...]] | None = None,
    label: str = "manifest",
) -> dict[str, Any]:
    """Load an object manifest and validate only the caller's required core."""

    value = read_object(path)
    if required:
        require_fields(value, required, label=label)
    return value


def declared_artifacts(root: Path, records: object) -> dict[str, Path]:
    """Resolve and integrity-check declared files without closing the directory."""

    if not isinstance(records, list) or not records:
        raise RecordError("manifest artifacts are unavailable")
    root = root.resolve()
    resolved: dict[str, Path] = {}
    for value in records:
        if not isinstance(value, dict):
            raise RecordError("manifest artifact is invalid")
        require_fields(value, {"role": str, "path": str, "sha256": str}, label="artifact")
        role = str(value["role"])
        relative = safe_relative(str(value["path"]))
        if not role or not relative:
            raise RecordError("manifest artifact identity is invalid")
        declared = root / relative
        try:
            path = declared.resolve(strict=True)
        except OSError as error:
            raise RecordError(f"manifest artifact is unavailable: {relative}") from error
        if declared.is_symlink() or not path.is_relative_to(root) or not path.is_file():
            raise RecordError(f"manifest artifact path is unsafe: {relative}")
        if role in resolved or sha256_file(path) != value["sha256"]:
            raise RecordError(f"manifest artifact integrity differs: {relative}")
        size = value.get("size")
        if size is not None and (
            not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
            or path.stat().st_size != size
        ):
            raise RecordError(f"manifest artifact size differs: {relative}")
        resolved[role] = path
    return resolved
