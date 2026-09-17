# SPDX-License-Identifier: Apache-2.0
"""Strict, crash-isolating adapter for Kong-Huber PyWBGT v1.0.0."""

from __future__ import annotations

import csv
import math
import os
import re
import sys
from pathlib import Path

import numpy as np
from runner import fail

TARGET_ID = "kong-huber-pywbgt"

HEADER = [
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
]
NUMERIC_FIELDS = [name for name in HEADER[1:] if name != "timestamp_utc"]
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:00Z\Z")
TARGET_COMMIT = "b40942b66184e20efbcdc267d672aed009390956"
TARGET_VERSION = "1.0.0"
MAX_BLOCK_ROWS = 262_144
THREAD_ENVIRONMENT = {
    "MKL_NUM_THREADS": "1",
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
}
EVIDENCE_COUNT = 9


def load(path: Path):
    try:
        content = path.read_bytes()
    except OSError as error:
        fail("cannot read input: " + str(error))
    if b"\r" in content or not content.endswith(b"\n"):
        fail("input must use LF and end with LF")
    try:
        reader = csv.DictReader(content.decode("ascii").splitlines())
        if reader.fieldnames != HEADER:
            fail("input header differs")
        records = list(reader)
    except (UnicodeDecodeError, csv.Error):
        fail("input CSV is malformed")
    if not records or len({row["row_id"] for row in records}) != len(records):
        fail("input is empty or row identities differ")

    values = {name: [] for name in NUMERIC_FIELDS}
    timestamps = []
    try:
        for ordinal, row in enumerate(records, 1):
            if None in row or any(row.get(name) is None for name in HEADER):
                fail(f"row {ordinal} width differs")
            if TIMESTAMP.fullmatch(row["timestamp_utc"]) is None:
                fail(f"row {ordinal} timestamp violates UTC-second policy")
            instant = np.datetime64(row["timestamp_utc"][:-1], "s")
            if np.isnat(instant):
                fail(f"row {ordinal} timestamp is invalid")
            timestamps.append(instant)
            for name in NUMERIC_FIELDS:
                values[name].append(float(row[name]))
    except (ValueError, OverflowError):
        fail("input contains a malformed value")
    return (
        [row["row_id"] for row in records],
        {name: np.asarray(column, dtype=np.float64) for name, column in values.items()},
        np.asarray(timestamps, dtype="datetime64[s]"),
    )


def _valid_rows(arrays: dict[str, np.ndarray]) -> np.ndarray:
    finite = np.ones(arrays[NUMERIC_FIELDS[0]].shape, dtype=bool)
    for name in NUMERIC_FIELDS:
        finite &= np.isfinite(arrays[name])
    return (
        finite
        & (arrays["dew_point_c"] <= arrays["air_temperature_c"])
        & (arrays["wind_speed_m_s"] >= 0.0)
        & (arrays["solar_radiation_w_m2"] >= 0.0)
        & (arrays["longitude_deg_east"] >= -180.0)
        & (arrays["longitude_deg_east"] <= 180.0)
        & (arrays["latitude_deg_north"] >= -90.0)
        & (arrays["latitude_deg_north"] <= 90.0)
        & (arrays["pressure_hpa"] > 0.0)
        & (arrays["direct_fraction"] >= 0.0)
        & (arrays["direct_fraction"] <= 1.0)
    )


def bolton_relative_humidity(air_c: np.ndarray, dew_c: np.ndarray) -> np.ndarray:
    numerator = np.exp(17.67 * dew_c / (dew_c + 243.5))
    denominator = np.exp(17.67 * air_c / (air_c + 243.5))
    return np.clip(100.0 * numerator / denominator, 0.0, 100.0)


def _cube(values: np.ndarray, partition_axis: str) -> np.ndarray:
    shape = (-1, 1, 1) if partition_axis == "location" else (1, 1, -1)
    return np.ascontiguousarray(values, dtype=np.float64).reshape(shape)


def _effective_wind(wind: np.ndarray, cosine: np.ndarray, solar: np.ndarray) -> np.ndarray:
    stability = np.zeros(wind.shape, dtype=np.int64)
    daylight = cosine > 0.0
    radiation_class = np.select(
        [solar >= 925.0, solar >= 675.0, solar >= 175.0], [0, 1, 2], default=3
    )
    wind_class_day = np.select(
        [wind >= 6.0, wind >= 5.0, wind >= 3.0, wind >= 2.0],
        [4, 3, 2, 1],
        default=0,
    )
    wind_class_night = np.select([wind >= 2.5, wind >= 2.0], [2, 1], default=0)
    table = np.asarray(
        [
            [1, 1, 2, 4, 0, 5, 6, 0],
            [1, 2, 3, 4, 0, 5, 6, 0],
            [2, 2, 3, 4, 0, 4, 4, 0],
            [3, 3, 4, 4, 0, 0, 0, 0],
            [3, 4, 4, 4, 0, 0, 0, 0],
            [0, 0, 0, 0, 0, 0, 0, 0],
        ],
        dtype=np.int64,
    )
    stability[daylight] = table[wind_class_day[daylight], radiation_class[daylight]]
    stability[~daylight] = table[wind_class_night[~daylight], 5]
    exponents = np.asarray([0.15, 0.15, 0.20, 0.25, 0.30, 0.30])
    return np.maximum(wind * np.power(0.2, exponents[stability - 1]), 0.13)


