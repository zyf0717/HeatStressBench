"""Deterministic target-aware WBGT decomposition sweep."""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from heatstressbench.app.data.generator_n.generator import WorkloadRow
from heatstressbench.app.data.generator_n.serialization import (
    ROW_DIGEST_HEADER,
    WORKLOAD_HEADER,
    canonical_row_line,
)
from heatstressbench.app.wbgt.realistic import BASE_HEADER, TARGETS, RealisticProjection
from heatstressbench.errors import BundleError, RunError
from heatstressbench.framework.records import canonical_json_bytes, sha256_file, sha256_hex

V1_SCHEMA_ID = "hsb-wbgt-decomposition-sweep-v1"
V1_RECIPE_ID = "decomposition-sweep-v1"
SCHEMA_ID = "hsb-wbgt-decomposition-sweep-v2"
RECIPE_ID = "decomposition-sweep-v2"
SUPPORTED_SCHEMA_IDS = frozenset({V1_SCHEMA_ID, SCHEMA_ID})
PROFILE_ID = "decomposition-sweep"
WORKLOAD_FILENAME = "workload.csv"
DESIGN_CASES_FILENAME = "design-cases.csv"
DESIGN_FILENAME = "design.json"
ROW_DIGEST_FILENAME = "row-digests.csv"
MANIFEST_FILENAME = "manifest.json"

FACTORS: dict[str, tuple[str, ...]] = {
    "air_temperature_c": ("-80", "-50", "-20", "0", "20", "25", "30", "35", "40", "50", "60", "80"),
    "dew_point_depression_c": (
        "0",
        "0.0001",
        "0.01",
        "1",
        "2",
        "5",
        "10",
        "15",
        "30",
        "60",
        "100",
        "150",
    ),
    "wind_speed_m_s": (
        "0",
        "0.01",
        "0.099",
        "0.1",
        "0.101",
        "0.13",
        "0.5",
        "1",
        "2",
        "5",
        "10",
        "25",
        "50",
        "100",
    ),
    "solar_radiation_w_m2": (
        "0",
        "0.1",
        "1",
        "10",
        "100",
        "200",
        "500",
        "800",
        "1000",
        "1100",
        "1361",
        "1600",
        "2000",
    ),
    "pressure_hpa": (
        "100",
        "300",
        "500",
        "700",
        "800",
        "850",
        "1010",
        "1013.25",
        "1050",
        "1100",
        "1200",
    ),
    "direct_fraction": (
        "0",
        "0.01",
        "0.05",
        "0.5",
        "0.8",
        "0.899",
        "0.9",
        "0.901",
        "0.95",
        "0.99",
        "1",
    ),
    "latitude_deg_north": ("-90", "-66.56", "-45", "-23.44", "0", "23.44", "45", "66.56", "90"),
    "longitude_deg_east": (
        "-180",
        "-179.999",
        "-120",
        "-15",
        "-0.001",
        "0",
        "0.001",
        "15",
        "120",
        "179.999",
        "180",
    ),
    "date": (
        "1950-01-01",
        "2024-02-29",
        "2024-03-20",
        "2024-06-21",
        "2024-09-22",
        "2024-12-21",
        "2049-12-31",
    ),
    "utc_hour": ("0", "1", "5", "6", "8", "12", "15", "16", "18", "19", "23"),
}

ANCHORS: dict[str, dict[str, str]] = {
    "mild-daytime": {
        "air_temperature_c": "25",
        "dew_point_depression_c": "10",
        "wind_speed_m_s": "1",
        "solar_radiation_w_m2": "500",
        "pressure_hpa": "1010",
        "direct_fraction": "0.8",
        "latitude_deg_north": "0",
        "longitude_deg_east": "0",
        "date": "2024-03-20",
        "utc_hour": "12",
    },
    "hot-humid": {
        "air_temperature_c": "40",
        "dew_point_depression_c": "2",
        "wind_speed_m_s": "0.5",
        "solar_radiation_w_m2": "1000",
        "pressure_hpa": "1010",
        "direct_fraction": "0.8",
        "latitude_deg_north": "23.44",
        "longitude_deg_east": "0",
        "date": "2024-06-21",
        "utc_hour": "12",
    },
    "hot-dry": {
        "air_temperature_c": "50",
        "dew_point_depression_c": "30",
        "wind_speed_m_s": "5",
        "solar_radiation_w_m2": "1000",
        "pressure_hpa": "850",
        "direct_fraction": "0.9",
        "latitude_deg_north": "23.44",
        "longitude_deg_east": "0",
        "date": "2024-06-21",
        "utc_hour": "15",
    },
    "cold-windy": {
        "air_temperature_c": "-20",
        "dew_point_depression_c": "5",
        "wind_speed_m_s": "10",
        "solar_radiation_w_m2": "100",
        "pressure_hpa": "1010",
        "direct_fraction": "0.5",
        "latitude_deg_north": "66.56",
        "longitude_deg_east": "0",
        "date": "2024-12-21",
        "utc_hour": "12",
    },
    "hot-night": {
        "air_temperature_c": "35",
        "dew_point_depression_c": "2",
        "wind_speed_m_s": "0.5",
        "solar_radiation_w_m2": "0",
        "pressure_hpa": "1010",
        "direct_fraction": "0",
        "latitude_deg_north": "23.44",
        "longitude_deg_east": "0",
        "date": "2024-06-21",
        "utc_hour": "0",
    },
}

