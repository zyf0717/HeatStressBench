"""Closed validation for authoritative format-v2 Parquet result bundles."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from heatstressbench.app.parquet import (
    CONVERTER_ID,
    IMAGE_ID,
    PYARROW_VERSION,
    RESULT_SCHEMA,
    ROW_GROUP_SIZE,
    SHA256,
    _arrow,
    _diagnostic_schema,
    _expected_rows,
    _schema,
)
from heatstressbench.app.wbgt.comparison import STATUSES
from heatstressbench.errors import CampaignError, RecordError
from heatstressbench.framework.records import canonical_json, read_object, sha256_file


def _verify_parquet_rows(
    path: Path,
    manifest: dict[str, object],
    expected: Iterator[tuple[int, str, int]] | None = None,
) -> tuple[int, dict[str, int]]:
    pa, pq = _arrow()
    expected_schema = _schema(pa)
    try:
        parquet = pq.ParquetFile(path)  # type: ignore[attr-defined]
    except Exception as error:
        raise CampaignError("campaign Parquet result is unreadable") from error
    if not parquet.schema_arrow.equals(expected_schema):
        raise CampaignError("campaign Parquet result schema differs")
    row_groups = [
        parquet.metadata.row_group(index) for index in range(parquet.metadata.num_row_groups)
    ]
    if (
        not row_groups
        or any(group.num_rows != ROW_GROUP_SIZE for group in row_groups[:-1])
        or not 1 <= row_groups[-1].num_rows <= ROW_GROUP_SIZE
    ):
        raise CampaignError("campaign Parquet row-group size differs")
    if any(
        not {"RLE_DICTIONARY", "PLAIN_DICTIONARY"} & set(group.column(3).encodings)
        for group in row_groups
    ):
        raise CampaignError("campaign Parquet status encoding differs")
    if any(
        group.column(column).compression != "ZSTD"
        for group in row_groups
        for column in range(group.num_columns)
    ):
        raise CampaignError("campaign Parquet compression differs")
    rows = 0
    counts = Counter[str]()
    try:
        for batch in parquet.iter_batches(batch_size=ROW_GROUP_SIZE):
            values = batch.to_pydict()
            observed = zip(
                values["cycle_ordinal"],
                values["row_id"],
                values["row_ordinal"],
                values["status"],
                values["value_c"],
                strict=True,
            )
            for cycle, row_id, ordinal, status, value in observed:
                if status not in STATUSES or (status == "ok") != (value is not None):
                    raise CampaignError("campaign Parquet result status/value differs")
                if value is not None and not math.isfinite(float(value)):
                    raise CampaignError("campaign Parquet result contains a non-finite value")
                if expected is not None:
                    try:
                        wanted = next(expected)
                    except StopIteration as error:
                        raise CampaignError("campaign Parquet result has extra rows") from error
                    if (cycle, row_id, ordinal) != wanted:
                        raise CampaignError("campaign Parquet result identities differ")
                counts[str(status)] += 1
                rows += 1
        if expected is not None:
            try:
                next(expected)
            except StopIteration:
                pass
            else:
                raise CampaignError("campaign Parquet result is missing rows")
    except CampaignError:
        raise
    except Exception as error:
        raise CampaignError("campaign Parquet result data is malformed") from error
    return rows, dict(sorted(counts.items()))


def verify_parquet_result(
    root: Path, *, workload: Path | None = None, cycles: int | None = None
) -> dict[str, object]:
    """Verify one authoritative format-v2 Parquet result bundle offline."""

    if (workload is None) != (cycles is None):
        raise CampaignError("campaign Parquet coverage inputs are incomplete")
    try:
        manifest = read_object(root / "result-manifest.json")
    except (OSError, RecordError) as error:
        raise CampaignError("campaign Parquet manifest is unavailable") from error
    if canonical_json(manifest) != (root / "result-manifest.json").read_bytes():
        raise CampaignError("campaign Parquet manifest is not canonical JSON")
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
        raise CampaignError("campaign Parquet result inventory differs")
    if (
        set(manifest)
        != {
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
            "row_group_size",
            "schema",
            "statuses",
            "target_id",
            "workload_sha256",
        }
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
        or manifest.get("format_version") != 2
        or manifest.get("converter_id") != CONVERTER_ID
        or manifest.get("pyarrow_version") != PYARROW_VERSION
        or manifest.get("row_group_size") != ROW_GROUP_SIZE
        or manifest.get("compression") != {"codec": "zstd", "level": 3}
        or manifest.get("schema")
        != [
            {"name": name, "nullable": nullable, "type": kind}
            for name, kind, nullable in RESULT_SCHEMA
        ]
        or manifest.get("adapter_manifest_sha256")
        != sha256_file(root / "adapter-result-manifest.json")
        or manifest.get("parquet_sha256") != sha256_file(root / "results.parquet")
    ):
        raise CampaignError("campaign Parquet result identity differs")
    try:
        adapter_manifest = read_object(root / "adapter-result-manifest.json")
    except RecordError as error:
        raise CampaignError("campaign adapter result manifest is malformed") from error
    if (
        adapter_manifest.get("target_id") != manifest.get("target_id")
        or adapter_manifest.get("cycles") != manifest.get("cycles")
        or adapter_manifest.get("image_id") not in {None, manifest.get("image_id")}
        or adapter_manifest.get("run_configuration_sha256")
        != manifest.get("configuration_sha256")
        or adapter_manifest.get("result_rows") != manifest.get("result_rows")
        or adapter_manifest.get("results_sha256") != manifest.get("adapter_results_sha256")
    ):
        raise CampaignError("campaign adapter result manifest identity differs")
    expected = _expected_rows(workload, cycles) if workload is not None and cycles is not None else None
    rows, statuses = _verify_parquet_rows(root / "results.parquet", manifest, expected)
    if manifest.get("result_rows") != rows or manifest.get("statuses") != statuses:
        raise CampaignError("campaign Parquet result coverage differs")
    if diagnostics is not None and (
        not isinstance(diagnostics, dict)
        or set(diagnostics) != {"adapter_csv_sha256", "path", "sha256"}
        or SHA256.fullmatch(str(diagnostics.get("adapter_csv_sha256"))) is None
        or SHA256.fullmatch(str(diagnostics.get("sha256"))) is None
        or diagnostics.get("path") != "diagnostics.parquet"
        or diagnostics.get("sha256") != sha256_file(root / "diagnostics.parquet")
        or diagnostics.get("adapter_csv_sha256") != adapter_manifest.get("diagnostics_sha256")
        or adapter_manifest.get("diagnostics_rows") != rows
    ):
        raise CampaignError("campaign Parquet diagnostics identity differs")
    if diagnostics is None and (
        "diagnostics_sha256" in adapter_manifest or "diagnostics_rows" in adapter_manifest
    ):
        raise CampaignError("campaign Parquet diagnostics are unavailable")
    if diagnostics is not None:
        _, pq = _arrow()
        try:
            parquet = pq.ParquetFile(root / "diagnostics.parquet")  # type: ignore[attr-defined]
        except Exception as error:
            raise CampaignError("campaign Parquet diagnostics are unreadable") from error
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
            raise CampaignError("campaign Parquet diagnostics schema differs")
    return manifest


def verify_parquet_coverage(root: Path, workload: Path, cycles: int) -> None:
    """Match stored Parquet identities to the exact transient workload order."""

    _, pq = _arrow()
    expected = _expected_rows(workload, cycles)
    try:
        parquet = pq.ParquetFile(root / "results.parquet")  # type: ignore[attr-defined]
        for batch in parquet.iter_batches(
            batch_size=ROW_GROUP_SIZE,
            columns=["cycle_ordinal", "row_id", "row_ordinal"],
        ):
            values = batch.to_pydict()
            observed = zip(
                values["cycle_ordinal"],
                values["row_id"],
                values["row_ordinal"],
                strict=True,
            )
            for row in observed:
                try:
                    wanted = next(expected)
                except StopIteration as error:
                    raise CampaignError("campaign Parquet result has extra rows") from error
                if tuple(row) != wanted:
                    raise CampaignError("campaign Parquet result identities differ")
        try:
            next(expected)
        except StopIteration:
            return
        raise CampaignError("campaign Parquet result is missing rows")
    except CampaignError:
        raise
    except Exception as error:
        raise CampaignError("campaign Parquet result coverage is malformed") from error
