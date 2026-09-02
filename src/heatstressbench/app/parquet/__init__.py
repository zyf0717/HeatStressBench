"""Canonical Parquet transport for multi-shard run results."""

from __future__ import annotations

import importlib.metadata
import re
import shutil
from collections import Counter
from pathlib import Path
from time import perf_counter_ns

from heatstressbench.app.analysis.results import (
    COMPARISON_RESULT_SCHEMA_ID,
    RESULT_HEADER,
    STATUSES,
)
from heatstressbench.app.contracts import (
    COMPARISON_PARQUET_FLOAT32_SCHEMA_ID,
    COMPARISON_PARQUET_FLOAT64_SCHEMA_ID,
)
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.records import canonical_json, read_object, sha256_file

PYARROW_VERSION = "25.0.0"
ROW_GROUP_SIZE = 100_000
CSV_BLOCK_SIZE = 8 * 1024 * 1024
CONVERTER_ID = "hsb-result-csv-to-parquet-v4"
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
FLOAT_COLUMNS = ("wbgt_c", "tg_c", "tnwb_c")
PARQUET_FLOAT_TYPES = frozenset({"float32", "float64"})
PARQUET_FLOAT_ENCODINGS = frozenset({"byte_stream_split", "plain"})
DEFAULT_PARQUET_SETTINGS = {
    "float_type": "float32",
    "float_encoding": "byte_stream_split",
}


def result_schema(float_type: str) -> tuple[tuple[str, str, bool], ...]:
    if not isinstance(float_type, str) or float_type not in PARQUET_FLOAT_TYPES:
        raise RunError("run Parquet float type differs")
    return (
        ("cycle_ordinal", "uint32", False),
        ("row_id", "utf8", False),
        ("row_ordinal", "uint32", False),
        ("wbgt_status", "utf8-dictionary", False),
        ("wbgt_c", float_type, True),
        ("tg_status", "utf8-dictionary", False),
        ("tg_c", float_type, True),
        ("tnwb_status", "utf8-dictionary", False),
        ("tnwb_c", float_type, True),
    )


RESULT_SCHEMA = result_schema("float32")


def result_schema_id(float_type: str) -> str:
    if float_type == "float32":
        return COMPARISON_PARQUET_FLOAT32_SCHEMA_ID
    if float_type == "float64":
        return COMPARISON_PARQUET_FLOAT64_SCHEMA_ID
    raise RunError("run Parquet float type differs")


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


def _add_timing(timings: dict[str, int] | None, phase: str, duration_ns: int) -> None:
    if timings is not None:
        timings[phase] = timings.get(phase, 0) + duration_ns


def _timed_sha256(path: Path, timings: dict[str, int] | None) -> str:
    started = perf_counter_ns()
    digest = sha256_file(path)
    _add_timing(timings, "hashing_ns", perf_counter_ns() - started)
    return digest


def _arrow() -> tuple[object, object]:
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as error:
        raise RunError("Parquet run results require PyArrow") from error
    version = importlib.metadata.version("pyarrow")
    if version != PYARROW_VERSION:
        raise RunError(f"sharded run results require pyarrow=={PYARROW_VERSION}")
    return pa, pq


def _arrow_csv() -> tuple[object, object, object, object]:
    pa, pq = _arrow()
    import pyarrow.compute as pc
    import pyarrow.csv as pacsv

    return pa, pq, pc, pacsv