def _saturation_pressure_pa(temperature_k: np.ndarray, pressure_pa: np.ndarray) -> np.ndarray:
    water = 611.21 * np.exp(17.502 * (temperature_k - 273.15) / (temperature_k - 32.18))
    water *= 1.0007 + 3.46e-6 * pressure_pa / 100.0
    ice = 611.15 * np.exp(22.452 * (temperature_k - 273.15) / (temperature_k - 0.6))
    ice *= 1.0003 + 4.18e-6 * pressure_pa / 100.0
    return np.where(temperature_k > 273.15, water, ice)


def _calculate_block(
    arrays: dict[str, np.ndarray],
    timestamps: np.ndarray,
    indices: np.ndarray,
    partition_axis: str,
    include_components: bool,
    include_evidence: bool = True,
):
    import coszenith
    import WBGT

    air_c = arrays["air_temperature_c"][indices]
    dew_c = arrays["dew_point_c"][indices]
    wind = arrays["wind_speed_m_s"][indices]
    solar_1d = arrays["solar_radiation_w_m2"][indices]
    pressure_hpa = arrays["pressure_hpa"][indices]
    if partition_axis == "location":
        dates = timestamps[indices]
        latitude_radians = np.ascontiguousarray(
            [[math.radians(float(arrays["latitude_deg_north"][indices[0]]))]],
            dtype=np.float64,
        )
        longitude_radians = np.ascontiguousarray(
            [[math.radians(float(arrays["longitude_deg_east"][indices[0]]))]],
            dtype=np.float64,
        )
    else:
        dates = timestamps[indices[:1]]
        latitude_radians = np.ascontiguousarray(
            np.radians(arrays["latitude_deg_north"][indices]).reshape((1, -1)),
            dtype=np.float64,
        )
        longitude_radians = np.ascontiguousarray(
            np.radians(arrays["longitude_deg_east"][indices]).reshape((1, -1)),
            dtype=np.float64,
        )
    raw_cosza = np.ascontiguousarray(
        coszenith.cosza(dates, latitude_radians, longitude_radians, 1.0), dtype=np.float64
    )
    raw_coszda = np.ascontiguousarray(
        coszenith.coszda(dates, latitude_radians, longitude_radians, 1.0), dtype=np.float64
    )
    solver_cosine = np.ascontiguousarray(np.where(raw_coszda <= 0.0, -0.5, raw_coszda))
    air_k = _cube(air_c + 273.15, partition_axis)
    humidity = _cube(bolton_relative_humidity(air_c, dew_c), partition_axis)
    pressure_pa = _cube(pressure_hpa * 100.0, partition_axis)
    wind_cube = _cube(wind, partition_axis)
    solar = _cube(solar_1d, partition_axis)
    direct_fraction = np.ascontiguousarray(
        WBGT.fdir(raw_cosza, solver_cosine, solar, dates), dtype=np.float64
    )
    arguments = (
        air_k,
        humidity,
        pressure_pa,
        wind_cube,
        solar,
        direct_fraction,
        solver_cosine,
        False,
    )
    if not include_components:
        direct_k = np.asarray(WBGT.WBGT_Liljegren(*arguments), dtype=np.float64).reshape(-1)
        return (direct_k - 273.15,)
    globe_k = np.asarray(WBGT.Tg_Liljegren(*arguments), dtype=np.float64).reshape(-1)
    wet_k = np.asarray(WBGT.Tnwb_Liljegren(*arguments), dtype=np.float64).reshape(-1)
    composed_k = 0.7 * wet_k + 0.2 * globe_k + 0.1 * air_k.reshape(-1)
    components = (composed_k - 273.15, globe_k - 273.15, wet_k - 273.15)
    if not include_evidence:
        return components

    humidity_1d = humidity.reshape(-1)
    pressure_pa_1d = pressure_pa.reshape(-1)
    air_vapour_pressure_hpa = (
        humidity_1d / 100.0 * _saturation_pressure_pa(air_k.reshape(-1), pressure_pa_1d) / 100.0
    )
    effective_wind = _effective_wind(wind, solver_cosine.reshape(-1), solar_1d)
    return (
        *components,
        humidity_1d,
        air_vapour_pressure_hpa,
        raw_coszda.reshape(-1),
        solar_1d,
        direct_fraction.reshape(-1),
        effective_wind,
        pressure_hpa,
        0.575 * np.power(air_vapour_pressure_hpa, 0.143),
        _saturation_pressure_pa(wet_k, pressure_pa_1d) / 100.0,
    )


