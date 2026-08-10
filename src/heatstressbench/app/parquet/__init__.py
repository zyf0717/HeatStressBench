"""Canonical Parquet transport for format-v2 campaign results."""

from __future__ import annotations

import csv
import importlib.metadata
import math
import re
import shutil
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from heatstressbench.app.wbgt.comparison import RESULT_HEADER, STATUSES
from heatstressbench.errors import CampaignError, RecordError
from heatstressbench.framework.records import canonical_json, read_object, sha256_file

PYARROW_VERSION = "25.0.0"
ROW_GROUP_SIZE = 100_000
CONVERTER_ID = "hsb-result-csv-to-parquet-v1"
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
RESULT_SCHEMA = (
    ("cycle_ordinal", "uint32", False),
    ("row_id", "utf8", False),
    ("row_ordinal", "uint32", False),
    ("status", "utf8-dictionary", False),
    ("value_c", "float64", True),
)
DIAGNOSTIC_HEADER = (
    "cycle_ordinal",
    "row_id",
    "row_ordinal",
    "input_status",
    "irradiance_closure_mismatch",
    "globe_reason",
    "natural_wet_bulb_reason",
    "globe_value_c",
    "natural_wet_bulb_value_c",
    "wbgt_value_c",
    "supplied_wind_speed_m_s",
    "measurement_height_m",
    "reference_height_m",
    "wind_speed_at_reference_height_m_s",
    "effective_wind_speed_m_s",
    "stability_class",
    "power_law_exponent",
    "stability_class_supplied",
    "height_adjusted",
    "minimum_wind_floor_applied",
)
DIAGNOSTIC_STRINGS = {
    "input_status",
    "globe_reason",
    "natural_wet_bulb_reason",
    "stability_class",
}
DIAGNOSTIC_BOOLEANS = {
    "irradiance_closure_mismatch",
    "stability_class_supplied",
    "height_adjusted",
    "minimum_wind_floor_applied",
}


def _arrow() -> tuple[object, object]:
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as error:
        raise CampaignError("sharded campaign results require PyArrow") from error
    version = importlib.metadata.version("pyarrow")
    if version != PYARROW_VERSION:
        raise CampaignError(f"sharded campaign results require pyarrow=={PYARROW_VERSION}")
    return pa, pq


def _schema(pa: object) -> object:
    return pa.schema(  # type: ignore[attr-defined]
        [
            pa.field("cycle_ordinal", pa.uint32(), nullable=False),  # type: ignore[attr-defined]
            pa.field("row_id", pa.string(), nullable=False),  # type: ignore[attr-defined]
            pa.field("row_ordinal", pa.uint32(), nullable=False),  # type: ignore[attr-defined]
            pa.field("status", pa.string(), nullable=False),  # type: ignore[attr-defined]
            pa.field("value_c", pa.float64(), nullable=True),  # type: ignore[attr-defined]
        ]
    )


def _diagnostic_schema(pa: object) -> object:
    fields = []
    for name in DIAGNOSTIC_HEADER:
        if name in {"cycle_ordinal", "row_ordinal"}:
            kind = pa.uint32()  # type: ignore[attr-defined]
        elif name in DIAGNOSTIC_BOOLEANS:
            kind = pa.bool_()  # type: ignore[attr-defined]
        elif name in DIAGNOSTIC_STRINGS or name == "row_id":
            kind = pa.string()  # type: ignore[attr-defined]
        else:
            kind = pa.float64()  # type: ignore[attr-defined]
        fields.append(
            pa.field(  # type: ignore[attr-defined]
                name,
                kind,
                nullable=name not in {"cycle_ordinal", "row_id", "row_ordinal"},
            )
        )
    return pa.schema(fields)  # type: ignore[attr-defined]


def _expected_rows(workload: Path, cycles: int) -> Iterator[tuple[int, str, int]]:
    for cycle in range(1, cycles + 1):
        try:
            with workload.open(encoding="ascii", newline="") as stream:
                reader = csv.DictReader(stream)
                if not reader.fieldnames or "row_id" not in reader.fieldnames:
                    raise CampaignError("campaign shard workload header differs")
                for ordinal, row in enumerate(reader, 1):
                    row_id = row.get("row_id", "")
                    if not row_id:
                        raise CampaignError("campaign shard workload identity differs")
                    yield cycle, row_id, ordinal
        except (OSError, UnicodeDecodeError, csv.Error) as error:
            raise CampaignError("campaign shard workload is malformed") from error


def _require_canonical_csv(path: Path, label: str) -> None:
    seen = False
    ended = False
    try:
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                if b"\r" in block:
                    raise CampaignError(f"{label} CSV must use LF line endings")
                seen = True
                ended = block.endswith(b"\n")
    except OSError as error:
        raise CampaignError(f"{label} CSV is unavailable") from error
    if not seen or not ended:
        raise CampaignError(f"{label} CSV must end with LF")