def _schema(pa: object, float_type: str = "float32") -> object:
    floating = pa.float32() if float_type == "float32" else pa.float64()  # type: ignore[attr-defined]
    result_schema(float_type)
    return pa.schema(  # type: ignore[attr-defined]
        [
            pa.field("cycle_ordinal", pa.uint32(), nullable=False),  # type: ignore[attr-defined]
            pa.field("row_id", pa.string(), nullable=False),  # type: ignore[attr-defined]
            pa.field("row_ordinal", pa.uint32(), nullable=False),  # type: ignore[attr-defined]
            pa.field("wbgt_status", pa.string(), nullable=False),  # type: ignore[attr-defined]
            pa.field("wbgt_c", floating, nullable=True),  # type: ignore[attr-defined]
            pa.field("tg_status", pa.string(), nullable=False),  # type: ignore[attr-defined]
            pa.field("tg_c", floating, nullable=True),  # type: ignore[attr-defined]
            pa.field("tnwb_status", pa.string(), nullable=False),  # type: ignore[attr-defined]
            pa.field("tnwb_c", floating, nullable=True),  # type: ignore[attr-defined]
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


def _require_canonical_csv(path: Path, label: str) -> None:
    seen = False
    ended = False
    try:
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                if b"\r" in block:
                    raise RunError(f"{label} CSV must use LF line endings")
                seen = True
                ended = block.endswith(b"\n")
    except OSError as error:
        raise RunError(f"{label} CSV is unavailable") from error
    if not seen or not ended:
        raise RunError(f"{label} CSV must end with LF")


def _require_header(path: Path, header: tuple[str, ...], label: str) -> None:
    try:
        with path.open("rb") as stream:
            observed = stream.readline()
    except OSError as error:
        raise RunError(f"{label} CSV is unavailable") from error
    expected = (",".join(header) + "\n").encode("ascii")
    if observed != expected:
        raise RunError(f"{label} CSV header differs")


def _all_true(value: object, pc: object) -> bool:
    return bool(pc.all(pc.fill_null(value, False)).as_py())  # type: ignore[attr-defined]


def _any_true(value: object, pc: object) -> bool:
    return bool(pc.any(pc.fill_null(value, False)).as_py())  # type: ignore[attr-defined]


def _read_workload_ids(workload: Path, pa: object, pc: object, pacsv: object) -> object:
    try:
        table = pacsv.read_csv(  # type: ignore[attr-defined]
            workload,
            read_options=pacsv.ReadOptions(use_threads=True),  # type: ignore[attr-defined]
            convert_options=pacsv.ConvertOptions(  # type: ignore[attr-defined]
                column_types={"row_id": pa.string()},  # type: ignore[attr-defined]
                include_columns=["row_id"],
                strings_can_be_null=False,
            ),
        )
        row_ids = table.column("row_id").combine_chunks()
    except Exception as error:
        raise RunError("run shard workload is malformed") from error
    if (
        len(row_ids) < 1
        or row_ids.null_count
        or not _all_true(
            pc.not_equal(row_ids, ""),
            pc,  # type: ignore[attr-defined]
        )
    ):
        raise RunError("run shard workload identity differs")
    return row_ids


def _validate_identities(
    batch: object,
    workload_ids: object,
    cycles: int,
    offset: int,
    pa: object,
    pc: object,
    *,
    label: str,
) -> int:
    rows = int(batch.num_rows)  # type: ignore[attr-defined]
    workload_rows = len(workload_ids)  # type: ignore[arg-type]
    expected_rows = workload_rows * cycles
    if offset + rows > expected_rows:
        raise RunError(f"{label} has extra rows")
    cycle = pc.cast(batch.column("cycle_ordinal"), pa.int64())  # type: ignore[attr-defined]
    ordinal = pc.cast(batch.column("row_ordinal"), pa.int64())  # type: ignore[attr-defined]
    if cycle.null_count or ordinal.null_count:  # type: ignore[attr-defined]
        raise RunError(f"{label} identities differ")
    valid_cycle = pc.and_(pc.greater_equal(cycle, 1), pc.less_equal(cycle, cycles))  # type: ignore[attr-defined]
    valid_ordinal = pc.and_(  # type: ignore[attr-defined]
        pc.greater_equal(ordinal, 1),
        pc.less_equal(ordinal, workload_rows),  # type: ignore[attr-defined]
    )
    if not _all_true(pc.and_(valid_cycle, valid_ordinal), pc):  # type: ignore[attr-defined]
        raise RunError(f"{label} identities differ")
    zero_ordinal = pc.subtract(ordinal, 1)  # type: ignore[attr-defined]
    linear = pc.add(  # type: ignore[attr-defined]
        pc.multiply(pc.subtract(cycle, 1), workload_rows),
        zero_ordinal,  # type: ignore[attr-defined]
    )
    expected_linear = pa.array(range(offset, offset + rows), type=pa.int64())  # type: ignore[attr-defined]
    expected_ids = pc.take(workload_ids, zero_ordinal)  # type: ignore[attr-defined]
    if not _all_true(pc.equal(linear, expected_linear), pc) or not _all_true(  # type: ignore[attr-defined]
        pc.equal(batch.column("row_id"), expected_ids),
        pc,  # type: ignore[attr-defined]
    ):
        raise RunError(f"{label} identities differ")
    return offset + rows


def _status_counts(status: object, pc: object) -> dict[str, int]:
    return {
        str(item["values"]): int(item["counts"])
        for item in pc.value_counts(status).to_pylist()  # type: ignore[attr-defined]
    }


def _validate_result_batch(
    batch: object, pa: object, pc: object, *, label: str = "adapter result CSV"
) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {}
    for component in ("wbgt", "tg", "tnwb"):
        status = batch.column(f"{component}_status")  # type: ignore[attr-defined]
        value = batch.column(f"{component}_c")  # type: ignore[attr-defined]
        if status.null_count or not _all_true(  # type: ignore[attr-defined]
            pc.is_in(status, value_set=pa.array(sorted(STATUSES))),
            pc,  # type: ignore[attr-defined]
        ):
            raise RunError(f"{label} {component} status differs")
        successful = pc.equal(status, "ok")  # type: ignore[attr-defined]
        present = pc.is_valid(value)  # type: ignore[attr-defined]
        if not _all_true(pc.equal(successful, present), pc):  # type: ignore[attr-defined]
            failed_with_value = pc.and_(pc.invert(successful), present)  # type: ignore[attr-defined]
            if _any_true(failed_with_value, pc):
                raise RunError(f"{label} failed {component} carries a value")
            raise RunError(f"{label} successful {component} is malformed")
        finite_or_null = pc.or_(pc.invert(present), pc.fill_null(pc.is_finite(value), False))
        if not _all_true(finite_or_null, pc):
            raise RunError(f"{label} contains a non-finite {component} value")
        counts[component] = _status_counts(status, pc)
    return counts


class _RowGroupWriter:
    def __init__(self, writer: object, schema: object, pa: object) -> None:
        self.writer = writer
        self.schema = schema
        self.pa = pa
        self.pending: list[object] = []
        self.pending_rows = 0

    def add(self, batch: object) -> None:
        offset = 0
        rows = int(batch.num_rows)  # type: ignore[attr-defined]
        while offset < rows:
            take = min(ROW_GROUP_SIZE - self.pending_rows, rows - offset)
            self.pending.append(batch.slice(offset, take))  # type: ignore[attr-defined]
            self.pending_rows += take
            offset += take
            if self.pending_rows == ROW_GROUP_SIZE:
                self._flush()

    def finish(self) -> None:
        if self.pending_rows:
            self._flush()

    def _flush(self) -> None:
        table = self.pa.Table.from_batches(self.pending, schema=self.schema).combine_chunks()
        self.writer.write_table(table, row_group_size=self.pending_rows)
        self.pending.clear()
        self.pending_rows = 0


def _parquet_writer(
    path: Path,
    schema: object,
    pq: object,
    *,
    dictionary: list[str],
    byte_stream_split: list[str] | bool = False,
) -> object:
    return pq.ParquetWriter(  # type: ignore[attr-defined]
        path,
        schema,
        version="2.6",
        compression="zstd",
        compression_level=3,
        use_dictionary=dictionary,
        use_byte_stream_split=byte_stream_split,
        write_statistics=True,
        data_page_version="1.0",
    )


def _convert_results(
    csv_path: Path,
    parquet_path: Path,
    workload: Path,
    cycles: int,
    float_type: str,
    float_encoding: str,
    timings: dict[str, int] | None = None,
) -> tuple[int, dict[str, dict[str, int]]]:
    pa, pq, pc, pacsv = _arrow_csv()
    schema = _schema(pa, float_type)
    started = perf_counter_ns()
    _require_header(csv_path, RESULT_HEADER, "adapter result")
    workload_ids = _read_workload_ids(workload, pa, pc, pacsv)
    _add_timing(timings, "csv_validation_ns", perf_counter_ns() - started)
    counts = {component: Counter[str]() for component in ("wbgt", "tg", "tnwb")}
    offset = 0
    try:
        started = perf_counter_ns()
        reader = pacsv.open_csv(  # type: ignore[attr-defined]
            csv_path,
            read_options=pacsv.ReadOptions(block_size=CSV_BLOCK_SIZE, use_threads=True),  # type: ignore[attr-defined]
            convert_options=pacsv.ConvertOptions(  # type: ignore[attr-defined]
                column_types={name: schema.field(name).type for name in RESULT_HEADER},
                include_columns=list(RESULT_HEADER),
                null_values=[""],
                strings_can_be_null=False,
            ),
        )
        _add_timing(timings, "csv_validation_ns", perf_counter_ns() - started)
        writer = _parquet_writer(
            parquet_path,
            schema,
            pq,
            dictionary=["wbgt_status", "tg_status", "tnwb_status"],
            byte_stream_split=(
                list(FLOAT_COLUMNS) if float_encoding == "byte_stream_split" else False
            ),
        )
        try:
            output = _RowGroupWriter(writer, schema, pa)
            batches = iter(reader)
            while True:
                started = perf_counter_ns()
                try:
                    batch = next(batches)
                except StopIteration:
                    _add_timing(timings, "csv_validation_ns", perf_counter_ns() - started)
                    break
                offset = _validate_identities(
                    batch,
                    workload_ids,
                    cycles,
                    offset,
                    pa,
                    pc,
                    label="adapter result CSV",
                )
                for component, component_counts in _validate_result_batch(batch, pa, pc).items():
                    counts[component].update(component_counts)
                _add_timing(timings, "csv_validation_ns", perf_counter_ns() - started)
                started = perf_counter_ns()
                normalized = pa.RecordBatch.from_arrays(  # type: ignore[attr-defined]
                    [batch.column(name) for name in RESULT_HEADER], schema=schema
                )
                output.add(normalized)
                _add_timing(timings, "parquet_encoding_ns", perf_counter_ns() - started)
            if offset != len(workload_ids) * cycles:
                raise RunError("adapter result CSV coverage differs")
            started = perf_counter_ns()
            output.finish()
            _add_timing(timings, "parquet_encoding_ns", perf_counter_ns() - started)
        finally:
            started = perf_counter_ns()
            writer.close()
            _add_timing(timings, "parquet_encoding_ns", perf_counter_ns() - started)
    except RunError:
        parquet_path.unlink(missing_ok=True)
        raise
    except BaseException:
        parquet_path.unlink(missing_ok=True)
        raise RunError("adapter result CSV data is malformed") from None
    return offset, {
        component: dict(sorted(component_counts.items()))
        for component, component_counts in counts.items()
    }


def _convert_diagnostics(
    csv_path: Path,
    parquet_path: Path,
    workload: Path,
    cycles: int,
    timings: dict[str, int] | None = None,
) -> int:
    pa, pq, pc, pacsv = _arrow_csv()
    schema = _diagnostic_schema(pa)
    started = perf_counter_ns()
    _require_header(csv_path, DIAGNOSTIC_HEADER, "adapter diagnostics")
    workload_ids = _read_workload_ids(workload, pa, pc, pacsv)
    _add_timing(timings, "csv_validation_ns", perf_counter_ns() - started)
    offset = 0
    try:
        started = perf_counter_ns()
        reader = pacsv.open_csv(  # type: ignore[attr-defined]
            csv_path,
            read_options=pacsv.ReadOptions(block_size=CSV_BLOCK_SIZE, use_threads=True),  # type: ignore[attr-defined]
            convert_options=pacsv.ConvertOptions(  # type: ignore[attr-defined]
                column_types={name: schema.field(name).type for name in DIAGNOSTIC_HEADER},
                include_columns=list(DIAGNOSTIC_HEADER),
                null_values=[""],
                strings_can_be_null=True,
                true_values=["true"],
                false_values=["false"],
            ),
        )
        _add_timing(timings, "csv_validation_ns", perf_counter_ns() - started)
        writer = _parquet_writer(parquet_path, schema, pq, dictionary=sorted(DIAGNOSTIC_STRINGS))
        try:
            output = _RowGroupWriter(writer, schema, pa)
            batches = iter(reader)
            while True:
                started = perf_counter_ns()
                try:
                    batch = next(batches)
                except StopIteration:
                    _add_timing(timings, "csv_validation_ns", perf_counter_ns() - started)
                    break
                offset = _validate_identities(
                    batch,
                    workload_ids,
                    cycles,
                    offset,
                    pa,
                    pc,
                    label="adapter diagnostics CSV",
                )
                if any(batch.column(name).null_count for name in DIAGNOSTIC_BOOLEANS):
                    raise RunError("adapter diagnostics CSV value differs")
                for name in DIAGNOSTIC_HEADER:
                    if name in {
                        "cycle_ordinal",
                        "row_id",
                        "row_ordinal",
                        *DIAGNOSTIC_BOOLEANS,
                        *DIAGNOSTIC_STRINGS,
                    }:
                        continue
                    values = batch.column(name)
                    finite_or_null = pc.or_(  # type: ignore[attr-defined]
                        pc.invert(pc.is_valid(values)),  # type: ignore[attr-defined]
                        pc.fill_null(pc.is_finite(values), False),  # type: ignore[attr-defined]
                    )
                    if not _all_true(finite_or_null, pc):
                        raise RunError("adapter diagnostics CSV value differs")
                _add_timing(timings, "csv_validation_ns", perf_counter_ns() - started)
                started = perf_counter_ns()
                normalized = pa.RecordBatch.from_arrays(  # type: ignore[attr-defined]
                    [batch.column(name) for name in DIAGNOSTIC_HEADER], schema=schema
                )
                output.add(normalized)
                _add_timing(timings, "parquet_encoding_ns", perf_counter_ns() - started)
            if offset != len(workload_ids) * cycles:
                raise RunError("adapter diagnostics CSV is missing rows")
            started = perf_counter_ns()
            output.finish()
            _add_timing(timings, "parquet_encoding_ns", perf_counter_ns() - started)
        finally:
            started = perf_counter_ns()
            writer.close()
            _add_timing(timings, "parquet_encoding_ns", perf_counter_ns() - started)
    except RunError:
        parquet_path.unlink(missing_ok=True)
        raise
    except BaseException:
        parquet_path.unlink(missing_ok=True)
        raise RunError("adapter diagnostics CSV value differs") from None
    return offset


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
    float_type: str = "float32",
    float_encoding: str = "byte_stream_split",
    operational_timings_ns: dict[str, int] | None = None,
) -> dict[str, object]:
    """Validate target CSV output and atomically create its Parquet result bundle."""

    result_schema(float_type)
    if not isinstance(float_encoding, str) or float_encoding not in PARQUET_FLOAT_ENCODINGS:
        raise RunError("run Parquet float encoding differs")
    retained_schema_id = result_schema_id(float_type)
    csv_path = adapter_output / "results.csv"
    adapter_manifest_path = adapter_output / "result-manifest.json"
    try:
        adapter_manifest = read_object(adapter_manifest_path)
        started = perf_counter_ns()
        _require_canonical_csv(csv_path, "adapter result")
        _add_timing(operational_timings_ns, "csv_validation_ns", perf_counter_ns() - started)
        csv_sha256 = _timed_sha256(csv_path, operational_timings_ns)
    except (OSError, RecordError) as error:
        raise RunError("adapter result bundle is incomplete") from error
    if (
        adapter_manifest.get("target_id") != target
        or adapter_manifest.get("cycles") != cycles
        or adapter_manifest.get("run_configuration_sha256") != configuration_sha256
        or adapter_manifest.get("image_id") != image_id
        or adapter_manifest.get("results_sha256") != csv_sha256
        or adapter_manifest.get("format_version") != 3
        or adapter_manifest.get("results_schema_id") != COMPARISON_RESULT_SCHEMA_ID
    ):
        raise RunError("adapter result manifest identity differs")
    destination.mkdir(parents=True)
    try:
        rows, statuses = _convert_results(
            csv_path,
            destination / "results.parquet",
            workload,
            cycles,
            float_type,
            float_encoding,
            operational_timings_ns,
        )
        if adapter_manifest.get("result_rows") != rows:
            raise RunError("adapter result manifest row count differs")
        diagnostics_record: dict[str, object] | None = None
        diagnostics_path = adapter_output / "diagnostics.csv"
        if diagnostics_path.exists():
            started = perf_counter_ns()
            _require_canonical_csv(diagnostics_path, "adapter diagnostics")
            _add_timing(operational_timings_ns, "csv_validation_ns", perf_counter_ns() - started)
            diagnostics_sha256 = _timed_sha256(diagnostics_path, operational_timings_ns)
            if (
                adapter_manifest.get("diagnostics_sha256") != diagnostics_sha256
                or adapter_manifest.get("diagnostics_rows") != rows
            ):
                raise RunError("adapter diagnostics manifest identity differs")
            _convert_diagnostics(
                diagnostics_path,
                destination / "diagnostics.parquet",
                workload,
                cycles,
                operational_timings_ns,
            )
            diagnostics_record = {
                "transport_sha256": diagnostics_sha256,
                "path": "diagnostics.parquet",
                "sha256": _timed_sha256(
                    destination / "diagnostics.parquet", operational_timings_ns
                ),
            }
        elif "diagnostics_sha256" in adapter_manifest or "diagnostics_rows" in adapter_manifest:
            raise RunError("adapter diagnostics artifact is unavailable")
        parquet_sha256 = _timed_sha256(destination / "results.parquet", operational_timings_ns)
        artifacts: list[dict[str, object]] = [
            {
                "path": "results.parquet",
                "role": "results",
                "schema_id": retained_schema_id,
                "sha256": parquet_sha256,
                "size_bytes": (destination / "results.parquet").stat().st_size,
            }
        ]
        if diagnostics_record is not None:
            artifacts.append(
                {
                    "path": "diagnostics.parquet",
                    "role": "diagnostics",
                    "sha256": diagnostics_record["sha256"],
                    "size_bytes": (destination / "diagnostics.parquet").stat().st_size,
                }
            )
        manifest: dict[str, object] = {
            "adapter": adapter_manifest.get("adapter", {}),
            "artifacts": artifacts,
            "transport_sha256": csv_sha256,
            "compression": {"codec": "zstd", "level": 3},
            "configuration_sha256": configuration_sha256,
            "converter_id": CONVERTER_ID,
            "cycles": cycles,
            "diagnostics": diagnostics_record,
            "format_version": 5,
            "image_id": image_id,
            "parquet_sha256": parquet_sha256,
            "pyarrow_version": PYARROW_VERSION,
            "result_rows": rows,
            "results_schema_id": retained_schema_id,
            "parquet": {
                "float_encoding": float_encoding,
                "float_type": float_type,
            },
            "row_group_size": ROW_GROUP_SIZE,
            "schema": [
                {"name": name, "nullable": nullable, "type": kind}
                for name, kind, nullable in result_schema(float_type)
            ],
            "statuses": statuses,
            "target_id": target,
            "workload_sha256": workload_sha256,
        }
        manifest_path = destination / "result-manifest.json"
        manifest_path.write_bytes(canonical_json(manifest))
        return {
            **manifest,
            "artifacts": [
                {
                    "path": "result-manifest.json",
                    "role": "manifest",
                    "sha256": _timed_sha256(manifest_path, operational_timings_ns),
                    "size_bytes": manifest_path.stat().st_size,
                },
                *artifacts,
            ],
        }
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def verify_parquet_result(
    root: Path,
    *,
    workload: Path | None = None,
    cycles: int | None = None,
    float_type: str | None = None,
    float_encoding: str | None = None,
) -> dict[str, object]:
    """Verify one authoritative Parquet result bundle offline."""

    from heatstressbench.app.parquet.validation import verify_parquet_result as validate

    return validate(
        root,
        workload=workload,
        cycles=cycles,
        float_type=float_type,
        float_encoding=float_encoding,
    )


def verify_parquet_coverage(root: Path, workload: Path, cycles: int) -> None:
    """Match stored Parquet identities to the exact transient workload order."""

    from heatstressbench.app.parquet.validation import verify_parquet_coverage as validate

    validate(root, workload, cycles)
