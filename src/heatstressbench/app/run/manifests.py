"""Immutable run and final bundle artifact contracts."""

from __future__ import annotations

from pathlib import Path

from heatstressbench.app.run.common import now, valid_reproduction
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json,
    read_object,
    sha256_file,
)

RUN_MANIFEST_FILENAME = "run-manifest.json"
BUNDLE_MANIFEST_FILENAME = "bundle-manifest.json"


def load_run_manifest(root: Path) -> dict[str, object]:
    path = root / RUN_MANIFEST_FILENAME
    try:
        value = read_object(path)
    except (OSError, ValueError) as error:
        raise RunError(f"run manifest is invalid: {path}") from error
    if (
        canonical_json(value) != path.read_bytes()
        or value.get("manifest_type") != "run"
        or not valid_reproduction(value.get("reproduction"))
    ):
        raise RunError(f"run manifest is invalid: {path}")
    return value


def load_bundle_manifest(root: Path) -> dict[str, object]:
    """Load terminal metadata without re-inventorying large artifacts."""

    root = root.resolve()
    path = root / BUNDLE_MANIFEST_FILENAME
    try:
        value = read_object(path)
    except (OSError, ValueError) as error:
        raise RunError(f"bundle manifest is invalid: {path}") from error
    run = load_run_manifest(root)
    if (
        canonical_json(value) != path.read_bytes()
        or value.get("manifest_type") != "bundle"
        or value.get("verification") != "succeeded"
        or value.get("run_id") != run.get("id")
        or value.get("run_manifest_sha256") != sha256_file(root / RUN_MANIFEST_FILENAME)
    ):
        raise RunError(f"bundle manifest is invalid: {path}")
    return value


def _inventory(root: Path, directory: str) -> list[dict[str, object]]:
    base = root / directory
    if not base.is_dir():
        return []
    return [
        {
            "path": path.relative_to(root).as_posix(),
            "sha256": sha256_file(path),
            "size": path.stat().st_size,
        }
        for path in sorted(base.rglob("*"))
        if path.is_file() and not path.is_symlink()
    ]


def write_bundle_manifest(
    root: Path,
    *,
    verification: str,
) -> dict[str, object]:
    """Idempotently inventory all durable terminal artifacts."""

    root = root.resolve()
    destination = root / BUNDLE_MANIFEST_FILENAME
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise RunError(f"bundle manifest is unsafe: {destination}")
    existing = None
    if destination.is_file():
        try:
            existing = read_object(destination)
        except RecordError as error:
            raise RunError(f"bundle manifest is invalid: {destination}") from error
        created_at = existing.get("created_at_utc")
        if not isinstance(created_at, str) or not created_at:
            raise RunError(f"bundle manifest is invalid: {destination}")
    else:
        created_at = now()
    run_manifest = load_run_manifest(root)
    input_record = run_manifest.get("input")
    input_digest = input_record.get("sha256") if isinstance(input_record, dict) else None
    reproduction = run_manifest.get("reproduction")
    value: dict[str, object] = {
        "artifacts": {
            directory: _inventory(root, directory)
            for directory in (
                "analysis",
                "contribution",
                "dataset",
                "diagnostics",
                "logs",
                "results",
                "targets",
            )
        },
        "created_at_utc": created_at,
        "format_version": 1,
        "input_yaml_sha256": input_digest,
        "manifest_type": "bundle",
        "reproduction": reproduction,
        "run_id": run_manifest.get("id"),
        "run_manifest_sha256": sha256_file(root / RUN_MANIFEST_FILENAME),
        "verification": verification,
    }
    if existing is not None:
        if canonical_json(value) != destination.read_bytes():
            raise RunError(f"bundle manifest differs: {destination}")
        return existing
    destination.with_name(f".{destination.name}.tmp").unlink(missing_ok=True)
    atomic_write(destination, canonical_json(value))
    destination.chmod(0o444)
    return value