def _write_batch(
    writer: object, schema: object, columns: dict[str, list[object]], pa: object
) -> None:
    if not columns["row_id"]:
        return
    table = pa.Table.from_pydict(columns, schema=schema)  # type: ignore[attr-defined]
    writer.write_table(table, row_group_size=ROW_GROUP_SIZE)  # type: ignore[attr-defined]
    for values in columns.values():
        values.clear()


def _parquet_writer(path: Path, schema: object, pq: object, *, dictionary: list[str]) -> object:
    return pq.ParquetWriter(  # type: ignore[attr-defined]
        path,
        schema,
        version="2.6",
        compression="zstd",
        compression_level=3,
        use_dictionary=dictionary,
        write_statistics=True,
        data_page_version="1.0",
    )


def _convert_results(
    csv_path: Path, parquet_path: Path, workload: Path, cycles: int
) -> tuple[int, dict[str, int]]:
    pa, pq = _arrow()
    schema = _schema(pa)
    expected = _expected_rows(workload, cycles)
    columns: dict[str, list[object]] = {name: [] for name, _, _ in RESULT_SCHEMA}
    counts = Counter[str]()
    rows = 0
    try:
        with (
            csv_path.open(encoding="utf-8", newline="") as stream,
            _parquet_writer(parquet_path, schema, pq, dictionary=["status"]) as writer,
        ):
            reader = csv.reader(stream)
            if tuple(next(reader, ())) != RESULT_HEADER:
                raise CampaignError("adapter result CSV header differs")
            for fields in reader:
                if len(fields) != len(RESULT_HEADER):
                    raise CampaignError("adapter result CSV row width differs")
                try:
                    cycle, row_id, ordinal = next(expected)
                    observed_cycle = int(fields[0])
                    observed_ordinal = int(fields[2])
                except (StopIteration, ValueError) as error:
                    raise CampaignError("adapter result CSV coverage differs") from error
                status = fields[3]
                if (
                    observed_cycle != cycle
                    or fields[1] != row_id
                    or observed_ordinal != ordinal
                    or status not in STATUSES
                ):
                    raise CampaignError("adapter result CSV identity differs")
                value: float | None = None
                if status == "ok":
                    try:
                        value = float(fields[4])
                    except ValueError as error:
                        raise CampaignError("adapter successful result is malformed") from error
                    if not math.isfinite(value):
                        raise CampaignError("adapter successful result is non-finite")
                elif fields[4]:
                    raise CampaignError("adapter failed result carries a value")
                columns["cycle_ordinal"].append(cycle)
                columns["row_id"].append(row_id)
                columns["row_ordinal"].append(ordinal)
                columns["status"].append(status)
                columns["value_c"].append(value)
                counts[status] += 1
                rows += 1
                if len(columns["row_id"]) == ROW_GROUP_SIZE:
                    _write_batch(writer, schema, columns, pa)
            try:
                next(expected)
            except StopIteration:
                pass
            else:
                raise CampaignError("adapter result CSV coverage differs")
            _write_batch(writer, schema, columns, pa)
    except BaseException:
        parquet_path.unlink(missing_ok=True)
        raise
    return rows, dict(sorted(counts.items()))


def _diagnostic_value(name: str, value: str) -> object:
    if name in {"cycle_ordinal", "row_ordinal"}:
        return int(value)
    if name in DIAGNOSTIC_BOOLEANS:
        if value not in {"true", "false"}:
            raise ValueError
        return value == "true"
    if name in DIAGNOSTIC_STRINGS or name == "row_id":
        return value or None
    if not value:
        return None
    result = float(value)
    if not math.isfinite(result):
        raise ValueError
    return result


def _convert_diagnostics(csv_path: Path, parquet_path: Path, workload: Path, cycles: int) -> int:
    pa, pq = _arrow()
    schema = _diagnostic_schema(pa)
    columns: dict[str, list[object]] = {name: [] for name in DIAGNOSTIC_HEADER}
    expected = _expected_rows(workload, cycles)
    rows = 0
    try:
        with (
            csv_path.open(encoding="utf-8", newline="") as stream,
            _parquet_writer(
                parquet_path, schema, pq, dictionary=sorted(DIAGNOSTIC_STRINGS)
            ) as writer,
        ):
            reader = csv.reader(stream)
            if tuple(next(reader, ())) != DIAGNOSTIC_HEADER:
                raise CampaignError("adapter diagnostics CSV header differs")
            for fields in reader:
                if len(fields) != len(DIAGNOSTIC_HEADER):
                    raise CampaignError("adapter diagnostics CSV row width differs")
                try:
                    wanted = next(expected)
                    observed = (int(fields[0]), fields[1], int(fields[2]))
                    if observed != wanted:
                        raise CampaignError("adapter diagnostics CSV identity differs")
                    for name, value in zip(DIAGNOSTIC_HEADER, fields, strict=True):
                        columns[name].append(_diagnostic_value(name, value))
                except StopIteration as error:
                    raise CampaignError("adapter diagnostics CSV has extra rows") from error
                except ValueError as error:
                    raise CampaignError("adapter diagnostics CSV value differs") from error
                rows += 1
                if len(columns["row_id"]) == ROW_GROUP_SIZE:
                    _write_batch(writer, schema, columns, pa)
            _write_batch(writer, schema, columns, pa)
            try:
                next(expected)
            except StopIteration:
                pass
            else:
                raise CampaignError("adapter diagnostics CSV is missing rows")
    except BaseException:
        parquet_path.unlink(missing_ok=True)
        raise
    return rows


