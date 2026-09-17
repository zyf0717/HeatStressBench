# SPDX-License-Identifier: Apache-2.0
"""Thermofeel scientific adapter for all datasets and purposes.

Canonical inputs enforce fixed controls; native inputs preserve projected controls.
Performance uses the public WBGT API; components retain the qualified solver calls.
"""

from __future__ import annotations

import csv
import importlib.metadata
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import thermofeel
from earthkit.meteo.solar.array import cos_solar_zenith_angle
from runner import INPUT_HEADER as HEADER
from runner import fail, read_canonical

TARGET_ID = "thermofeel"


def read_input(path: Path, *, decomposition: bool = False):
    row_ids, arrays, timestamps = read_canonical(path)
    air = arrays["air_temperature_c"]
    dew = arrays["dew_point_c"]
    wind = arrays["wind_speed_m_s"]
    radiation = arrays["solar_radiation_w_m2"]
    longitude = arrays["longitude_deg_east"]
    latitude = arrays["latitude_deg_north"]
    pressure = arrays["pressure_hpa"]
    direct = arrays["direct_fraction"]
    if (
        np.any(dew > air)
        or np.any(wind < 0)
        or np.any(radiation < 0)
        or np.any((longitude < -180) | (longitude > 180))
        or np.any((latitude < -90) | (latitude > 90))
        or np.any(pressure <= 0)
        or np.any((direct < 0) | (direct > 1))
        or (not decomposition and np.any(pressure != 1010))
        or (not decomposition and np.any(direct != 0.8))
    ):
        fail("input violates the thermofeel run configuration")
    return row_ids, arrays, timestamps


def load(path: Path) -> tuple[list[str], dict[str, np.ndarray], list[datetime]]:
    with path.open(encoding="ascii", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != HEADER:
            fail("input header differs")
        records = list(reader)
    if not records or len({row["row_id"] for row in records}) != len(records):
        fail("input is empty or row identities differ")
    names = [name for name in HEADER[1:] if name != "timestamp_utc"]
    try:
        arrays = {name: np.asarray([float(row[name]) for row in records]) for name in names}
        times = [datetime.strptime(row["timestamp_utc"], "%Y-%m-%dT%H:%M:%SZ") for row in records]
    except ValueError:
        fail("input contains a malformed value")
    if any(not np.all(np.isfinite(value)) for value in arrays.values()):
        fail("input contains a non-finite value")
    return [row["row_id"] for row in records], arrays, times


def solar_cosines(
    timestamps: list[datetime],
    latitudes: np.ndarray,
    longitudes: np.ndarray,
) -> np.ndarray:
    result = np.empty(len(timestamps), dtype=np.float64)
    groups: dict[datetime, list[int]] = {}
    for ordinal, instant in enumerate(timestamps):
        groups.setdefault(instant, []).append(ordinal)
    for instant, ordinals in groups.items():
        index = np.asarray(ordinals, dtype=np.int64)
        result[index] = cos_solar_zenith_angle(
            instant,
            latitudes[index],
            longitudes[index],
        )
    return result


def calculate(
    arrays: dict[str, np.ndarray],
    timestamps: list[datetime],
) -> np.ndarray:
    air_k = thermofeel.celsius_to_kelvin(arrays["air_temperature_c"])
    dew_k = thermofeel.celsius_to_kelvin(arrays["dew_point_c"])
    relative_humidity = thermofeel.calculate_relative_humidity_percent(air_k, dew_k)
    cosines = solar_cosines(
        timestamps,
        arrays["latitude_deg_north"],
        arrays["longitude_deg_east"],
    )
    wbgt_k = thermofeel.calculate_wbgt_liljegren(
        air_k,
        relative_humidity,
        arrays["pressure_hpa"],
        arrays["wind_speed_m_s"],
        arrays["solar_radiation_w_m2"],
        arrays["direct_fraction"],
        cosines,
        wind_scaling="liljegren",
    )
    result = np.asarray(thermofeel.kelvin_to_celsius(wbgt_k), dtype=np.float64)
    if result.shape != air_k.shape:
        fail("target result shape differs")
    return result


def prepare(path, config, purpose):
    native = config.get("mode") == "native-use"
    decomposition = (
        purpose != "performance"
        or config.get("source", {}).get("schema_id") == "hsb-wbgt-decomposition-sweep-v2"
    )
    return load(path) if native else read_input(path, decomposition=decomposition)


def performance(workload):
    _, arrays, timestamps = workload
    return calculate(arrays, timestamps), None


def components(workload, component_evidence):
    from thermofeel.liljegren import CZA_MIN, MIN_WIND_10M, esat, solve_globe, solve_wetbulb

    _, arrays, timestamps = workload
    air_k = thermofeel.celsius_to_kelvin(arrays["air_temperature_c"])
    dew_k = thermofeel.celsius_to_kelvin(arrays["dew_point_c"])
    humidity = thermofeel.calculate_relative_humidity_percent(air_k, dew_k)
    cosines = solar_cosines(timestamps, arrays["latitude_deg_north"], arrays["longitude_deg_east"])
    speed = thermofeel.calculate_wind_speed_2m_liljegren(
        np.maximum(arrays["wind_speed_m_s"], MIN_WIND_10M),
        cosines,
        arrays["solar_radiation_w_m2"],
    )
    direct = np.clip(arrays["direct_fraction"], 0.0, 0.9)
    direct = np.where(cosines < CZA_MIN, 0.0, direct)
    globe = solve_globe(
        air_k,
        humidity / 100.0,
        arrays["pressure_hpa"],
        speed,
        arrays["solar_radiation_w_m2"],
        direct,
        cosines,
    )
    wet = solve_wetbulb(
        air_k,
        humidity / 100.0,
        arrays["pressure_hpa"],
        speed,
        arrays["solar_radiation_w_m2"],
        direct,
        cosines,
        1.0,
    )
    air_c = thermofeel.kelvin_to_celsius(air_k)
    wbgt_c = 0.1 * air_c + 0.2 * globe + 0.7 * wet
    wbgt = np.asarray(
        thermofeel.kelvin_to_celsius(thermofeel.celsius_to_kelvin(wbgt_c)),
        dtype=np.float64,
    )
    precomponents: tuple[np.ndarray, ...] = ()
    if component_evidence:
        air_vapour_pressure = humidity / 100.0 * esat(air_k)
        precomponents = (
            humidity,
            air_vapour_pressure,
            cosines,
            arrays["solar_radiation_w_m2"],
            direct,
            speed,
            arrays["pressure_hpa"],
            0.575 * air_vapour_pressure**0.143,
            esat(wet + 273.15),
        )
    return globe, wet, wbgt, precomponents


def metadata(config, statistics):
    result = {
        "target_commit": "5f3d05ec8f3520da39b8356ee3a032a4df944479",
        "target_version": importlib.metadata.version("thermofeel"),
    }
    if config.get("mode") != "native-use":
        result.update(
            earthkit_meteo_version=importlib.metadata.version("earthkit-meteo"),
            runtime=f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        )
    return result
