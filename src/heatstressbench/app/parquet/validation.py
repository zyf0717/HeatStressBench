"""Integrity validation for authoritative Parquet result bundles."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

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
    result_schema,
    result_schema_id,
)
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.records import canonical_json, read_object, sha256_file


def _verify_parquet_rows(
    path: Path,
    *,
    float_type: str,
    float_encoding: str,
    workload: Path | None = None,
    cycles: int | None = None,
) -> tuple[int, dict[str, dict[str, int]]]:
    pa, pq, pc, pacsv = _arrow_csv()
    expected_schema = _schema(pa, float_type)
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
    expected_float_encoding = (
        "BYTE_STREAM_SPLIT" if float_encoding == "byte_stream_split" else "PLAIN"
    )
    if any(
        expected_float_encoding not in set(group.column(column).encodings)
        for group in row_groups
        for column in (4, 6, 8)
    ):
        raise RunError("run Parquet float encoding differs")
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
    root: Path,
    *,
    workload: Path | None = None,
    cycles: int | None = None,
    float_type: str | None = None,
    float_encoding: str | None = None,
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
        root / "result-manifest.json",
        root / "results.parquet",
    }
    diagnostics = manifest.get("diagnostics")
    parquet_settings = manifest.get("parquet")
    if (
        not isinstance(parquet_settings, dict)
        or set(parquet_settings) != {"float_encoding", "float_type"}
        or not isinstance(parquet_settings.get("float_type"), str)
        or not isinstance(parquet_settings.get("float_encoding"), str)
    ):
        raise RunError("run Parquet settings differ")
    retained_float_type = str(parquet_settings["float_type"])
    retained_float_encoding = str(parquet_settings["float_encoding"])
    try:
        retained_schema_id = result_schema_id(retained_float_type)
        retained_schema = result_schema(retained_float_type)
    except RunError:
        raise RunError("run Parquet settings differ") from None
    if retained_float_encoding not in {"byte_stream_split", "plain"}:
        raise RunError("run Parquet settings differ")
    if (float_type is not None and float_type != retained_float_type) or (
        float_encoding is not None and float_encoding != retained_float_encoding
    ):
        raise RunError("run Parquet settings differ")
    if diagnostics is not None:
        expected_files.add(root / "diagnostics.parquet")
    actual_entries = set(root.iterdir())
    if actual_entries != expected_files or any(path.is_symlink() for path in actual_entries):
        raise RunError("run Parquet result inventory differs")
    if (
        not {
            "transport_sha256",
            "compression",
            "configuration_sha256",
            "converter_id",
            "cycles",
            "diagnostics",
            "format_version",
            "image_id",
            "parquet_sha256",
            "parquet",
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
        or SHA256.fullmatch(str(manifest.get("transport_sha256"))) is None
        or SHA256.fullmatch(str(manifest.get("configuration_sha256"))) is None
        or SHA256.fullmatch(str(manifest.get("parquet_sha256"))) is None
        or SHA256.fullmatch(str(manifest.get("workload_sha256"))) is None
        or IMAGE_ID.fullmatch(str(manifest.get("image_id"))) is None
        or not isinstance(manifest.get("target_id"), str)
        or not manifest.get("target_id")
        or manifest.get("format_version") != 5
        or manifest.get("results_schema_id") != retained_schema_id
        or manifest.get("converter_id") != CONVERTER_ID
        or not isinstance(manifest.get("pyarrow_version"), str)
        or not isinstance(manifest.get("row_group_size"), int)
        or manifest.get("compression") != {"codec": "zstd", "level": 3}
        or manifest.get("schema")
        != [
            {"name": name, "nullable": nullable, "type": kind}
            for name, kind, nullable in retained_schema
        ]
        or manifest.get("parquet_sha256") != sha256_file(root / "results.parquet")
    ):
        raise RunError("run Parquet result identity differs")
    rows, statuses = _verify_parquet_rows(
        root / "results.parquet",
        float_type=retained_float_type,
        float_encoding=retained_float_encoding,
        workload=workload,
        cycles=cycles,
    )
    if manifest.get("result_rows") != rows or manifest.get("statuses") != statuses:
        raise RunError("run Parquet result coverage differs")
    if diagnostics is not None and (
        not isinstance(diagnostics, dict)
        or not {"transport_sha256", "path", "sha256"} <= set(diagnostics)
        or SHA256.fullmatch(str(diagnostics.get("transport_sha256"))) is None
        or SHA256.fullmatch(str(diagnostics.get("sha256"))) is None
        or diagnostics.get("path") != "diagnostics.parquet"
        or diagnostics.get("sha256") != sha256_file(root / "diagnostics.parquet")
    ):
        raise RunError("run Parquet diagnostics identity differs")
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
            or any(
                "BYTE_STREAM_SPLIT" in set(group.column(column).encodings)
                for group in diagnostic_groups
                for column in range(group.num_columns)
            )
        ):
            raise RunError("run Parquet diagnostics schema differs")
    manifest_path = root / "result-manifest.json"
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        raise RunError("run Parquet artifact inventory differs")
    return {
        **manifest,
        "artifacts": [
            {
                "path": "result-manifest.json",
                "role": "manifest",
                "sha256": sha256_file(manifest_path),
                "size_bytes": manifest_path.stat().st_size,
            },
            *artifacts,
        ],
    }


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