def convert_adapter_result(
    adapter_output: Path,
    destination: Path,
    workload: Path,
    *,
    target: str,
    cycles: int,
    configuration_sha256: str,
    image_id: str,
    workload_sha256: str,
) -> dict[str, object]:
    """Validate target CSV output and atomically create its Parquet result bundle."""

    csv_path = adapter_output / "results.csv"
    adapter_manifest_path = adapter_output / "result-manifest.json"
    try:
        adapter_manifest = read_object(adapter_manifest_path)
        _require_canonical_csv(csv_path, "adapter result")
        csv_sha256 = sha256_file(csv_path)
    except (OSError, RecordError) as error:
        raise CampaignError("adapter result bundle is incomplete") from error
    if (
        adapter_manifest.get("target_id") != target
        or adapter_manifest.get("cycles") != cycles
        or adapter_manifest.get("run_configuration_sha256") != configuration_sha256
        or adapter_manifest.get("image_id") not in {None, image_id}
        or adapter_manifest.get("results_sha256") != csv_sha256
    ):
        raise CampaignError("adapter result manifest identity differs")
    destination.mkdir(parents=True)
    try:
        shutil.copyfile(adapter_manifest_path, destination / "adapter-result-manifest.json")
        rows, statuses = _convert_results(
            csv_path, destination / "results.parquet", workload, cycles
        )
        if adapter_manifest.get("result_rows") != rows:
            raise CampaignError("adapter result manifest row count differs")
        diagnostics_record: dict[str, object] | None = None
        diagnostics_path = adapter_output / "diagnostics.csv"
        if diagnostics_path.exists():
            _require_canonical_csv(diagnostics_path, "adapter diagnostics")
            diagnostics_sha256 = sha256_file(diagnostics_path)
            if (
                adapter_manifest.get("diagnostics_sha256") != diagnostics_sha256
                or adapter_manifest.get("diagnostics_rows") != rows
            ):
                raise CampaignError("adapter diagnostics manifest identity differs")
            _convert_diagnostics(
                diagnostics_path,
                destination / "diagnostics.parquet",
                workload,
                cycles,
            )
            diagnostics_record = {
                "adapter_csv_sha256": diagnostics_sha256,
                "path": "diagnostics.parquet",
                "sha256": sha256_file(destination / "diagnostics.parquet"),
            }
        elif "diagnostics_sha256" in adapter_manifest or "diagnostics_rows" in adapter_manifest:
            raise CampaignError("adapter diagnostics artifact is unavailable")
        manifest: dict[str, object] = {
            "adapter_manifest_sha256": sha256_file(destination / "adapter-result-manifest.json"),
            "adapter_results_sha256": csv_sha256,
            "compression": {"codec": "zstd", "level": 3},
            "configuration_sha256": configuration_sha256,
            "converter_id": CONVERTER_ID,
            "cycles": cycles,
            "diagnostics": diagnostics_record,
            "format_version": 2,
            "image_id": image_id,
            "parquet_sha256": sha256_file(destination / "results.parquet"),
            "pyarrow_version": PYARROW_VERSION,
            "result_rows": rows,
            "row_group_size": ROW_GROUP_SIZE,
            "schema": [
                {"name": name, "nullable": nullable, "type": kind}
                for name, kind, nullable in RESULT_SCHEMA
            ],
            "statuses": statuses,
            "target_id": target,
            "workload_sha256": workload_sha256,
        }
        (destination / "result-manifest.json").write_bytes(canonical_json(manifest))
        return manifest
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise




def verify_parquet_result(
    root: Path, *, workload: Path | None = None, cycles: int | None = None
) -> dict[str, object]:
    """Verify one authoritative format-v2 Parquet result bundle offline."""

    from heatstressbench.app.parquet.validation import verify_parquet_result as validate

    return validate(root, workload=workload, cycles=cycles)


def verify_parquet_coverage(root: Path, workload: Path, cycles: int) -> None:
    """Match stored Parquet identities to the exact transient workload order."""

    from heatstressbench.app.parquet.validation import verify_parquet_coverage as validate

    validate(root, workload, cycles)
