"""Read the single packaged resource index or an explicit local definition."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
from typing import Any

from heatstressbench.app.manifests import load_manifest, require_fields
from heatstressbench.errors import RecordError
from heatstressbench.framework.records import safe_relative, sha256_file

_ROOT = files("heatstressbench.app.resources")


def _resource(relative: str) -> Path:
    safe_relative(relative)
    return Path(str(_ROOT.joinpath(relative)))


def index() -> dict[str, object]:
    value = load_manifest(
        _resource("index.json"),
        required={"format_version": int},
        label="resource index",
    )
    for group in ("configurations", "profiles", "runs", "targets", "wbgt"):
        entries = value[group]
        if not isinstance(entries, dict) or not entries:
            raise RecordError(f"packaged {group} index is invalid")
        for resource_id, relative in entries.items():
            if not isinstance(resource_id, str) or not isinstance(relative, str):
                raise RecordError(f"packaged {group} index entry is invalid")
            if not _resource(relative).is_file():
                raise RecordError(f"packaged resource is unavailable: {resource_id}")
    return value


def ids(group: str) -> list[str]:
    entries = index().get(group)
    if not isinstance(entries, dict):
        raise RecordError(f"unknown resource group: {group}")
    return sorted(entries)


def packaged_path(group: str, resource_id: str) -> Path:
    entries = index().get(group)
    if not isinstance(entries, dict) or resource_id not in entries:
        raise RecordError(f"unknown packaged {group.removesuffix('s')}: {resource_id}")
    relative = entries[resource_id]
    assert isinstance(relative, str)
    return _resource(relative)


def load(group: str, reference: str) -> tuple[dict[str, Any], Path, str]:
    """Load a packaged ID or `path:<file>` without discovery or shadowing."""

    if reference.startswith("path:"):
        path = Path(reference.removeprefix("path:")).expanduser().resolve()
        source = f"path:{path}"
    else:
        path = packaged_path(group, reference)
        source = reference
    value = load_manifest(path)
    # Definition handlers own their required fields. The catalog deliberately
    # does not gate execution on a closed set of format revisions.
    require_fields(value, {"format_version": int}, label=f"definition {source}")
    return value, path, sha256_file(path)


def describe(group: str, resource_id: str) -> dict[str, object]:
    value, path, digest = load(group, resource_id)
    return {"definition": value, "id": resource_id, "sha256": digest, "source": str(path)}
