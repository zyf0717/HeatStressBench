"""Run result stores selected by dataset adapters."""

from __future__ import annotations

import csv
import math
import shutil
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter_ns
from typing import Protocol

from heatstressbench.errors import RunError
from heatstressbench.framework.records import atomic_write, canonical_json, read_object, sha256_file

COMPONENT_SCHEMA_ID = "hsb-wbgt-decomposition-components-csv-v2"
COMPONENT_HEADER = (
    "cycle_ordinal",
    "row_id",
    "row_ordinal",
    "tg_status",
    "tg_c",
    "tnwb_status",
    "tnwb_c",
    "wbgt_status",
    "wbgt_c",
    "relative_humidity_percent",
    "air_vapour_pressure_hpa",
    "cosine_solar_zenith",
    "effective_solar_radiation_w_m2",
    "effective_direct_fraction",
    "effective_wind_speed_m_s",
    "effective_pressure_hpa",
    "atmospheric_emissivity",
    "wet_bulb_saturation_vapour_pressure_hpa",
)
_COMPONENT_TOLERANCE_C = 1e-3


def bind_component_manifest(output: Path) -> None:
    """Bind one target-emitted component CSV into its adapter result manifest."""

    path = output / "components.csv"
    try:
        with path.open(encoding="ascii", newline="") as stream:
            reader = csv.reader(stream)
            header = next(reader)
            rows = sum(1 for _ in reader)
    except (OSError, StopIteration, UnicodeDecodeError, csv.Error) as error:
        raise RunError("adapter component bundle is incomplete") from error
    if tuple(header) != COMPONENT_HEADER or rows < 1:
        raise RunError("adapter component CSV structure differs")
    manifest_path = output / "result-manifest.json"
    manifest = read_object(manifest_path)
    expected = {
        "component_rows": rows,
        "components_schema_id": COMPONENT_SCHEMA_ID,
        "components_sha256": sha256_file(path),
    }
    for field, value in expected.items():
        recorded = manifest.get(field)
        if recorded is not None and recorded != value:
            raise RunError("adapter component manifest identity differs")
        manifest[field] = value
    atomic_write(manifest_path, canonical_json(manifest))