BOUNDARY_LEVELS = {
    "dew_point_depression_c": {"0", "0.0001", "0.01"},
    "wind_speed_m_s": {"0", "0.01", "0.099", "0.1", "0.101", "0.13"},
    "solar_radiation_w_m2": {"0", "0.1", "1", "10"},
    "direct_fraction": {"0", "0.899", "0.9", "0.901", "0.99", "1"},
    "latitude_deg_north": {"-90", "90"},
    "longitude_deg_east": {"-180", "-179.999", "-0.001", "0", "0.001", "179.999", "180"},
    "date": {"1950-01-01", "2024-02-29", "2049-12-31"},
    "utc_hour": {"0", "1", "23"},
}

PHYSICAL_STRESS_LEVELS = {
    "air_temperature_c": {"-80", "-50", "60", "80"},
    "dew_point_depression_c": {"60", "100", "150"},
    "wind_speed_m_s": {"25", "50", "100"},
    "solar_radiation_w_m2": {"1361", "1600", "2000"},
    "pressure_hpa": {"100", "300", "500", "1200"},
    "latitude_deg_north": {"-66.56", "66.56"},
}

TARGET_POLICIES: dict[str, dict[str, dict[str, str]]] = {
    "heatstress": {
        "pressure_hpa": {"policy": "fixed", "value": "1010"},
        "direct_fraction": {"policy": "fixed", "value": "0.8"},
    },
    "heatstress-r": {
        "pressure_hpa": {"policy": "swept"},
        "direct_fraction": {"policy": "swept"},
    },
    "heatstress-jl": {
        "pressure_hpa": {"policy": "swept"},
        "direct_fraction": {"policy": "derived", "value": "0.8"},
    },
    "liljegren-c": {
        "pressure_hpa": {"policy": "swept"},
        "direct_fraction": {"policy": "derived", "value": "0.8"},
    },
    "meteor": {
        "pressure_hpa": {"policy": "fixed", "value": "1010"},
        "direct_fraction": {"policy": "fixed", "value": "0.8"},
    },
    "thermofeel": {
        "pressure_hpa": {"policy": "swept"},
        "direct_fraction": {"policy": "transformed"},
    },
    "pywbgt": {
        "pressure_hpa": {"policy": "swept"},
        "direct_fraction": {"policy": "derived", "value": "0.8"},
    },
}

V1_CASE_HEADER = (
    "case_id",
    "row_id",
    "anchor_id",
    "kind",
    "factor_a",
    "level_a",
    "tier_a",
    "factor_b",
    "level_b",
    "tier_b",
    "baseline_row_id",
    "factor_a_row_id",
    "factor_b_row_id",
)
CASE_HEADER = (*V1_CASE_HEADER, "outcome_scope", "mechanism", "boundary_id")

