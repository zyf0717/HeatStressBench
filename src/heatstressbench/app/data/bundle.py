"""Domain-neutral dataset bundle records and verification."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from heatstressbench.app.manifests import declared_artifacts, load_manifest
from heatstressbench.errors import BundleError, RecordError


@dataclass(frozen=True, slots=True)
class DatasetBundle:
    root: Path
    bundle_id: str
    schema_id: str
    classification: str
    accepted_rows: int
    rejected_rows: int
    artifacts: dict[str, Path]
    result_format: str = "csv"


def verify_dataset_bundle(root: Path) -> DatasetBundle:
    """Verify a generic dataset bundle without domain interpretation."""

    root = root.resolve()
    try:
        manifest = load_manifest(root / "manifest.json")
    except (OSError, RecordError) as error:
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
    if not isinstance(manifest, dict) or not required <= set(manifest):
        raise BundleError("dataset bundle manifest is incomplete")
    if not isinstance(manifest["format_version"], int):
        raise BundleError("dataset bundle format revision is invalid")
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
    try:
        artifacts = declared_artifacts(root, records)
    except (OSError, RecordError) as error:
        raise BundleError(str(error)) from error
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