def _finite(value: str, *, label: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as error:
        raise RunError(f"run component {label} is malformed") from error
    if not math.isfinite(parsed):
        raise RunError(f"run component {label} is non-finite")
    return parsed


def _component_identity(
    output: Path,
    workload_rows: list[dict[str, str]],
    result_rows: list[object],
    *,
    target: str,
    cycles: int,
) -> tuple[int, str]:
    from heatstressbench.app.analysis.results import STATUSES

    path = output / "components.csv"
    try:
        with path.open(encoding="ascii", newline="") as stream:
            reader = csv.DictReader(stream)
            if tuple(reader.fieldnames or ()) != COMPONENT_HEADER:
                raise RunError(f"run component header differs: {target}")
            rows = list(reader)
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise RunError(f"run component CSV is invalid: {target}") from error
    expected_count = len(workload_rows) * cycles
    if len(rows) != expected_count or len(result_rows) != expected_count:
        raise RunError(f"run component coverage differs: {target}")
    for offset, (row, result) in enumerate(zip(rows, result_rows, strict=True)):
        if None in row or any(value is None for value in row.values()):
            raise RunError(f"run component row width differs: {target}")
        cycle = offset // len(workload_rows) + 1
        row_ordinal = offset % len(workload_rows) + 1
        workload = workload_rows[row_ordinal - 1]
        if (
            row.get("cycle_ordinal") != str(cycle)
            or row.get("row_id") != workload["row_id"]
            or row.get("row_ordinal") != str(row_ordinal)
        ):
            raise RunError(f"run component identities differ: {target}")
        values: dict[str, float | None] = {}
        for prefix in ("tg", "tnwb", "wbgt"):
            status = row.get(f"{prefix}_status")
            value_text = row.get(f"{prefix}_c", "")
            if status not in STATUSES or (status == "ok") != bool(value_text):
                raise RunError(f"run component status/value semantics differ: {target}")
            values[prefix] = (
                _finite(value_text, label=f"{prefix} value") if status == "ok" else None
            )
        for name in COMPONENT_HEADER[9:]:
            value_text = row.get(name, "")
            if row["wbgt_status"] == "ok" and not value_text:
                raise RunError(f"run component numeric evidence differs: {target}")
            if value_text:
                _finite(value_text, label=name)
        for prefix in ("wbgt", "tg", "tnwb"):
            result_status = getattr(result, f"{prefix}_status", None)
            result_value = getattr(result, f"{prefix}_c", None)
            if row[f"{prefix}_status"] != result_status:
                raise RunError(f"run component {prefix} status differs: {target}")
            component_value = values[prefix]
            if component_value is None:
                if result_value is not None:
                    raise RunError(f"run component {prefix} value differs: {target}")
            elif (
                result_value is None
                or abs(component_value - float(result_value)) > _COMPONENT_TOLERANCE_C
            ):
                raise RunError(f"run component {prefix} value differs: {target}")
        component_wbgt = values["wbgt"]
        if component_wbgt is None:
            continue
        globe = values["tg"]
        wet = values["tnwb"]
        if globe is None or wet is None:
            raise RunError(f"run component recomposition inputs differ: {target}")
        air = _finite(workload["air_temperature_c"], label="air temperature")
        recomposed = 0.1 * air + 0.2 * globe + 0.7 * wet
        if abs(recomposed - component_wbgt) > _COMPONENT_TOLERANCE_C:
            raise RunError(f"run component recomposition differs: {target}")
    return len(rows), sha256_file(path)


def _csv_identity(
    output: Path,
    workload: Path,
    *,
    target: str,
    cycles: int,
    configuration_sha256: str,
    image_id: str | None,
    operational_timings_ns: dict[str, int] | None = None,
    components_required: bool = False,
) -> dict[str, object]:
    from heatstressbench.app.analysis.results import read_results

    entries = list(output.iterdir())
    filenames = {entry.name for entry in entries}
    if (
        any(entry.is_symlink() or not entry.is_file() for entry in entries)
        or not {
            "result-manifest.json",
            "results.csv",
        }
        <= filenames
        or not filenames
        <= {
            "components.csv",
            "diagnostics.csv",
            "result-manifest.json",
            "results.csv",
        }
    ):
        raise RunError(f"run result artifact set differs: {target}")
    try:
        with workload.open(encoding="ascii", newline="") as stream:
            workload_rows = list(csv.DictReader(stream))
            source_ids = [row["row_id"] for row in workload_rows]
    except (OSError, UnicodeDecodeError, csv.Error, KeyError) as error:
        raise RunError(f"run workload identities are malformed: {target}") from error
    if not source_ids or len(set(source_ids)) != len(source_ids):
        raise RunError(f"run workload identities differ: {target}")
    try:
        rows = read_results(output)
    except RunError as error:
        raise RunError(f"run result CSV is invalid: {target}") from error
    expected = [
        (cycle, row_id, ordinal)
        for cycle in range(1, cycles + 1)
        for ordinal, row_id in enumerate(source_ids, start=1)
    ]
    if [(row.cycle_ordinal, row.row_id, row.row_ordinal) for row in rows] != expected:
        raise RunError(f"run result coverage differs: {target}")
    manifest = read_object(output / "result-manifest.json")
    if (
        manifest.get("target_id") != target
        or manifest.get("cycles") != cycles
        or manifest.get("result_rows") != len(expected)
        or manifest.get("run_configuration_sha256") != configuration_sha256
        or manifest.get("image_id") not in {None, image_id}
    ):
        raise RunError(f"run result identity differs: {target}")

    def digest(path: Path) -> str:
        started = perf_counter_ns()
        value = sha256_file(path)
        if operational_timings_ns is not None:
            operational_timings_ns["hashing_ns"] = (
                operational_timings_ns.get("hashing_ns", 0) + perf_counter_ns() - started
            )
        return value

    result: dict[str, object] = {
        "manifest_path": "result-manifest.json",
        "manifest_sha256": digest(output / "result-manifest.json"),
        "results_path": "results.csv",
        "results_schema_id": manifest["results_schema_id"],
        "results_sha256": digest(output / "results.csv"),
        "statuses": {
            component: dict(sorted(Counter(row.component(component)[0] for row in rows).items()))
            for component in ("wbgt", "tg", "tnwb")
        },
    }
    components = output / "components.csv"
    component_fields = {
        "component_rows",
        "components_schema_id",
        "components_sha256",
    }
    if components_required:
        rows_count, components_digest = _component_identity(
            output,
            workload_rows,
            rows,
            target=target,
            cycles=cycles,
        )
        if (
            manifest.get("component_rows") != rows_count
            or manifest.get("components_schema_id") != COMPONENT_SCHEMA_ID
            or manifest.get("components_sha256") != components_digest
        ):
            raise RunError(f"run component manifest identity differs: {target}")
        result.update(
            {
                "component_rows": rows_count,
                "components_path": "components.csv",
                "components_schema_id": COMPONENT_SCHEMA_ID,
                "components_sha256": components_digest,
            }
        )
    elif components.exists() or component_fields.intersection(manifest):
        raise RunError(f"unexpected run component artifact: {target}")
    diagnostics = output / "diagnostics.csv"
    if diagnostics.is_file():
        diagnostics_digest = digest(diagnostics)
        if (
            manifest.get("diagnostics_rows") != len(expected)
            or manifest.get("diagnostics_sha256") != diagnostics_digest
        ):
            raise RunError(f"run diagnostics identity differs: {target}")
        result.update(
            {
                "diagnostics": {"path": "diagnostics.csv"},
                "diagnostics_path": "diagnostics.csv",
                "diagnostics_sha256": diagnostics_digest,
            }
        )
    elif "diagnostics_rows" in manifest or "diagnostics_sha256" in manifest:
        raise RunError(f"run diagnostics artifact is unavailable: {target}")
    else:
        result["diagnostics"] = None
    return result


class ResultStore(Protocol):
    id: str
    supports_multiple_shards: bool

    def finalize(
        self,
        adapter_output: Path,
        destination: Path,
        workload: Path,
        *,
        target: str,
        cycles: int,
        configuration_sha256: str,
        image_id: str,
        workload_sha256: str,
        operational_timings_ns: dict[str, int] | None = None,
        components_required: bool = False,
    ) -> dict[str, object]: ...

    def verify(
        self,
        root: Path,
        *,
        workload: Path | None = None,
        cycles: int | None = None,
        components_required: bool = False,
    ) -> dict[str, object]: ...


@dataclass(frozen=True, slots=True)
class _Store:
    id: str
    supports_multiple_shards: bool
    finalize_result: Callable[..., dict[str, object]]
    verify_result: Callable[..., dict[str, object]]

    def finalize(
        self,
        adapter_output: Path,
        destination: Path,
        workload: Path,
        **identity: object,
    ) -> dict[str, object]:
        if identity.get("components_required") is False:
            identity.pop("components_required")
        return self.finalize_result(adapter_output, destination, workload, **identity)

    def verify(
        self,
        root: Path,
        *,
        workload: Path | None = None,
        cycles: int | None = None,
        components_required: bool = False,
    ) -> dict[str, object]:
        identity: dict[str, object] = {"workload": workload, "cycles": cycles}
        if components_required:
            identity["components_required"] = True
        return self.verify_result(root, **identity)


def _parquet_store() -> ResultStore:
    from heatstressbench.app.parquet import convert_adapter_result, verify_parquet_result

    return _Store("parquet", True, convert_adapter_result, verify_parquet_result)


def _csv_finalize(
    adapter_output: Path,
    destination: Path,
    workload: Path,
    *,
    target: str,
    cycles: int,
    configuration_sha256: str,
    image_id: str,
    workload_sha256: str,
    operational_timings_ns: dict[str, int] | None = None,
    components_required: bool = False,
) -> dict[str, object]:
    started = perf_counter_ns()
    hashing_before = (
        operational_timings_ns.get("hashing_ns", 0) if operational_timings_ns is not None else 0
    )
    result = _csv_identity(
        adapter_output,
        workload,
        target=target,
        cycles=cycles,
        configuration_sha256=configuration_sha256,
        image_id=image_id,
        operational_timings_ns=operational_timings_ns,
        components_required=components_required,
    )
    if operational_timings_ns is not None:
        hashing_duration = operational_timings_ns.get("hashing_ns", 0) - hashing_before
        operational_timings_ns["csv_validation_ns"] = perf_counter_ns() - started - hashing_duration
    result.update(
        {
            "configuration_sha256": configuration_sha256,
            "cycles": cycles,
            "format": "csv",
            "image_id": image_id,
            "target_id": target,
            "workload_sha256": workload_sha256,
        }
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(adapter_output, destination)
    return result


def _csv_verify(
    root: Path,
    *,
    workload: Path | None = None,
    cycles: int | None = None,
    components_required: bool = False,
) -> dict[str, object]:
    if workload is None or cycles is None:
        raise RunError("CSV result verification requires its workload and cycles")
    manifest = read_object(root / "result-manifest.json")
    target = manifest.get("target_id")
    configuration = manifest.get("run_configuration_sha256")
    image_id = manifest.get("image_id")
    if not all(isinstance(item, str) and item for item in (target, configuration)):
        raise RunError("CSV result manifest identity is incomplete")
    record = _csv_identity(
        root,
        workload,
        target=str(target),
        cycles=cycles,
        configuration_sha256=str(configuration),
        image_id=str(image_id) if isinstance(image_id, str) else None,
        components_required=components_required,
    )
    record.update(
        {
            "configuration_sha256": configuration,
            "cycles": cycles,
            "format": "csv",
            "image_id": image_id,
            "target_id": target,
            "workload_sha256": sha256_file(workload),
        }
    )
    return record


_STORES: Mapping[str, Callable[[], ResultStore]] = {
    "csv": lambda: _Store("csv", False, _csv_finalize, _csv_verify),
    "parquet": _parquet_store,
}


def result_store(format_id: object, *, shard_count: int = 1) -> ResultStore:
    """Resolve an adapter-declared store and enforce scalable shard output."""

    factory = _STORES.get(format_id) if isinstance(format_id, str) else None
    if factory is None:
        raise RunError(f"unknown run result format: {format_id}")
    store = factory()
    if shard_count > 1 and not store.supports_multiple_shards:
        raise RunError("multi-shard runs require the Parquet result format")
    return store