INTERACTION_REGISTRY: tuple[tuple[str, str, str, str], ...] = (
    ("air_temperature_c", "dew_point_depression_c", "shared", "humidity-vapour-pressure"),
    ("air_temperature_c", "wind_speed_m_s", "tg", "wind-processing"),
    ("air_temperature_c", "pressure_hpa", "tnwb", "pressure"),
    ("dew_point_depression_c", "wind_speed_m_s", "tnwb", "humidity-vapour-pressure"),
    ("dew_point_depression_c", "pressure_hpa", "tnwb", "pressure"),
    ("wind_speed_m_s", "solar_radiation_w_m2", "shared", "shortwave"),
    ("solar_radiation_w_m2", "direct_fraction", "tg", "radiation-partition"),
    ("solar_radiation_w_m2", "latitude_deg_north", "shared", "solar-geometry"),
    ("solar_radiation_w_m2", "longitude_deg_east", "shared", "solar-geometry"),
    ("solar_radiation_w_m2", "date", "shared", "solar-geometry"),
    ("solar_radiation_w_m2", "utc_hour", "shared", "solar-geometry"),
    ("direct_fraction", "latitude_deg_north", "tg", "radiation-partition"),
    ("direct_fraction", "longitude_deg_east", "tg", "radiation-partition"),
    ("direct_fraction", "date", "tg", "radiation-partition"),
    ("direct_fraction", "utc_hour", "tg", "radiation-partition"),
)

FACTOR_PATHWAYS: dict[str, tuple[str, str]] = {
    "air_temperature_c": ("shared", "humidity-vapour-pressure"),
    "dew_point_depression_c": ("shared", "humidity-vapour-pressure"),
    "wind_speed_m_s": ("shared", "wind-processing"),
    "solar_radiation_w_m2": ("shared", "shortwave"),
    "pressure_hpa": ("shared", "pressure"),
    "direct_fraction": ("tg", "radiation-partition"),
    "latitude_deg_north": ("shared", "solar-geometry"),
    "longitude_deg_east": ("shared", "solar-geometry"),
    "date": ("shared", "solar-geometry"),
    "utc_hour": ("shared", "solar-geometry"),
}


@dataclass(frozen=True, slots=True)
class DecompositionBundle:
    root: Path
    row_count: int
    case_count: int
    omitted_cases: int
    manifest_sha256: str
    schema_id: str
    recipe_id: str


def _tier(factor: str, level: str) -> str:
    if level in BOUNDARY_LEVELS.get(factor, set()):
        return "implementation-boundary"
    if level in PHYSICAL_STRESS_LEVELS.get(factor, set()):
        return "physical-stress"
    return "reference"


def _valid(values: dict[str, str]) -> bool:
    air = Decimal(values["air_temperature_c"])
    dew = air - Decimal(values["dew_point_depression_c"])
    if dew <= Decimal("-273.15") or dew > air:
        return False
    radiation = Decimal(values["solar_radiation_w_m2"])
    direct = Decimal(values["direct_fraction"])
    return radiation >= 0 and 0 <= direct <= 1 and (radiation != 0 or direct == 0)


def _scaled(value: str, scale: int) -> int:
    return int(Decimal(value) * scale)


def _row(values: dict[str, str], row_id: str) -> WorkloadRow:
    air = _scaled(values["air_temperature_c"], 1_000_000)
    depression = _scaled(values["dew_point_depression_c"], 1_000_000)
    instant = datetime.combine(
        date.fromisoformat(values["date"]),
        datetime.min.time(),
        tzinfo=UTC,
    ).replace(hour=int(values["utc_hour"]))
    return WorkloadRow(
        row_id=row_id,
        air_temperature_micro_c=air,
        dew_point_micro_c=air - depression,
        wind_speed_micro_m_s=_scaled(values["wind_speed_m_s"], 1_000_000),
        solar_radiation_micro_w_m2=_scaled(values["solar_radiation_w_m2"], 1_000_000),
        timestamp_utc=instant,
        longitude_micro_deg_east=_scaled(values["longitude_deg_east"], 1_000_000),
        latitude_micro_deg_north=_scaled(values["latitude_deg_north"], 1_000_000),
        pressure_micro_hpa=_scaled(values["pressure_hpa"], 1_000_000),
        direct_fraction_nano=_scaled(values["direct_fraction"], 1_000_000_000),
    )


def _key(values: dict[str, str]) -> tuple[str, ...]:
    return tuple(values[factor] for factor in FACTORS)


