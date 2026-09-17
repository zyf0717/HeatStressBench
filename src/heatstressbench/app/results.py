"""Run result stores selected by dataset adapters."""

from __future__ import annotations

import csv
import hashlib
import math
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter_ns
from typing import Protocol

from heatstressbench.app.contracts import (
    DECOMPOSITION_EVIDENCE_HEADER,
    DECOMPOSITION_EVIDENCE_SCHEMA_ID,
    PERFORMANCE_TRANSPORT_HEADER,
    purpose_contract,
)
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.records import atomic_write, canonical_json, read_object, sha256_file

COMPONENT_SCHEMA_ID = DECOMPOSITION_EVIDENCE_SCHEMA_ID
COMPONENT_HEADER = DECOMPOSITION_EVIDENCE_HEADER
_COMPONENT_TOLERANCE_C = 1e-3


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    role: str
    path: str
    schema_id: str
    sha256: str
    size_bytes: int
    row_count: int | None = None

    def manifest_record(self) -> dict[str, object]:
        value: dict[str, object] = {
            "path": self.path,
            "role": self.role,
            "schema_id": self.schema_id,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
        }
        if self.row_count is not None:
            value["row_count"] = self.row_count
        return value


def _csv_transport(path: Path) -> tuple[int, str, int]:
    digest = hashlib.sha256()
    newline_count = 0
    size = 0
    final_byte = b""
    try:
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                if b"\r" in chunk:
                    raise RunError("adapter result CSV must use LF line endings")
                digest.update(chunk)
                newline_count += chunk.count(b"\n")
                size += len(chunk)
                final_byte = chunk[-1:]
    except OSError as error:
        raise RunError("adapter result artifact is unavailable") from error
    if final_byte != b"\n":
        raise RunError("adapter result CSV must be LF terminated")
    rows = newline_count - 1
    if rows < 1:
        raise RunError("adapter result CSV is empty")
    return rows, digest.hexdigest(), size


