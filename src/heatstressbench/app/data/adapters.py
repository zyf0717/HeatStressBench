"""Common dataset-bundle views for built-in providers."""

from __future__ import annotations

from pathlib import Path

from heatstressbench.app.data.bundle import DatasetBundle, verify_dataset_bundle
from heatstressbench.app.data.era5 import SCHEMA_ID as ERA5_SCHEMA_ID
from heatstressbench.app.data.era5 import verify_era5_bundle
from heatstressbench.app.data.generator_n.bundle import verify_bundle
from heatstressbench.app.data.local_csv import SCHEMA_ID as LOCAL_CSV_SCHEMA_ID
from heatstressbench.app.data.nasa_power import verify_nasa_power_bundle
from heatstressbench.errors import BundleError, RecordError
from heatstressbench.framework.records import read_object, safe_relative


def _declared_artifact(root: Path, value: object) -> Path:
    if not isinstance(value, str):
        raise BundleError("dataset executable artifact path is malformed")
    try:
        declared = root / safe_relative(value)
        resolved = declared.resolve(strict=True)
    except (OSError, RecordError) as error:
        raise BundleError("dataset executable artifact path is unsafe") from error
    if declared != resolved or not resolved.is_relative_to(root) or not resolved.is_file():
        raise BundleError("dataset executable artifact path is unsafe")
    return resolved


def generator_n_bundle(root: Path) -> DatasetBundle:
    summary = verify_bundle(root)
    manifest = read_object(root / "manifest.json")
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict) or "workload.csv" not in artifacts:
        raise BundleError("Generator N executable artifact is undeclared")
    workload = _declared_artifact(root.resolve(), "workload.csv")
    return DatasetBundle(
        root.resolve(),
        f"sha256:{summary.workload_sha256}",
        "hsb-wbgt-input-v1",
        "generated",
        summary.row_count,
        0,
        {
            "data": workload,
            "row-digests": root.resolve() / "row-digests.csv",
        },
    )


def nasa_power_bundle(root: Path) -> DatasetBundle:
    summary = verify_nasa_power_bundle(root)
    manifest = read_object(root / "manifest.json")
    artifacts = manifest.get("artifacts")
    workload = artifacts.get("workload") if isinstance(artifacts, dict) else None
    path = workload.get("path") if isinstance(workload, dict) else None
    executable = _declared_artifact(root.resolve(), path)
    return DatasetBundle(
        root.resolve(),
        f"sha256:{summary.manifest_sha256}",
        "hsb-wbgt-realistic-input-v1",
        "model-derived",
        summary.row_count,
        summary.rejected_row_count,
        {
            "data": executable,
            "rejections": root.resolve() / "rejections.csv",
        },
    )


def decomposition_bundle(root: Path) -> DatasetBundle:
    from heatstressbench.app.data.decomposition import (
        DESIGN_CASES_FILENAME,
        DESIGN_FILENAME,
        ROW_DIGEST_FILENAME,
        SCHEMA_ID,
        WORKLOAD_FILENAME,
        verify_decomposition_bundle,
    )

    summary = verify_decomposition_bundle(root)
    return DatasetBundle(
        summary.root,
        f"sha256:{summary.manifest_sha256}",
        SCHEMA_ID,
        "generated",
        summary.row_count,
        0,
        {
            "data": summary.root / WORKLOAD_FILENAME,
            "design-cases": summary.root / DESIGN_CASES_FILENAME,
            "design": summary.root / DESIGN_FILENAME,
            "row-digests": summary.root / ROW_DIGEST_FILENAME,
        },
    )


def wbgt_bundle(root: Path) -> tuple[str, str, DatasetBundle]:
    """Verify and expose one built-in WBGT bundle for campaign execution."""

    root = root.resolve()
    try:
        manifest = read_object(root / "manifest.json")
    except RecordError as error:
        raise BundleError(f"dataset bundle manifest is invalid: {root}") from error
    schema = manifest.get("schema")
    if schema == "hsb-wbgt-input-v1":
        return "generator-n", "generated", generator_n_bundle(root)
    if isinstance(schema, dict) and schema.get("id") == "hsb-wbgt-realistic-input-v1":
        return "nasa-power", "nasa-power", nasa_power_bundle(root)
    schema_id = manifest.get("schema_id")
    from heatstressbench.app.data.decomposition import SCHEMA_ID as DECOMPOSITION_SCHEMA_ID

    if schema_id == DECOMPOSITION_SCHEMA_ID:
        return "decomposition-sweep", "decomposition", decomposition_bundle(root)
    if schema_id == ERA5_SCHEMA_ID:
        verify_era5_bundle(root)
        bundle = verify_dataset_bundle(root)
        executable = _declared_artifact(root, _data_artifact_path(manifest))
        return "era5", "era5", _with_executable(bundle, executable)
    if schema_id == LOCAL_CSV_SCHEMA_ID:
        bundle = verify_dataset_bundle(root)
        executable = _declared_artifact(root, _data_artifact_path(manifest))
        return "local-csv", "generated", _with_executable(bundle, executable)
    raise BundleError("dataset bundle schema is unsupported for campaigns")


def _data_artifact_path(manifest: dict[str, object]) -> object:
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        raise BundleError("dataset artifact declarations are malformed")
    matches = [
        record for record in artifacts if isinstance(record, dict) and record.get("role") == "data"
    ]
    if len(matches) != 1 or any(not isinstance(record, dict) for record in artifacts):
        raise BundleError("dataset must declare exactly one executable data artifact")
    return matches[0].get("path")


def _with_executable(bundle: DatasetBundle, executable: Path) -> DatasetBundle:
    artifacts = dict(bundle.artifacts)
    artifacts["data"] = executable
    return DatasetBundle(
        bundle.root,
        bundle.bundle_id,
        bundle.schema_id,
        bundle.classification,
        bundle.accepted_rows,
        bundle.rejected_rows,
        artifacts,
    )