def _design_v1() -> tuple[tuple[WorkloadRow, ...], tuple[tuple[str, ...], ...], int]:
    rows: list[WorkloadRow] = []
    cases: list[tuple[str, ...]] = []
    row_ids: dict[tuple[str, ...], str] = {}
    omitted = 0

    def row_id(values: dict[str, str]) -> str:
        identity = _key(values)
        if identity not in row_ids:
            identifier = f"wbgt-row-{len(rows) + 1:08d}"
            row_ids[identity] = identifier
            rows.append(_row(values, identifier))
        return row_ids[identity]

    def add_case(
        anchor: str,
        kind: str,
        values: dict[str, str],
        factor_a: str = "",
        level_a: str = "",
        factor_b: str = "",
        level_b: str = "",
        baseline: str = "",
        single_a: str = "",
        single_b: str = "",
    ) -> None:
        identifier = f"case-{len(cases) + 1:08d}"
        cases.append(
            (
                identifier,
                row_id(values),
                anchor,
                kind,
                factor_a,
                level_a,
                _tier(factor_a, level_a) if factor_a else "",
                factor_b,
                level_b,
                _tier(factor_b, level_b) if factor_b else "",
                baseline,
                single_a,
                single_b,
            )
        )

    for anchor_id, anchor in ANCHORS.items():
        baseline_id = row_id(anchor)
        add_case(anchor_id, "baseline", anchor, baseline=baseline_id)
        singles: dict[tuple[str, str], str] = {}
        for factor, levels in FACTORS.items():
            for level in levels:
                if level == anchor[factor]:
                    continue
                values = {**anchor, factor: level}
                if not _valid(values):
                    omitted += 1
                    continue
                single_id = row_id(values)
                singles[factor, level] = single_id
                add_case(
                    anchor_id,
                    "main",
                    values,
                    factor,
                    level,
                    baseline=baseline_id,
                    single_a=single_id,
                )
        names = tuple(FACTORS)
        for left_index, left in enumerate(names):
            for right in names[left_index + 1 :]:
                for left_level in FACTORS[left]:
                    if left_level == anchor[left]:
                        continue
                    for right_level in FACTORS[right]:
                        if right_level == anchor[right]:
                            continue
                        values = {**anchor, left: left_level, right: right_level}
                        if not _valid(values):
                            omitted += 1
                            continue
                        add_case(
                            anchor_id,
                            "interaction",
                            values,
                            left,
                            left_level,
                            right,
                            right_level,
                            baseline_id,
                            singles.get((left, left_level), ""),
                            singles.get((right, right_level), ""),
                        )
    return tuple(rows), tuple(cases), omitted


