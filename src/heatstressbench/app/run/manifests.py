"""Immutable run and final bundle artifact contracts."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from heatstressbench.app.contracts import purpose_contract
from heatstressbench.app.manifests import RUN_CONTRACT_VERSION, compatible_run_contract
from heatstressbench.app.provenance import validate_source_identity
from heatstressbench.app.run.common import now, valid_reproduction
from heatstressbench.app.run.state import read as read_state
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json,
    read_object,
    sha256_file,
)

RUN_MANIFEST_FILENAME = "run-manifest.json"
BUNDLE_MANIFEST_FILENAME = "bundle-manifest.json"
RUN_MANIFEST_VERSION = RUN_CONTRACT_VERSION
_RUN_FIELDS = {
    "analysis",
    "created_at_utc",
    "dataset",
    "execution",
    "heatstressbench",
    "id",
    "input",
    "manifest_type",
    "manifest_version",
    "metric",
    "purpose",
    "reproduction",
    "scheduler",
    "targets",
}


@dataclass(frozen=True, slots=True)
class LoadedRun:
    """Validated current run directory and its two authoritative records."""

    root: Path
    manifest: dict[str, object]
    state: dict[str, object]


def _valid_scheduler(value: object, purpose: object) -> bool:
    if not isinstance(value, dict) or set(value) != {
        "maximum_materializers",
        "maximum_workers",
        "mode",
        "timings",
    }:
        return False
    limits = (value.get("maximum_materializers"), value.get("maximum_workers"))
    if any(not isinstance(item, int) or isinstance(item, bool) or item < 1 for item in limits):
        return False
    try:
        contract = purpose_contract(purpose)
    except ValueError:
        return False
    return (value.get("mode"), value.get("timings")) == (
        contract.scheduler,
        contract.timing,
    )


def _load_run_manifest(root: Path) -> dict[str, object]:
    path = root / RUN_MANIFEST_FILENAME
    try:
        value = read_object(path)
    except (OSError, ValueError) as error:
        raise RunError(f"run manifest is invalid: {path}") from error
    if (
        canonical_json(value) != path.read_bytes()
        or set(value) != _RUN_FIELDS
        or value.get("manifest_type") != "run"
        or not compatible_run_contract(value.get("manifest_version"))
        or not valid_reproduction(value.get("reproduction"))
        or not validate_source_identity(value.get("heatstressbench"))
        or not isinstance(value.get("id"), str)
        or not str(value["id"]).startswith("run-")
        or not isinstance(value.get("created_at_utc"), str)
        or not _valid_scheduler(value.get("scheduler"), value.get("purpose"))
    ):
        raise RunError(f"run manifest is invalid: {path}")
    return value


def load_run(
    root: Path,
    *,
    require_execution_succeeded: bool = False,
    require_verification_succeeded: bool = False,
) -> LoadedRun:
    """Load and cross-validate one current run directory."""

    candidate = root.expanduser().absolute()
    if candidate.is_symlink() or not candidate.is_dir():
        raise RunError(f"run is unavailable or unsafe: {candidate}")
    resolved = candidate.resolve(strict=True)
    for name in (RUN_MANIFEST_FILENAME, "state.json"):
        path = resolved / name
        if path.is_symlink() or not path.is_file():
            raise RunError(f"run record is unavailable or unsafe: {path}")
    manifest = _load_run_manifest(resolved)
    state = read_state(resolved)
    if state.get("run_id") != manifest.get("id"):
        raise RunError("run manifest and state identities differ")
    execution = state.get("execution")
    verification = state.get("verification")
    if require_execution_succeeded and (
        not isinstance(execution, dict) or execution.get("status") != "succeeded"
    ):
        raise RunError("run execution has not succeeded")
    if require_verification_succeeded and (
        not isinstance(verification, dict) or verification.get("status") != "succeeded"
    ):
        raise RunError("run verification has not succeeded")
    return LoadedRun(resolved, manifest, state)


def load_bundle_manifest(root: Path) -> dict[str, object]:
    """Load terminal metadata without re-inventorying large artifacts."""

    loaded = load_run(root)
    root = loaded.root
    path = root / BUNDLE_MANIFEST_FILENAME
    try:
        value = read_object(path)
    except (OSError, ValueError) as error:
        raise RunError(f"bundle manifest is invalid: {path}") from error
    run = loaded.manifest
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

    loaded = load_run(root)
    root = loaded.root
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
    run_manifest = loaded.manifest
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
