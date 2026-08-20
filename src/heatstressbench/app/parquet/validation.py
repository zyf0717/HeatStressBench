"""Integrity validation for authoritative Parquet result bundles."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from heatstressbench.app.analysis.results import COMPARISON_RESULT_SCHEMA_ID
from heatstressbench.app.parquet import (
    CONVERTER_ID,
    IMAGE_ID,
    ROW_GROUP_SIZE,
    SHA256,
    _arrow,
    _arrow_csv,
    _diagnostic_schema,
    _read_workload_ids,
    _schema,
    _validate_identities,
    _validate_result_batch,
)
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.records import canonical_json, read_object, sha256_file


def _verify_parquet_rows(
    path: Path,
    *,
    workload: Path | None = None,
    cycles: int | None = None,
) -> tuple[int, dict[str, dict[str, int]]]:
    pa, pq, pc, pacsv = _arrow_csv()
    expected_schema = _schema(pa)
    try:
        parquet = pq.ParquetFile(path)  # type: ignore[attr-defined]
    except Exception as error:
        raise RunError("run Parquet result is unreadable") from error
    if not parquet.schema_arrow.equals(expected_schema):
        raise RunError("run Parquet result schema differs")
    row_groups = [
        parquet.metadata.row_group(index) for index in range(parquet.metadata.num_row_groups)
    ]
    if (
        not row_groups
        or any(group.num_rows != ROW_GROUP_SIZE for group in row_groups[:-1])
        or not 1 <= row_groups[-1].num_rows <= ROW_GROUP_SIZE
    ):
        raise RunError("run Parquet row-group size differs")
    if any(
        not {"RLE_DICTIONARY", "PLAIN_DICTIONARY"} & set(group.column(column).encodings)
        for group in row_groups
        for column in (3, 5, 7)
    ):
        raise RunError("run Parquet status encoding differs")
    if any(
        group.column(column).compression != "ZSTD"
        for group in row_groups
        for column in range(group.num_columns)
    ):
        raise RunError("run Parquet compression differs")
    workload_ids = _read_workload_ids(workload, pa, pc, pacsv) if workload is not None else None
    rows = 0
    counts = {component: Counter[str]() for component in ("wbgt", "tg", "tnwb")}
    try:
        for batch in parquet.iter_batches(batch_size=ROW_GROUP_SIZE):
            if workload_ids is not None and cycles is not None:
                rows = _validate_identities(
                    batch,
                    workload_ids,
                    cycles,
                    rows,
                    pa,
                    pc,
                    label="run Parquet result",
                )
            else:
                rows += int(batch.num_rows)
            for component, component_counts in _validate_result_batch(
                batch, pa, pc, label="run Parquet result"
            ).items():
                counts[component].update(component_counts)
        if workload_ids is not None and cycles is not None and rows != len(workload_ids) * cycles:
            raise RunError("run Parquet result is missing rows")
    except RunError:
        raise
    except Exception as error:
        raise RunError("run Parquet result data is malformed") from error
    return rows, {
        component: dict(sorted(component_counts.items()))
        for component, component_counts in counts.items()
    }


def verify_parquet_result(
    root: Path, *, workload: Path | None = None, cycles: int | None = None
) -> dict[str, object]:
    """Verify one authoritative Parquet result bundle offline."""

    if (workload is None) != (cycles is None):
        raise RunError("run Parquet coverage inputs are incomplete")
    try:
        manifest = read_object(root / "result-manifest.json")
    except (OSError, RecordError) as error:
        raise RunError("run Parquet manifest is unavailable") from error
    if canonical_json(manifest) != (root / "result-manifest.json").read_bytes():
        raise RunError("run Parquet manifest is not canonical JSON")
    expected_files = {
        root / "adapter-result-manifest.json",
        root / "result-manifest.json",
        root / "results.parquet",
    }
    diagnostics = manifest.get("diagnostics")
    if diagnostics is not None:
        expected_files.add(root / "diagnostics.parquet")
    actual_entries = set(root.iterdir())
    if actual_entries != expected_files or any(path.is_symlink() for path in actual_entries):
        raise RunError("run Parquet result inventory differs")
    if (
        not {
            "adapter_manifest_sha256",
            "adapter_results_sha256",
            "compression",
            "configuration_sha256",
            "converter_id",
            "cycles",
            "diagnostics",
            "format_version",
            "image_id",
            "parquet_sha256",
            "pyarrow_version",
            "result_rows",
            "results_schema_id",
            "row_group_size",
            "schema",
            "statuses",
            "target_id",
            "workload_sha256",
        }
        <= set(manifest)
        or not isinstance(manifest.get("cycles"), int)
        or isinstance(manifest.get("cycles"), bool)
        or int(manifest["cycles"]) < 1
        or SHA256.fullmatch(str(manifest.get("adapter_manifest_sha256"))) is None
        or SHA256.fullmatch(str(manifest.get("adapter_results_sha256"))) is None
        or SHA256.fullmatch(str(manifest.get("configuration_sha256"))) is None
        or SHA256.fullmatch(str(manifest.get("parquet_sha256"))) is None
        or SHA256.fullmatch(str(manifest.get("workload_sha256"))) is None
        or IMAGE_ID.fullmatch(str(manifest.get("image_id"))) is None
        or not isinstance(manifest.get("target_id"), str)
        or not manifest.get("target_id")
        or manifest.get("format_version") != 3
        or manifest.get("results_schema_id") != COMPARISON_RESULT_SCHEMA_ID
        or manifest.get("converter_id") != CONVERTER_ID
        or not isinstance(manifest.get("pyarrow_version"), str)
        or not isinstance(manifest.get("row_group_size"), int)
        or not isinstance(manifest.get("compression"), dict)
        or not isinstance(manifest.get("schema"), list)
        or manifest.get("adapter_manifest_sha256")
        != sha256_file(root / "adapter-result-manifest.json")
        or manifest.get("parquet_sha256") != sha256_file(root / "results.parquet")
    ):
        raise RunError("run Parquet result identity differs")
    try:
        adapter_manifest = read_object(root / "adapter-result-manifest.json")
    except RecordError as error:
        raise RunError("run adapter result manifest is malformed") from error
    if (
        adapter_manifest.get("target_id") != manifest.get("target_id")
        or adapter_manifest.get("cycles") != manifest.get("cycles")
        or adapter_manifest.get("image_id") not in {None, manifest.get("image_id")}
        or adapter_manifest.get("run_configuration_sha256") != manifest.get("configuration_sha256")
        or adapter_manifest.get("result_rows") != manifest.get("result_rows")
        or adapter_manifest.get("results_sha256") != manifest.get("adapter_results_sha256")
        or adapter_manifest.get("format_version") != 2
        or adapter_manifest.get("results_schema_id") != COMPARISON_RESULT_SCHEMA_ID
    ):
        raise RunError("run adapter result manifest identity differs")
    rows, statuses = _verify_parquet_rows(
        root / "results.parquet", workload=workload, cycles=cycles
    )
    if manifest.get("result_rows") != rows or manifest.get("statuses") != statuses:
        raise RunError("run Parquet result coverage differs")
    if diagnostics is not None and (
        not isinstance(diagnostics, dict)
        or not {"adapter_csv_sha256", "path", "sha256"} <= set(diagnostics)
        or SHA256.fullmatch(str(diagnostics.get("adapter_csv_sha256"))) is None
        or SHA256.fullmatch(str(diagnostics.get("sha256"))) is None
        or diagnostics.get("path") != "diagnostics.parquet"
        or diagnostics.get("sha256") != sha256_file(root / "diagnostics.parquet")
        or diagnostics.get("adapter_csv_sha256") != adapter_manifest.get("diagnostics_sha256")
        or adapter_manifest.get("diagnostics_rows") != rows
    ):
        raise RunError("run Parquet diagnostics identity differs")
    if diagnostics is None and (
        "diagnostics_sha256" in adapter_manifest or "diagnostics_rows" in adapter_manifest
    ):
        raise RunError("run Parquet diagnostics are unavailable")
    if diagnostics is not None:
        _, pq = _arrow()
        try:
            parquet = pq.ParquetFile(root / "diagnostics.parquet")  # type: ignore[attr-defined]
        except Exception as error:
            raise RunError("run Parquet diagnostics are unreadable") from error
        pa, _ = _arrow()
        diagnostic_groups = [
            parquet.metadata.row_group(index) for index in range(parquet.metadata.num_row_groups)
        ]
        if (
            not parquet.schema_arrow.equals(_diagnostic_schema(pa))
            or parquet.metadata.num_rows != rows
            or not diagnostic_groups
            or any(group.num_rows != ROW_GROUP_SIZE for group in diagnostic_groups[:-1])
            or not 1 <= diagnostic_groups[-1].num_rows <= ROW_GROUP_SIZE
            or any(
                group.column(column).compression != "ZSTD"
                for group in diagnostic_groups
                for column in range(group.num_columns)
            )
        ):
            raise RunError("run Parquet diagnostics schema differs")
    return manifest


def verify_parquet_coverage(root: Path, workload: Path, cycles: int) -> None:
    """Match stored Parquet identities to the exact transient workload order."""

    pa, pq, pc, pacsv = _arrow_csv()
    workload_ids = _read_workload_ids(workload, pa, pc, pacsv)
    rows = 0
    try:
        parquet = pq.ParquetFile(root / "results.parquet")  # type: ignore[attr-defined]
        for batch in parquet.iter_batches(
            batch_size=ROW_GROUP_SIZE,
            columns=["cycle_ordinal", "row_id", "row_ordinal"],
        ):
            rows = _validate_identities(
                batch,
                workload_ids,
                cycles,
                rows,
                pa,
                pc,
                label="run Parquet result",
            )
        if rows == len(workload_ids) * cycles:
            return
        raise RunError("run Parquet result is missing rows")
    except RunError:
        raise
    except Exception as error:
        raise RunError("run Parquet result coverage is malformed") from error
