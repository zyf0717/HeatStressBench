"""Deterministic target projections and realistic capability cohorts."""

from __future__ import annotations

import csv
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from heatstressbench.app.targets.registry import target_ids
from heatstressbench.app.wind import wind_speed_2m_liljegren
from heatstressbench.errors import RunError
from heatstressbench.framework.records import canonical_json_bytes

BASE_HEADER = (
    "row_id",
    "air_temperature_c",
    "dew_point_c",
    "wind_speed_m_s",
    "solar_radiation_w_m2",
    "timestamp_utc",
    "longitude_deg_east",
    "latitude_deg_north",
    "pressure_hpa",
    "direct_fraction",
)
JULIA_HEADER = (*BASE_HEADER, "diffuse_horizontal_w_m2")
KWODZICKI_PYWBGT_HEADER = (*BASE_HEADER, "source_interval_start_utc")
TARGETS = target_ids()


def projection_profile(variant: str, target_id: str, wind_height_m: int) -> str:
    """Return the semantic workload projection identity for one target."""

    if target_id not in TARGETS or wind_height_m not in {2, 10}:
        raise RunError("target projection profile differs")
    if variant == "decomposition":
        return f"decomposition-{target_id}-{wind_height_m}m"
    if variant == "generated":
        return f"canonical-{wind_height_m}m"
    cohort = (
        "heatstress-fixed-controls"
        if target_id == "heatstress"
        else "julia-diffuse"
        if target_id == "heatstress-jl"
        else "kwodzicki-pywbgt-interval"
        if target_id == "kwodzicki-pywbgt"
        else "native-base"
    )
    return f"{variant}-{cohort}-{wind_height_m}m"


@dataclass(frozen=True, slots=True)
class RealisticProjection:
    target_id: str
    row_count: int
    input_sha256: str
    row_map_sha256: str


@dataclass(frozen=True, slots=True)
class HarmonizedCohort:
    controls: tuple[str, ...]
    targets: tuple[str, ...]
    control_semantics_sha256: str
    effective_controls: dict[str, dict[str, object]]


@dataclass(frozen=True, slots=True)
class ProjectionMapRow:
    projected_row_id: str
    source_row_id: str
    location_id: str
    window_id: str
    interval_start_utc: str


@dataclass(frozen=True, slots=True)
class GriddedProjectionMapRow:
    projected_row_id: str
    source_row_id: str
    region_id: str
    grid_cell_id: str
    interval_start_utc: str


@dataclass(frozen=True, slots=True)
class CanonicalProjectionMapRow:
    projected_row_id: str
    source_row_id: str


@dataclass(frozen=True, slots=True)
class VerifiedProjectionMaps:
    rows: tuple[ProjectionMapRow, ...]
    sha256_by_target: dict[str, str]


@dataclass(frozen=True, slots=True)
class VerifiedGriddedProjectionMaps:
    rows: tuple[GriddedProjectionMapRow, ...]
    sha256_by_target: dict[str, str]


@dataclass(frozen=True, slots=True)
class VerifiedEffectiveControls:
    value_sha256_by_control: dict[str, str]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def resolve_wind_values(
    rows: list[dict[str, str]],
    height_m: int,
    *,
    source_10m: str,
    source_2m: str | None = None,
    time_field: str = "timestamp_utc",
    supplied: Sequence[str] | None = None,
) -> list[str]:
    if supplied is not None:
        if (
            height_m != 2
            or len(supplied) != len(rows)
            or any(not isinstance(value, str) or not value for value in supplied)
        ):
            raise RunError("precomputed wind-height values differ")
        return list(supplied)
    if height_m == 10:
        return [row[source_10m] for row in rows]
    if height_m != 2:
        raise RunError("target wind height differs")
    if source_2m is not None:
        try:
            native = [row[source_2m] for row in rows]
        except KeyError as error:
            raise RunError("native 2 m wind is unavailable") from error
        if any(not value for value in native):
            raise RunError("native 2 m wind is unavailable")
        return native
    try:
        converted = wind_speed_2m_liljegren(
            [float(row[source_10m]) for row in rows],
            [
                float(row["solar_radiation_w_m2" if "solar_radiation_w_m2" in row else "ghi_w_m2"])
                for row in rows
            ],
            [float(row["latitude_deg_north"]) for row in rows],
            [float(row["longitude_deg_east"]) for row in rows],
            [datetime.strptime(row[time_field], "%Y-%m-%dT%H:%M:%SZ") for row in rows],
        )
    except (KeyError, TypeError, ValueError) as error:
        raise RunError("wind-height conversion inputs differ") from error
    return [format(float(value), ".6f") for value in converted]