def _partition_plan(arrays, timestamps, valid):
    valid_indices = np.flatnonzero(valid)
    if valid_indices.size == 0:
        return "location", valid_indices, np.asarray([0], dtype=np.int64)
    latitude = arrays["latitude_deg_north"][valid_indices]
    longitude = arrays["longitude_deg_east"][valid_indices]
    coordinates = np.empty(valid_indices.size, dtype=[("latitude", "<f8"), ("longitude", "<f8")])
    coordinates["latitude"] = latitude
    coordinates["longitude"] = longitude
    _, location_counts = np.unique(coordinates, return_counts=True)
    _, timestamp_counts = np.unique(timestamps[valid_indices], return_counts=True)
    location_calls = int(np.sum((location_counts + MAX_BLOCK_ROWS - 1) // MAX_BLOCK_ROWS))
    timestamp_calls = int(np.sum((timestamp_counts + MAX_BLOCK_ROWS - 1) // MAX_BLOCK_ROWS))
    if (location_calls, location_counts.size) <= (timestamp_calls, timestamp_counts.size):
        partition_axis = "location"
        order = np.lexsort((longitude, latitude))
        ordered = valid_indices[order]
        ordered_latitude = arrays["latitude_deg_north"][ordered]
        ordered_longitude = arrays["longitude_deg_east"][ordered]
        same_group = (ordered_latitude[1:] == ordered_latitude[:-1]) & (
            ordered_longitude[1:] == ordered_longitude[:-1]
        )
    else:
        partition_axis = "timestamp"
        order = np.argsort(timestamps[valid_indices], kind="stable")
        ordered = valid_indices[order]
        ordered_timestamps = timestamps[ordered]
        same_group = ordered_timestamps[1:] == ordered_timestamps[:-1]
    boundaries = np.concatenate(
        (
            np.asarray([0], dtype=np.int64),
            np.flatnonzero(~same_group).astype(np.int64) + 1,
            np.asarray([ordered.size], dtype=np.int64),
        )
    )
    return partition_axis, ordered, boundaries


def _calculate_outputs(arrays, timestamps, include_components: bool, include_evidence: bool = True):
    size = timestamps.size
    output_count = (12 if include_evidence else 3) if include_components else 1
    outputs = [np.full(size, np.nan, dtype=np.float64) for _ in range(output_count)]
    valid = _valid_rows(arrays)
    partition_axis, ordered, boundaries = _partition_plan(arrays, timestamps, valid)
    stats = {
        "calls": 0,
        "failed_rows": int((~valid).sum()),
        "groups": int(boundaries.size - 1),
        "partition_axis": partition_axis,
    }
    for boundary_index in range(boundaries.size - 1):
        lower = boundaries[boundary_index]
        upper = boundaries[boundary_index + 1]
        group = ordered[lower:upper]
        for start in range(0, group.size, MAX_BLOCK_ROWS):
            indices = group[start : start + MAX_BLOCK_ROWS]
            values = _calculate_block(
                arrays, timestamps, indices, partition_axis, include_components, include_evidence
            )
            stats["calls"] += 1
            for target, value in zip(outputs, values):  # noqa: B905 - Python 3.8 target
                if value.shape != indices.shape:
                    raise RuntimeError("target output shape differs")
                target[indices] = value
    return outputs, stats


def calculate_components(
    arrays, timestamps, workspace: Path | None = None, *, include_evidence: bool = True
):
    del workspace
    outputs, stats = _calculate_outputs(arrays, timestamps, True, include_evidence)
    wbgt, globe, wet = outputs[:3]
    evidence = tuple(outputs[3:])
    return globe, wet, wbgt, evidence, stats


def calculate(arrays, timestamps, workspace: Path | None = None):
    del workspace
    outputs, stats = _calculate_outputs(arrays, timestamps, False)
    return outputs[0], stats


def prepare(path, config, purpose):
    if purpose == "performance" and any(
        os.environ.get(k) != v for k, v in THREAD_ENVIRONMENT.items()
    ):
        fail("thread environment differs")
    return load(path)


def performance(workload):
    _, arrays, timestamps = workload
    return calculate(arrays, timestamps)


def components(workload, component_evidence):
    _, arrays, timestamps = workload
    globe, wet, wbgt, evidence, _ = calculate_components(
        arrays, timestamps, include_evidence=component_evidence
    )
    return globe, wet, wbgt, evidence


def metadata(config, statistics):
    axes = {stats["partition_axis"] for stats in statistics}
    if len(axes) != 1:
        raise RuntimeError("target partition plan differs between cycles")
    return {
        "failed_rows": sum(s["failed_rows"] for s in statistics),
        "native_calls": sum(s["calls"] for s in statistics),
        "partition_groups": sum(s["groups"] for s in statistics),
        "partition_axis": axes.pop(),
        "workers": 1,
        "runtime": f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "target_commit": TARGET_COMMIT,
        "target_version": TARGET_VERSION,
    }