def bind_adapter_output(
    output: Path,
    *,
    target: str,
    cycles: int,
    configuration_sha256: str,
    image_id: str,
    purpose: str,
    workload: Path,
) -> ArtifactRecord:
    """Validate bounded adapter identity and bind the sole purpose artifact."""

    try:
        contract = purpose_contract(purpose)
    except ValueError as error:
        raise RunError(f"adapter output purpose is invalid: {purpose}") from error
    artifact_name = contract.adapter_output
    schema_id = contract.adapter_schema_id
    role = contract.artifact_role
    report_path = output / "adapter-report.json"
    try:
        report = read_object(report_path)
    except RecordError as error:
        raise RunError("adapter report is unavailable") from error
    if (
        report.get("target_id") != target
        or report.get("cycles") != cycles
        or report.get("run_configuration_sha256") != configuration_sha256
        or report.get("image_id") != image_id
    ):
        raise RunError("adapter report identity differs")
    artifact_path = output / artifact_name
    row_count, transport_sha256, transport_size = _csv_transport(artifact_path)
    if purpose == "performance":
        from heatstressbench.app.analysis.results import STATUSES

        compute_duration_ns = report.get("compute_duration_ns")
        if (
            not isinstance(compute_duration_ns, int)
            or isinstance(compute_duration_ns, bool)
            or compute_duration_ns < 0
            or report.get("result_rows") != row_count
            or report.get("results_sha256") != transport_sha256
        ):
            raise RunError("adapter performance measurement differs")
        statuses: Counter[str] = Counter()
        try:
            with workload.open(encoding="ascii", newline="") as stream:
                workload_ids = [row["row_id"] for row in csv.DictReader(stream)]
            expected = [
                (str(cycle), row_id, str(ordinal))
                for cycle in range(1, cycles + 1)
                for ordinal, row_id in enumerate(workload_ids, 1)
            ]
            with artifact_path.open(encoding="ascii", newline="") as stream:
                reader = csv.DictReader(stream)
                if tuple(reader.fieldnames or ()) != PERFORMANCE_TRANSPORT_HEADER:
                    raise RunError("adapter performance transport header differs")
                for identity, row in zip(expected, reader, strict=True):
                    if None in row or any(value is None for value in row.values()):
                        raise RunError("adapter performance transport row width differs")
                    if tuple(row[field] for field in reader.fieldnames[:3]) != identity:
                        raise RunError("adapter performance transport identities differ")
                    status = row["wbgt_status"]
                    value = row["wbgt_c"]
                    if status not in STATUSES or (status == "ok") != bool(value):
                        raise RunError("adapter performance transport status/value differs")
                    if value:
                        _finite(value, label="performance WBGT")
                    statuses[status] += 1
        except (OSError, UnicodeDecodeError, csv.Error, KeyError, ValueError) as error:
            raise RunError("adapter performance transport is invalid") from error
        performance_report = {
            "compute_duration_ns": compute_duration_ns,
            "cycles": cycles,
            "format_version": 1,
            "logical_evaluations": row_count,
            "result_digest": transport_sha256,
            "schema_id": contract.artifact_schema_id,
            "statuses": dict(sorted(statuses.items())),
            "target_id": target,
        }
        artifact_path = output / "performance-report.json"
        atomic_write(artifact_path, canonical_json(performance_report))
        (output / "results.csv").unlink()
        artifact_name = contract.artifact_output
        schema_id = contract.artifact_schema_id
        retained_size = artifact_path.stat().st_size
        artifact = ArtifactRecord(
            role,
            artifact_name,
            schema_id,
            sha256_file(artifact_path),
            retained_size,
        )
    else:
        artifact = ArtifactRecord(
            role,
            artifact_name,
            schema_id,
            transport_sha256,
            transport_size,
            row_count,
        )
    adapter_identity = {
        key: value
        for key, value in report.items()
        if key
        not in {
            "cycles",
            "format_version",
            "image_id",
            "result_rows",
            "results_sha256",
            "run_configuration_sha256",
            "target_id",
        }
    }
    manifest: dict[str, object] = {
        "adapter": adapter_identity,
        "artifact": artifact.manifest_record(),
        "artifact_path": artifact_name,
        "cycles": cycles,
        "format_version": 3,
        "image_id": image_id,
        "operation_id": report.get("operation_id"),
        "result_rows": row_count,
        "results_schema_id": schema_id,
        "results_sha256": artifact.sha256,
        "transport_sha256": transport_sha256 if purpose == "performance" else None,
        "run_configuration_sha256": configuration_sha256,
        "target_id": target,
    }
    diagnostics = output / "diagnostics.csv"
    if diagnostics.is_file():
        diagnostics_rows, diagnostics_sha256, _ = _csv_transport(diagnostics)
        manifest.update(
            {
                "diagnostics_rows": diagnostics_rows,
                "diagnostics_sha256": diagnostics_sha256,
            }
        )
    atomic_write(output / "result-manifest.json", canonical_json(manifest))
    report_path.unlink()
    return artifact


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

    path = output / "evidence.csv"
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
            # Diagnostic availability is independent of finite target outputs.
            # Blank evidence preserves unavailable/non-finite derived quantities.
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
    image_id: str,
    operational_timings_ns: dict[str, int] | None = None,
    components_required: bool = False,
) -> dict[str, object]:
    from heatstressbench.app.analysis.results import read_results

    entries = list(output.iterdir())
    filenames = {entry.name for entry in entries}
    row_artifact = "evidence.csv" if components_required else "results.csv"
    if (
        any(entry.is_symlink() or not entry.is_file() for entry in entries)
        or not {"result-manifest.json", row_artifact} <= filenames
        or not filenames <= {row_artifact, "diagnostics.csv", "result-manifest.json"}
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
        rows = read_results(output, evidence=components_required)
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
        or manifest.get("image_id") != image_id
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

    manifest_digest = digest(output / "result-manifest.json")
    row_digest = digest(output / row_artifact)
    result: dict[str, object] = {
        "artifacts": [
            {
                "path": "result-manifest.json",
                "role": "manifest",
                "sha256": manifest_digest,
                "size_bytes": (output / "result-manifest.json").stat().st_size,
            },
            {
                "path": row_artifact,
                "role": "evidence" if components_required else "results",
                "schema_id": manifest["results_schema_id"],
                "sha256": row_digest,
                "size_bytes": (output / row_artifact).stat().st_size,
            },
        ],
        "results_schema_id": manifest["results_schema_id"],
        "statuses": {
            component: dict(sorted(Counter(row.component(component)[0] for row in rows).items()))
            for component in ("wbgt", "tg", "tnwb")
        },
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
            manifest.get("result_rows") != rows_count
            or manifest.get("results_schema_id") != COMPONENT_SCHEMA_ID
            or manifest.get("results_sha256") != components_digest
        ):
            raise RunError(f"run component manifest identity differs: {target}")
        result["evidence_schema_id"] = COMPONENT_SCHEMA_ID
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
            }
        )
        artifacts = result["artifacts"]
        assert isinstance(artifacts, list)
        artifacts.append(
            {
                "path": "diagnostics.csv",
                "role": "diagnostics",
                "sha256": diagnostics_digest,
                "size_bytes": diagnostics.stat().st_size,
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
    options: Mapping[str, object] | None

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
    options: Mapping[str, object] | None = None

    def finalize(
        self,
        adapter_output: Path,
        destination: Path,
        workload: Path,
        **identity: object,
    ) -> dict[str, object]:
        if identity.get("components_required") is False:
            identity.pop("components_required")
        return self.finalize_result(
            adapter_output,
            destination,
            workload,
            **(dict(self.options or {}) | identity),
        )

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
        return self.verify_result(root, **(dict(self.options or {}) | identity))


def _parquet_store(settings: object | None) -> ResultStore:
    from heatstressbench.app.parquet import (
        DEFAULT_PARQUET_SETTINGS,
        PARQUET_FLOAT_ENCODINGS,
        PARQUET_FLOAT_TYPES,
        convert_adapter_result,
        verify_parquet_result,
    )

    value = DEFAULT_PARQUET_SETTINGS if settings is None else settings
    if (
        not isinstance(value, Mapping)
        or set(value) != {"float_encoding", "float_type"}
        or not isinstance(value.get("float_type"), str)
        or value.get("float_type") not in PARQUET_FLOAT_TYPES
        or not isinstance(value.get("float_encoding"), str)
        or value.get("float_encoding") not in PARQUET_FLOAT_ENCODINGS
    ):
        raise RunError("run Parquet settings differ")
    return _Store(
        "parquet",
        True,
        convert_adapter_result,
        verify_parquet_result,
        {
            "float_type": str(value["float_type"]),
            "float_encoding": str(value["float_encoding"]),
        },
    )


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
    adapter_output.replace(destination)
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
    if not all(isinstance(item, str) and item for item in (target, configuration, image_id)):
        raise RunError("CSV result manifest identity is incomplete")
    record = _csv_identity(
        root,
        workload,
        target=str(target),
        cycles=cycles,
        configuration_sha256=str(configuration),
        image_id=str(image_id),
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


_STORES: Mapping[str, Callable[[object | None], ResultStore]] = {
    "csv": lambda _settings: _Store("csv", False, _csv_finalize, _csv_verify),
    "parquet": _parquet_store,
}


def result_store(
    format_id: object, *, shard_count: int = 1, parquet: object | None = None
) -> ResultStore:
    """Resolve an adapter-declared store and enforce scalable shard output."""

    factory = _STORES.get(format_id) if isinstance(format_id, str) else None
    if factory is None:
        raise RunError(f"unknown run result format: {format_id}")
    store = factory(parquet)
    if shard_count > 1 and not store.supports_multiple_shards:
        raise RunError("multi-shard runs require the Parquet result format")
    return store
