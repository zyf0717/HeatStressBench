"""Domain-neutral dataset bundle records and verification."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from heatstressbench.errors import BundleError
from heatstressbench.framework.records import sha256_file


@dataclass(frozen=True, slots=True)
class DatasetBundle:
    root: Path
    bundle_id: str
    schema_id: str
    classification: str
    accepted_rows: int
    rejected_rows: int
    artifacts: dict[str, Path]


def verify_dataset_bundle(root: Path) -> DatasetBundle:
    """Verify a format-v1 generic dataset bundle without domain interpretation."""

    root = root.resolve()
    try:
        manifest = json.loads((root / "manifest.json").read_text(encoding="ascii"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError(f"dataset bundle manifest is invalid: {root}") from error
    required = {
        "artifacts",
        "bundle_id",
        "classification",
        "counts",
        "format_version",
        "immutable_inputs",
        "schema_id",
        "source",
        "transformation",
    }
    if not isinstance(manifest, dict) or set(manifest) != required:
        raise BundleError("dataset bundle manifest keys differ")
    if manifest["format_version"] != 1:
        raise BundleError("dataset bundle format revision differs")
    if manifest["classification"] not in {"generated", "observed", "model-derived", "mixed"}:
        raise BundleError("dataset content classification differs")
    try:
        accepted = manifest["counts"]["accepted_rows"]
        rejected = manifest["counts"]["rejected_rows"]
        records = manifest["artifacts"]
    except (KeyError, TypeError) as error:
        raise BundleError("dataset bundle counts or artifacts are incomplete") from error
    if (
        not isinstance(accepted, int)
        or isinstance(accepted, bool)
        or accepted < 1
        or not isinstance(rejected, int)
        or isinstance(rejected, bool)
        or rejected < 0
        or not isinstance(records, list)
        or not records
    ):
        raise BundleError("dataset bundle counts or artifacts differ")
    artifacts: dict[str, Path] = {}
    for record in records:
        try:
            relative = record["path"]
            digest = record["sha256"]
            role = record["role"]
        except (KeyError, TypeError) as error:
            raise BundleError("dataset artifact record is incomplete") from error
        if not all(isinstance(value, str) and value for value in (relative, digest, role)):
            raise BundleError("dataset artifact identity differs")
        path = (root / relative).resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise BundleError(f"dataset artifact leaves bundle: {relative}") from error
        if role in artifacts or not path.is_file() or sha256_file(path) != digest:
            raise BundleError(f"dataset artifact differs: {relative}")
        artifacts[role] = path
    expected_files = {path.resolve() for path in root.iterdir() if path.is_file()}
    declared_files = {root / "manifest.json", *artifacts.values()}
    if expected_files != declared_files:
        raise BundleError("dataset bundle file inventory differs")
    bundle_id = manifest["bundle_id"]
    schema_id = manifest["schema_id"]
    if not isinstance(bundle_id, str) or not bundle_id.startswith("sha256:"):
        raise BundleError("dataset bundle ID differs")
    if not isinstance(schema_id, str) or not schema_id:
        raise BundleError("dataset schema ID differs")
    return DatasetBundle(
        root,
        bundle_id,
        schema_id,
        manifest["classification"],
        accepted,
        rejected,
        artifacts,
    )