def _case_bytes(cases: tuple[tuple[str, ...], ...], header: tuple[str, ...]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(cases)
    return stream.getvalue().encode("ascii")


def _artifacts_v1() -> tuple[dict[str, bytes], dict[str, int]]:
    rows, cases, omitted = _design_v1()
    workload = WORKLOAD_HEADER + b"".join(canonical_row_line(row) for row in rows)
    digests = ROW_DIGEST_HEADER + b"".join(
        f"{row.row_id},{sha256_hex(canonical_row_line(row))}\n".encode("ascii") for row in rows
    )
    design = {
        "anchors": ANCHORS,
        "case_count": len(cases),
        "factors": {
            factor: [{"tier": _tier(factor, level), "value": level} for level in levels]
            for factor, levels in FACTORS.items()
        },
        "format_version": 1,
        "omitted_invalid_cases": omitted,
        "recipe_id": V1_RECIPE_ID,
        "row_count": len(rows),
        "target_policies": TARGET_POLICIES,
    }
    return {
        WORKLOAD_FILENAME: workload,
        DESIGN_CASES_FILENAME: _case_bytes(cases, V1_CASE_HEADER),
        DESIGN_FILENAME: canonical_json_bytes(design),
        ROW_DIGEST_FILENAME: digests,
    }, {"cases": len(cases), "omitted": omitted, "rows": len(rows)}


def _boundary_specs() -> tuple[dict[str, object], ...]:
    specs: list[dict[str, object]] = []

    def add(
        boundary_id: str,
        updates: dict[str, str],
        factor: str,
        scope: str,
        mechanism: str,
        anchor: str = "mild-daytime",
    ) -> None:
        specs.append(
            {
                "anchor": anchor,
                "boundary_id": boundary_id,
                "factor": factor,
                "mechanism": mechanism,
                "outcome_scope": scope,
                "updates": updates,
            }
        )

    for value in ("0.099", "0.1", "0.101", "0.129", "0.13", "0.131"):
        add(
            f"wind-floor-{value}",
            {"wind_speed_m_s": value},
            "wind_speed_m_s",
            "shared",
            "wind-processing",
        )
    for value in ("0.899", "0.9", "0.901"):
        add(
            f"direct-clamp-{value}",
            {"direct_fraction": value},
            "direct_fraction",
            "tg",
            "radiation-partition",
        )
    for value in ("9.999", "10", "10.001", "14.999", "15", "15.001", "899.999", "900", "900.001"):
        add(
            f"legacy-radiation-{value}",
            {"solar_radiation_w_m2": value},
            "solar_radiation_w_m2",
            "shared",
            "shortwave",
        )
    zenith_degrees = (
        ("1.57", "89.9543738355"),
        ("1.54", "88.2355009252"),
        ("1.52", "87.089584491"),
    )
    for radians, centre in zenith_degrees:
        for suffix, latitude in (
            ("below", str(Decimal(centre) - Decimal("0.001"))),
            ("at", centre),
            ("above", str(Decimal(centre) + Decimal("0.001"))),
        ):
            add(
                f"legacy-zenith-{radians}-{suffix}",
                {
                    "latitude_deg_north": latitude,
                    "longitude_deg_east": "0",
                    "date": "2024-03-20",
                    "utc_hour": "12",
                },
                "latitude_deg_north",
                "shared",
                "solar-geometry",
            )
    for longitude in ("-0.001", "0", "0.001"):
        add(
            f"solar-horizon-longitude-{longitude}",
            {
                "latitude_deg_north": "0",
                "longitude_deg_east": longitude,
                "date": "2024-03-20",
                "utc_hour": "6",
            },
            "longitude_deg_east",
            "shared",
            "solar-geometry",
        )
    for longitude in ("-180", "-179.999", "179.999", "180"):
        add(
            f"longitude-seam-{longitude}",
            {"longitude_deg_east": longitude},
            "longitude_deg_east",
            "shared",
            "solar-geometry",
        )
    for value in ("1950-01-01", "2024-02-29", "2049-12-31"):
        add(f"date-seam-{value}", {"date": value}, "date", "shared", "solar-geometry")
    add(
        "time-seam-before",
        {"date": "2024-03-20", "utc_hour": "23"},
        "utc_hour",
        "shared",
        "solar-geometry",
    )
    add(
        "time-seam-after",
        {"date": "2024-03-21", "utc_hour": "0"},
        "utc_hour",
        "shared",
        "solar-geometry",
    )
    pressure_states = (
        ("60", "0", "225", "0.099"),
        ("60", "0.0001", "225", "0.101"),
        ("60", "0", "300", "0.129"),
        ("60", "0.0001", "300", "0.131"),
        ("80", "0", "500", "0.099"),
        ("80", "0.0001", "500", "0.101"),
        ("80", "0", "700", "0.129"),
        ("80", "0.0001", "700", "0.131"),
    )
    for ordinal, (air, depression, pressure, wind) in enumerate(pressure_states, 1):
        add(
            f"pressure-pole-{ordinal:02d}",
            {
                "air_temperature_c": air,
                "dew_point_depression_c": depression,
                "pressure_hpa": pressure,
                "solar_radiation_w_m2": "1000",
                "wind_speed_m_s": wind,
            },
            "pressure_hpa",
            "tnwb",
            "solver-domain",
            anchor="hot-humid",
        )
    return tuple(specs)


def _design_v2() -> tuple[tuple[WorkloadRow, ...], tuple[tuple[str, ...], ...], int]:
    rows: list[WorkloadRow] = []
    cases: list[tuple[str, ...]] = []
    row_ids: dict[tuple[str, ...], str] = {}
    omitted = 0

    def row_id(values: dict[str, str]) -> str:
        identity = _key(values)
        if identity not in row_ids:
            identifier = f"wbgt-row-{len(rows) + 1:08d}"
            row_ids[identity] = identifier
            rows.append(_row(values, identifier))
        return row_ids[identity]

    def add_case(
        anchor: str,
        kind: str,
        values: dict[str, str],
        factor_a: str = "",
        level_a: str = "",
        factor_b: str = "",
        level_b: str = "",
        baseline: str = "",
        single_a: str = "",
        single_b: str = "",
        outcome_scope: str = "shared",
        mechanism: str = "reference",
        boundary_id: str = "",
    ) -> None:
        cases.append(
            (
                f"case-{len(cases) + 1:08d}",
                row_id(values),
                anchor,
                kind,
                factor_a,
                level_a,
                _tier(factor_a, level_a) if factor_a else "",
                factor_b,
                level_b,
                _tier(factor_b, level_b) if factor_b else "",
                baseline,
                single_a,
                single_b,
                outcome_scope,
                mechanism,
                boundary_id,
            )
        )

    for anchor_id, anchor in ANCHORS.items():
        baseline_id = row_id(anchor)
        add_case(anchor_id, "baseline", anchor, baseline=baseline_id)
        singles: dict[tuple[str, str], str] = {}
        for factor, levels in FACTORS.items():
            scope, mechanism = FACTOR_PATHWAYS[factor]
            for level in levels:
                if level == anchor[factor]:
                    continue
                values = {**anchor, factor: level}
                if not _valid(values):
                    omitted += 1
                    continue
                single_id = row_id(values)
                singles[factor, level] = single_id
                add_case(
                    anchor_id,
                    "main",
                    values,
                    factor,
                    level,
                    baseline=baseline_id,
                    single_a=single_id,
                    outcome_scope=scope,
                    mechanism=mechanism,
                )
        for left, right, scope, mechanism in INTERACTION_REGISTRY:
            for left_level in FACTORS[left]:
                if left_level == anchor[left]:
                    continue
                for right_level in FACTORS[right]:
                    if right_level == anchor[right]:
                        continue
                    values = {**anchor, left: left_level, right: right_level}
                    if not _valid(values):
                        omitted += 1
                        continue
                    add_case(
                        anchor_id,
                        "interaction",
                        values,
                        left,
                        left_level,
                        right,
                        right_level,
                        baseline_id,
                        singles.get((left, left_level), ""),
                        singles.get((right, right_level), ""),
                        scope,
                        mechanism,
                    )

    for spec in _boundary_specs():
        anchor_id = str(spec["anchor"])
        anchor = ANCHORS[anchor_id]
        updates = spec["updates"]
        assert isinstance(updates, dict)
        values = {**anchor, **{str(key): str(value) for key, value in updates.items()}}
        if not _valid(values):
            raise AssertionError(f"invalid declared boundary case: {spec['boundary_id']}")
        factor = str(spec["factor"])
        add_case(
            anchor_id,
            "boundary",
            values,
            factor,
            values[factor],
            baseline=row_id(anchor),
            outcome_scope=str(spec["outcome_scope"]),
            mechanism=str(spec["mechanism"]),
            boundary_id=str(spec["boundary_id"]),
        )
    return tuple(rows), tuple(cases), omitted


def _artifacts_v2() -> tuple[dict[str, bytes], dict[str, int]]:
    rows, cases, omitted = _design_v2()
    workload = WORKLOAD_HEADER + b"".join(canonical_row_line(row) for row in rows)
    digests = ROW_DIGEST_HEADER + b"".join(
        f"{row.row_id},{sha256_hex(canonical_row_line(row))}\n".encode("ascii") for row in rows
    )
    design = {
        "anchors": ANCHORS,
        "boundary_cases": [str(record["boundary_id"]) for record in _boundary_specs()],
        "case_count": len(cases),
        "factors": {
            factor: [{"tier": _tier(factor, level), "value": level} for level in levels]
            for factor, levels in FACTORS.items()
        },
        "format_version": 2,
        "interaction_registry": [
            {
                "factor_a": left,
                "factor_b": right,
                "mechanism": mechanism,
                "outcome_scope": scope,
            }
            for left, right, scope, mechanism in INTERACTION_REGISTRY
        ],
        "omitted_invalid_cases": omitted,
        "recipe_id": RECIPE_ID,
        "row_count": len(rows),
        "target_policies": TARGET_POLICIES,
    }
    return {
        WORKLOAD_FILENAME: workload,
        DESIGN_CASES_FILENAME: _case_bytes(cases, CASE_HEADER),
        DESIGN_FILENAME: canonical_json_bytes(design),
        ROW_DIGEST_FILENAME: digests,
    }, {"cases": len(cases), "omitted": omitted, "rows": len(rows)}


def generate_decomposition_bundle(output: Path, *, version: int = 2) -> DecompositionBundle:
    if output.exists() or output.is_symlink():
        raise BundleError(f"output already exists: {output}")
    if version == 1:
        artifacts, counts = _artifacts_v1()
        schema_id = V1_SCHEMA_ID
        recipe_id = V1_RECIPE_ID
    elif version == 2:
        artifacts, counts = _artifacts_v2()
        schema_id = SCHEMA_ID
        recipe_id = RECIPE_ID
    else:
        raise BundleError(f"decomposition design version is unsupported: {version}")
    manifest = {
        "artifacts": {name: sha256_hex(content) for name, content in sorted(artifacts.items())},
        "classification": "generated",
        "counts": counts,
        "format_version": 1,
        "profile": PROFILE_ID,
        "recipe": recipe_id,
        "schema_id": schema_id,
    }
    output.mkdir(parents=True)
    for name, content in artifacts.items():
        (output / name).write_bytes(content)
    manifest_bytes = canonical_json_bytes(manifest)
    (output / MANIFEST_FILENAME).write_bytes(manifest_bytes)
    return DecompositionBundle(
        output.resolve(),
        counts["rows"],
        counts["cases"],
        counts["omitted"],
        sha256_hex(manifest_bytes),
        schema_id,
        recipe_id,
    )


def verify_decomposition_bundle(root: Path) -> DecompositionBundle:
    root = root.resolve()
    try:
        manifest_bytes = (root / MANIFEST_FILENAME).read_bytes()
        manifest = json.loads(manifest_bytes)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError(f"decomposition bundle is invalid: {root}") from error
    schema_id = manifest.get("schema_id")
    recipe_id = manifest.get("recipe")
    if schema_id == V1_SCHEMA_ID and recipe_id == V1_RECIPE_ID:
        artifacts, counts = _artifacts_v1()
    elif schema_id == SCHEMA_ID and recipe_id == RECIPE_ID:
        artifacts, counts = _artifacts_v2()
    else:
        raise BundleError("decomposition bundle identity is unsupported")
    expected = {
        "artifacts": {name: sha256_hex(content) for name, content in sorted(artifacts.items())},
        "classification": "generated",
        "counts": counts,
        "format_version": 1,
        "profile": PROFILE_ID,
        "recipe": recipe_id,
        "schema_id": schema_id,
    }
    if any(
        manifest.get(key) != value for key, value in expected.items()
    ) or manifest_bytes != canonical_json_bytes(manifest):
        raise BundleError("decomposition bundle manifest differs")
    if {path.name for path in root.iterdir()} != {*artifacts, MANIFEST_FILENAME}:
        raise BundleError("decomposition bundle file inventory differs")
    for name, content in artifacts.items():
        try:
            if (root / name).read_bytes() != content:
                raise BundleError(f"decomposition bundle artifact differs: {name}")
        except OSError as error:
            raise BundleError(f"decomposition bundle artifact is unavailable: {name}") from error
    return DecompositionBundle(
        root,
        counts["rows"],
        counts["cases"],
        counts["omitted"],
        sha256_hex(manifest_bytes),
        str(schema_id),
        str(recipe_id),
    )


def project_decomposition_workload(
    source: Path, output: Path, row_map: Path, target_id: str
) -> RealisticProjection:
    """Project the complete decomposition design for one target."""

    if target_id not in TARGETS:
        raise RunError(f"unknown decomposition target: {target_id}")
    try:
        with source.open(encoding="ascii", newline="") as stream:
            reader = csv.DictReader(stream)
            if tuple(reader.fieldnames or ()) != BASE_HEADER:
                raise RunError("decomposition workload header differs")
            rows = list(reader)
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise RunError("decomposition workload is malformed") from error
    if not rows or any(not row.get("row_id") for row in rows):
        raise RunError("decomposition workload is empty or malformed")

    output.parent.mkdir(parents=True, exist_ok=True)
    row_map.parent.mkdir(parents=True, exist_ok=True)
    policies = TARGET_POLICIES[target_id]
    with (
        output.open("w", encoding="ascii", newline="") as target_stream,
        row_map.open("w", encoding="ascii", newline="") as map_stream,
    ):
        writer = csv.DictWriter(target_stream, fieldnames=BASE_HEADER, lineterminator="\n")
        writer.writeheader()
        map_stream.write("projected_row_id,source_row_id\n")
        for row in rows:
            projected = dict(row)
            for factor in ("pressure_hpa", "direct_fraction"):
                policy = policies[factor]
                if policy["policy"] in {"fixed", "derived"}:
                    projected[factor] = policy["value"]
            writer.writerow(projected)
            map_stream.write(f"{row['row_id']},{row['row_id']}\n")
    return RealisticProjection(
        target_id,
        len(rows),
        sha256_file(output),
        sha256_file(row_map),
    )