def projected_wind_values(source: Path, variant: str, height_m: int) -> tuple[str, ...]:
    """Compute one reusable wind vector for single-shard target projection."""

    try:
        with source.open(encoding="ascii", newline="") as stream:
            rows = list(csv.DictReader(stream))
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise RunError("wind-height source workload is malformed") from error
    if not rows:
        raise RunError("wind-height source workload is empty")
    if variant in {"generated", "decomposition"}:
        values = resolve_wind_values(rows, height_m, source_10m="wind_speed_m_s")
    elif variant == "nasa-power":
        values = resolve_wind_values(
            rows,
            height_m,
            source_10m="wind_speed_10m_m_s",
            source_2m="wind_speed_2m_m_s",
            time_field="solar_geometry_time_utc",
        )
    elif variant == "era5":
        values = resolve_wind_values(
            rows,
            height_m,
            source_10m="wind_speed_10m_m_s",
            time_field="solar_geometry_time_utc",
        )
    else:
        raise RunError(f"wind-height dataset variant differs: {variant}")
    return tuple(values)


def project_canonical_workload(
    source: Path,
    output: Path,
    row_map: Path,
    target_id: str,
    *,
    wind_height_m: int = 10,
    wind_values: Sequence[str] | None = None,
) -> RealisticProjection:
    """Project canonical rows into the fixed generated comparison configuration."""

    if target_id not in TARGETS:
        raise RunError(f"unknown canonical target: {target_id}")
    try:
        with source.open(encoding="ascii", newline="") as stream:
            reader = csv.DictReader(stream)
            if tuple(reader.fieldnames or ()) != BASE_HEADER:
                raise RunError("canonical source workload header differs")
            rows = list(reader)
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise RunError("canonical source workload is malformed") from error
    if not rows or any(not row.get("row_id") for row in rows):
        raise RunError("canonical source workload is empty or malformed")
    winds = resolve_wind_values(
        rows, wind_height_m, source_10m="wind_speed_m_s", supplied=wind_values
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    row_map.parent.mkdir(parents=True, exist_ok=True)
    with (
        output.open("w", encoding="ascii", newline="") as target_stream,
        row_map.open("w", encoding="ascii", newline="") as map_stream,
    ):
        target_stream.write(",".join(BASE_HEADER) + "\n")
        map_stream.write("projected_row_id,source_row_id\n")
        for ordinal, (row, wind) in enumerate(zip(rows, winds, strict=True), start=1):
            projected_id = f"wbgt-row-{ordinal:08d}"
            projected = dict(row)
            projected.update(
                {
                    "row_id": projected_id,
                    "wind_speed_m_s": wind,
                    "pressure_hpa": "1010",
                    "direct_fraction": "0.8",
                }
            )
            target_stream.write(",".join(projected[field] for field in BASE_HEADER) + "\n")
            map_stream.write(f"{projected_id},{row['row_id']}\n")
    output.chmod(0o444)
    row_map.chmod(0o444)
    return RealisticProjection(target_id, len(rows), _digest(output), _digest(row_map))


def project_realistic_workload(
    source: Path,
    output: Path,
    row_map: Path,
    target_id: str,
    *,
    wind_height_m: int = 10,
    wind_values: Sequence[str] | None = None,
) -> RealisticProjection:
    """Project a normalized workload through one target's native input boundary."""

    if target_id not in TARGETS:
        raise RunError(f"unknown realistic target: {target_id}")
    with source.open(encoding="ascii", newline="") as stream:
        rows = list(csv.DictReader(stream))
    if not rows or any(not row.get("row_id") for row in rows):
        raise RunError("realistic source workload is empty or malformed")
    winds = resolve_wind_values(
        rows,
        wind_height_m,
        source_10m="wind_speed_10m_m_s",
        source_2m="wind_speed_2m_m_s",
        time_field="solar_geometry_time_utc",
        supplied=wind_values,
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    row_map.parent.mkdir(parents=True, exist_ok=True)
    header = (
        JULIA_HEADER
        if target_id == "heatstress-jl"
        else KWODZICKI_PYWBGT_HEADER
        if target_id == "kwodzicki-pywbgt"
        else BASE_HEADER
    )
    with (
        output.open("w", encoding="ascii", newline="") as target_stream,
        row_map.open("w", encoding="ascii", newline="") as map_stream,
    ):
        target_stream.write(",".join(header) + "\n")
        map_stream.write(
            "projected_row_id,source_row_id,location_id,window_id,interval_start_utc\n"
        )
        for ordinal, (row, wind) in enumerate(zip(rows, winds, strict=True), start=1):
            projected_id = f"wbgt-row-{ordinal:08d}"
            fixed_controls = target_id == "heatstress"
            source_start = datetime.strptime(
                row["interval_start_utc"], "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=UTC)
            supplied_time = (
                source_start + timedelta(hours=1)
                if target_id == "kwodzicki-pywbgt"
                else source_start
                if fixed_controls
                else datetime.strptime(
                    row["solar_geometry_time_utc"], "%Y-%m-%dT%H:%M:%SZ"
                ).replace(tzinfo=UTC)
            )
            fields = [
                projected_id,
                row["air_temperature_c"],
                row["dew_point_c"],
                wind,
                row["ghi_w_m2"],
                supplied_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                row["longitude_deg_east"],
                row["latitude_deg_north"],
                "1010" if fixed_controls else row["pressure_hpa"],
                "0.8" if fixed_controls else row["direct_fraction"],
            ]
            if target_id == "heatstress-jl":
                fields.append(row["normalized_dhi_w_m2"])
            elif target_id == "kwodzicki-pywbgt":
                fields.append(row["interval_start_utc"])
            target_stream.write(",".join(fields) + "\n")
            map_stream.write(
                ",".join(
                    (
                        projected_id,
                        row["row_id"],
                        row["location_id"],
                        row["window_id"],
                        row["interval_start_utc"],
                    )
                )
                + "\n"
            )
    return RealisticProjection(target_id, len(rows), _digest(output), _digest(row_map))


def project_gridded_realistic_workload(
    source: Path,
    output: Path,
    row_map: Path,
    target_id: str,
    *,
    wind_height_m: int = 10,
    wind_values: Sequence[str] | None = None,
) -> RealisticProjection:
    """Project canonical ERA5 gridded rows through target-native input contracts."""

    if target_id not in TARGETS:
        raise RunError(f"unknown realistic target: {target_id}")
    try:
        with source.open(encoding="ascii", newline="") as stream:
            rows = list(csv.DictReader(stream))
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise RunError("gridded realistic source workload is malformed") from error
    required = {
        "row_id",
        "region_id",
        "grid_cell_id",
        "interval_start_utc",
        "interval_end_utc",
        "solar_geometry_time_utc",
        "air_temperature_c",
        "dew_point_c",
        "wind_speed_10m_m_s",
        "ghi_w_m2",
        "longitude_deg_east",
        "latitude_deg_north",
        "pressure_hpa",
        "direct_fraction",
        "normalized_dhi_w_m2",
    }
    if not rows or any(not required <= set(row) for row in rows):
        raise RunError("gridded realistic source workload is empty or malformed")
    winds = resolve_wind_values(
        rows,
        wind_height_m,
        source_10m="wind_speed_10m_m_s",
        time_field="solar_geometry_time_utc",
        supplied=wind_values,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    row_map.parent.mkdir(parents=True, exist_ok=True)
    header = (
        JULIA_HEADER
        if target_id == "heatstress-jl"
        else KWODZICKI_PYWBGT_HEADER
        if target_id == "kwodzicki-pywbgt"
        else BASE_HEADER
    )
    with (
        output.open("w", encoding="ascii", newline="") as target_stream,
        row_map.open("w", encoding="ascii", newline="") as map_stream,
    ):
        target_stream.write(",".join(header) + "\n")
        map_stream.write(
            "projected_row_id,source_row_id,region_id,grid_cell_id,interval_start_utc\n"
        )
        for ordinal, (row, wind) in enumerate(zip(rows, winds, strict=True), start=1):
            projected_id = f"wbgt-row-{ordinal:08d}"
            fixed_controls = target_id == "heatstress"
            supplied_time = (
                row["interval_end_utc"]
                if target_id == "kwodzicki-pywbgt"
                else row["interval_start_utc"]
                if fixed_controls
                else row["solar_geometry_time_utc"]
            )
            fields = [
                projected_id,
                row["air_temperature_c"],
                row["dew_point_c"],
                wind,
                row["ghi_w_m2"],
                supplied_time,
                row["longitude_deg_east"],
                row["latitude_deg_north"],
                "1010" if fixed_controls else row["pressure_hpa"],
                "0.8" if fixed_controls else row["direct_fraction"],
            ]
            if target_id == "heatstress-jl":
                fields.append(row["normalized_dhi_w_m2"])
            elif target_id == "kwodzicki-pywbgt":
                fields.append(row["interval_start_utc"])
            target_stream.write(",".join(fields) + "\n")
            map_stream.write(
                ",".join(
                    (
                        projected_id,
                        row["row_id"],
                        row["region_id"],
                        row["grid_cell_id"],
                        row["interval_start_utc"],
                    )
                )
                + "\n"
            )
    output.chmod(0o444)
    row_map.chmod(0o444)
    return RealisticProjection(target_id, len(rows), _digest(output), _digest(row_map))


def validate_canonical_projection_maps(
    paths: dict[str, Path],
) -> tuple[CanonicalProjectionMapRow, ...]:
    """Require canonical projections to preserve one ordered source identity."""

    if not paths or not set(paths) <= set(TARGETS):
        raise RunError("canonical projection map target set is invalid")
    canonical: tuple[CanonicalProjectionMapRow, ...] | None = None
    for target, path in paths.items():
        try:
            with path.open(encoding="ascii", newline="") as stream:
                reader = csv.DictReader(stream)
                if reader.fieldnames != ["projected_row_id", "source_row_id"]:
                    raise RunError(f"canonical projection map header differs: {target}")
                rows = tuple(CanonicalProjectionMapRow(**row) for row in reader)
        except (OSError, UnicodeDecodeError, csv.Error, TypeError) as error:
            raise RunError(f"canonical projection map is malformed: {target}") from error
        if not rows or len({row.projected_row_id for row in rows}) != len(rows):
            raise RunError(f"canonical projection map identities differ: {target}")
        if canonical is None:
            canonical = rows
        elif rows != canonical:
            raise RunError(f"canonical projection map identities differ: {target}")
    assert canonical is not None
    return canonical


def validate_gridded_projection_maps(paths: dict[str, Path]) -> VerifiedGriddedProjectionMaps:
    """Require gridded projections to preserve one ordered source identity."""

    if not paths or not set(paths) <= set(TARGETS):
        raise RunError("gridded projection map target set is invalid")
    expected_header = [
        "projected_row_id",
        "source_row_id",
        "region_id",
        "grid_cell_id",
        "interval_start_utc",
    ]
    canonical: tuple[GriddedProjectionMapRow, ...] | None = None
    digests: dict[str, str] = {}
    for target, path in paths.items():
        try:
            with path.open(encoding="ascii", newline="") as stream:
                reader = csv.DictReader(stream)
                if reader.fieldnames != expected_header:
                    raise RunError(f"gridded projection map header differs: {target}")
                rows = tuple(GriddedProjectionMapRow(**row) for row in reader)
        except (OSError, UnicodeDecodeError, csv.Error, TypeError) as error:
            raise RunError(f"gridded projection map is malformed: {target}") from error
        if not rows or len({row.projected_row_id for row in rows}) != len(rows):
            raise RunError(f"gridded projection map identities differ: {target}")
        if canonical is None:
            canonical = rows
        elif rows != canonical:
            raise RunError(f"gridded projection map identities differ: {target}")
        digests[target] = _digest(path)
    assert canonical is not None
    return VerifiedGriddedProjectionMaps(canonical, digests)


def validate_projection_maps(paths: dict[str, Path]) -> VerifiedProjectionMaps:
    """Require all target maps to preserve one identical ordered source identity."""

    if not paths or not set(paths) <= set(TARGETS):
        raise RunError("realistic projection map target set is invalid")
    expected_header = [
        "projected_row_id",
        "source_row_id",
        "location_id",
        "window_id",
        "interval_start_utc",
    ]
    canonical: tuple[ProjectionMapRow, ...] | None = None
    digests: dict[str, str] = {}
    for target, path in paths.items():
        try:
            with path.open(encoding="ascii", newline="") as stream:
                reader = csv.DictReader(stream)
                if reader.fieldnames != expected_header:
                    raise RunError(f"projection map header differs: {target}")
                rows = tuple(ProjectionMapRow(**row) for row in reader)
        except (OSError, UnicodeDecodeError, csv.Error, TypeError) as error:
            raise RunError(f"projection map is malformed: {target}") from error
        if not rows:
            raise RunError(f"projection map is empty: {target}")
        projected = [row.projected_row_id for row in rows]
        sources = [row.source_row_id for row in rows]
        if len(set(projected)) != len(rows) or len(set(sources)) != len(rows):
            raise RunError(f"projection map identities are duplicated: {target}")
        if canonical is None:
            canonical = rows
        elif rows != canonical:
            raise RunError(f"projection map identities differ: {target}")
        digests[target] = _digest(path)
    assert canonical is not None
    return VerifiedProjectionMaps(canonical, digests)


def verify_effective_control_projections(
    source: Path,
    inputs: dict[str, Path],
    configurations: dict[str, Path],
    cohorts: dict[str, HarmonizedCohort],
) -> VerifiedEffectiveControls:
    """Verify projected transport realizes each claimed effective source mapping."""

    if set(inputs) != set(TARGETS) or set(configurations) != set(TARGETS):
        raise RunError("effective-control target set differs")
    try:
        with source.open(encoding="ascii", newline="") as stream:
            source_rows = list(csv.DictReader(stream))
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise RunError("effective-control source workload is malformed") from error
    if not source_rows:
        raise RunError("effective-control source workload is empty")
    projected_by_target: dict[str, list[dict[str, str]]] = {}
    configurations_by_target: dict[str, dict[str, object]] = {}
    for target in TARGETS:
        try:
            with inputs[target].open(encoding="ascii", newline="") as stream:
                projected = list(csv.DictReader(stream))
        except (OSError, UnicodeDecodeError, csv.Error) as error:
            raise RunError(f"effective projection is malformed: {target}") from error
        if len(projected) != len(source_rows):
            raise RunError(f"effective projection row count differs: {target}")
        projected_by_target[target] = projected
        configurations_by_target[target] = _load_json_record(
            configurations[target], f"realistic run configuration for {target}"
        )

    controls = {control for cohort in cohorts.values() for control in cohort.controls}
    value_digests: dict[str, str] = {}
    for control in sorted(controls):
        cohort = next(cohort for cohort in cohorts.values() if control in cohort.controls)
        effective = cohort.effective_controls[control]
        if effective["kind"] == "scalar":
            values: object = {"value": effective["value"], "unit": effective["unit"]}
        else:
            source_fields = effective["source_field"]
            fields = [source_fields] if isinstance(source_fields, str) else source_fields
            values = [[row[field] for field in fields] for row in source_rows]
        value_digests[control] = hashlib.sha256(
            canonical_json_bytes(
                {
                    "control": control,
                    "effective": effective,
                    "values": values,
                }
            )
        ).hexdigest()

        for target in cohort.targets:
            projected_rows = projected_by_target[target]
            config = configurations_by_target[target]
            configured_controls = config.get("controls")
            assert isinstance(configured_controls, dict)
            configured = configured_controls[control]
            assert isinstance(configured, dict)
            if configured.get("effective") != effective:
                raise RunError(f"effective control changed: {target}/{control}")
            for source_row, projected in zip(source_rows, projected_rows, strict=True):
                expected: tuple[str, ...]
                actual: tuple[str, ...]
                if control == "air_temperature_c":
                    expected = (source_row["air_temperature_c"],)
                    actual = (projected["air_temperature_c"],)
                elif control == "dew_point_c":
                    expected = (source_row["dew_point_c"],)
                    actual = (projected["dew_point_c"],)
                elif control == "wind_speed_10m_m_s":
                    expected = (source_row["wind_speed_10m_m_s"],)
                    actual = (projected["wind_speed_m_s"],)
                elif control == "solar_radiation_w_m2":
                    expected = (source_row["ghi_w_m2"],)
                    actual = (projected["solar_radiation_w_m2"],)
                elif control == "pressure_hpa":
                    expected = (source_row["pressure_hpa"],)
                    actual = (projected["pressure_hpa"],)
                elif control == "solar_geometry_midpoint":
                    expected = (source_row["solar_geometry_time_utc"],)
                    if target == "kwodzicki-pywbgt":
                        start = datetime.strptime(
                            source_row["interval_start_utc"], "%Y-%m-%dT%H:%M:%SZ"
                        ).replace(tzinfo=UTC)
                        supplied = datetime.strptime(
                            projected["timestamp_utc"], "%Y-%m-%dT%H:%M:%SZ"
                        ).replace(tzinfo=UTC)
                        actual = (
                            (supplied - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        )
                        if (
                            projected["source_interval_start_utc"]
                            != source_row["interval_start_utc"]
                        ):
                            raise RunError("kwodzicki-pywbgt source interval transport differs")
                        if supplied != start + timedelta(hours=1):
                            raise RunError("kwodzicki-pywbgt supplied interval end differs")
                    else:
                        actual = (projected["timestamp_utc"],)
                elif control == "direct_radiation":
                    expected = (
                        Decimal(source_row["direct_horizontal_w_m2"]),
                        Decimal(source_row["normalized_dhi_w_m2"]),
                    )
                    try:
                        projected_ghi = Decimal(projected["solar_radiation_w_m2"])
                        if target == "heatstress-jl":
                            effective_diffuse = Decimal(projected["diffuse_horizontal_w_m2"])
                            effective_direct = max(projected_ghi - effective_diffuse, Decimal(0))
                        else:
                            effective_direct = projected_ghi * Decimal(projected["direct_fraction"])
                            effective_diffuse = projected_ghi - effective_direct
                    except (InvalidOperation, KeyError) as error:
                        raise RunError(
                            f"effective radiation projection is malformed: {target}"
                        ) from error
                    actual = (effective_direct, effective_diffuse)
                else:
                    continue
                if control == "direct_radiation":
                    quantum = Decimal("0.000001")
                    if any(
                        abs(actual_value - expected_value) > quantum
                        for actual_value, expected_value in zip(actual, expected, strict=True)
                    ):
                        raise RunError(f"effective projection differs: {target}/{control}")
                    continue
                if actual != expected:
                    raise RunError(f"effective projection differs: {target}/{control}")
    return VerifiedEffectiveControls(value_digests)


def _load_json_record(path: Path, description: str) -> dict[str, object]:
    try:
        record = json.loads(path.read_text(encoding="ascii"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RunError(f"{description} is malformed") from error
    if not isinstance(record, dict):
        raise RunError(f"{description} is malformed")
    return record


def _validate_effective_control(control: str, effective: object) -> dict[str, object]:
    if not isinstance(effective, dict) or set(effective) not in (
        {"interpretation", "kind", "source_field", "transformation", "unit"},
        {"interpretation", "kind", "transformation", "unit", "value"},
    ):
        raise RunError(f"effective control is malformed: {control}")
    kind = effective.get("kind")
    if kind == "row-varying":
        source = effective.get("source_field")
        if not isinstance(source, (str, list)) or not source:
            raise RunError(f"row-varying control source differs: {control}")
    elif kind == "scalar":
        if not isinstance(effective.get("value"), str):
            raise RunError(f"scalar control value differs: {control}")
    else:
        raise RunError(f"effective control kind differs: {control}")
    if any(
        not isinstance(effective.get(field), str) or not effective[field]
        for field in ("interpretation", "transformation", "unit")
    ):
        raise RunError(f"effective control semantics differ: {control}")
    return effective


def resolve_harmonized_cohorts(
    path: Path, configurations: dict[str, Path]
) -> dict[str, HarmonizedCohort]:
    """Resolve cohorts from equal externally supported effective controls."""

    record = _load_json_record(path, "realistic capability record")
    targets = record.get("targets")
    if (
        record.get("format_version") != 2
        or not isinstance(targets, dict)
        or set(targets) != set(TARGETS)
        or set(configurations) != set(TARGETS)
    ):
        raise RunError("realistic capability target set differs")
    labels = record.get("labels")
    if not isinstance(labels, list) or "passed" not in labels:
        raise RunError("realistic capability labels differ")
    configuration_records: dict[str, dict[str, object]] = {}
    for target, configuration_path in configurations.items():
        configuration = _load_json_record(
            configuration_path, f"realistic run configuration for {target}"
        )
        if (
            configuration.get("format_version") != 2
            or configuration.get("target_id") != target
            or not isinstance(configuration.get("controls"), dict)
        ):
            raise RunError(f"realistic run configuration differs: {target}")
        configuration_records[target] = configuration

    memberships: dict[tuple[str, ...], list[tuple[str, dict[str, object]]]] = {}
    controls = record.get("controls")
    if not isinstance(controls, dict):
        raise RunError("realistic capability controls are malformed")
    for control, capability in controls.items():
        if (
            not isinstance(control, str)
            or not isinstance(capability, dict)
            or capability.get("semantic_id") != control
            or not isinstance(capability.get("statuses"), dict)
            or set(capability["statuses"]) != set(TARGETS)
        ):
            raise RunError(f"capability mapping is malformed: {control}")
        statuses = capability["statuses"]
        if any(status not in labels for status in statuses.values()):
            raise RunError(f"capability status differs: {control}")
        by_effective: dict[bytes, tuple[dict[str, object], list[str]]] = {}
        for target in TARGETS:
            configured_controls = configuration_records[target]["controls"]
            assert isinstance(configured_controls, dict)
            configured = configured_controls.get(control)
            if statuses[target] != "passed":
                if configured is not None:
                    raise RunError(
                        f"non-passed control has an effective configuration: {target}/{control}"
                    )
                continue
            if (
                not isinstance(configured, dict)
                or configured.get("semantic_id") != control
                or configured.get("capability_status") != "passed"
            ):
                raise RunError(f"passed control configuration differs: {target}/{control}")
            effective = _validate_effective_control(control, configured.get("effective"))
            signature = canonical_json_bytes(effective)
            group = by_effective.setdefault(signature, (effective, []))
            group[1].append(target)
        for effective, members_list in by_effective.values():
            members = tuple(members_list)
            if len(members) >= 2:
                memberships.setdefault(members, []).append((control, effective))

    cohorts: dict[str, HarmonizedCohort] = {}
    for members, control_records in sorted(memberships.items(), key=lambda item: item[0]):
        effective_controls = {control: effective for control, effective in sorted(control_records)}
        names = tuple(effective_controls)
        identifier = "+".join(names)
        digest_payload = {"controls": effective_controls, "targets": list(members)}
        cohorts[identifier] = HarmonizedCohort(
            names,
            members,
            hashlib.sha256(canonical_json_bytes(digest_payload)).hexdigest(),
            effective_controls,
        )
    return cohorts
