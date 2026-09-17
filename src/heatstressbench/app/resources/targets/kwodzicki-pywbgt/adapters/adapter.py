# SPDX-License-Identifier: Apache-2.0
"""Kwodzicki adapter: native interval-end/60-minute versus canonical UTC-hour/1-minute.

The upstream solver mutates solar input, so every invocation receives its own copy.
ERA5 alone permits per-row terrain; scientific controls remain target-owned.
"""

from __future__ import annotations

import csv
import importlib.metadata
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pywbgt
from metpy.units import units
from runner import INPUT_HEADER, fail, read_canonical

TARGET_ID = "kwodzicki-pywbgt"
HEADER = [*INPUT_HEADER, "source_interval_start_utc"]
AVERAGING_PERIOD_MINUTES = 60.0
THREAD_ENVIRONMENT = {
    "MKL_NUM_THREADS": "1",
    "NUMBA_NUM_THREADS": "1",
    "NUMBA_THREADING_LAYER": "workqueue",
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
}


def wind_terrain(config: dict[str, object]) -> int | None:
    controls = config.get("controls")
    control = controls.get("wind_terrain") if isinstance(controls, dict) else None
    if control == {"kind": "scalar", "value": "urban"}:
        terrain = "urban"
    elif control == {"kind": "scalar", "value": "rural"}:
        terrain = "rural"
    elif config.get("mode") == "native-use" and control == {"kind": "column", "value": "urban"}:
        terrain = "auto"
    else:
        fail("terrain control differs")
    native = config.get("native_controls")
    if (isinstance(native, dict) and native.get("terrain") != terrain) or (
        config.get("mode") == "native-use" and not isinstance(native, dict)
    ):
        fail("native terrain control differs")
    return None if terrain == "auto" else int(terrain == "urban")


def resolve_geometry_times(
    supplied_times: list[datetime], source_starts: list[datetime]
) -> list[datetime]:
    """Validate interval-end transport and return kwodzicki-pywbgt's effective instants."""

    if len(supplied_times) != len(source_starts):
        raise ValueError("timestamp columns differ")
    geometry: list[datetime] = []
    for supplied, source_start in zip(supplied_times, source_starts, strict=True):
        if supplied != source_start + timedelta(hours=1):
            raise ValueError("supplied timestamp is not the source interval end")
        effective = supplied - timedelta(minutes=30)
        if effective != source_start + timedelta(minutes=30):
            raise ValueError("resolved geometry timestamp is not the interval midpoint")
        geometry.append(effective)
    return geometry


def load(
    path: Path, automatic: bool = False
) -> tuple[list[str], dict[str, np.ndarray], np.ndarray, np.ndarray]:
    with path.open(encoding="ascii", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != HEADER + (["urban"] if automatic else []):
            fail("input header differs")
        records = list(reader)
    if not records or len({row["row_id"] for row in records}) != len(records):
        fail("input is empty or row identities differ")
    if automatic and any(row.get("urban") not in {"0", "1"} for row in records):
        fail("urban flag differs")
    names = [
        name for name in HEADER[1:] if name not in {"timestamp_utc", "source_interval_start_utc"}
    ]
    try:
        values = {name: np.asarray([float(row[name]) for row in records]) for name in names}
        if automatic:
            values["urban"] = np.asarray([int(row["urban"]) for row in records], dtype=np.int32)
        supplied_datetimes = [
            datetime.strptime(row["timestamp_utc"], "%Y-%m-%dT%H:%M:%SZ") for row in records
        ]
        source_start_datetimes = [
            datetime.strptime(row["source_interval_start_utc"], "%Y-%m-%dT%H:%M:%SZ")
            for row in records
        ]
        geometry_datetimes = resolve_geometry_times(supplied_datetimes, source_start_datetimes)
        times = np.asarray(supplied_datetimes, dtype="datetime64[s]")
    except ValueError:
        fail("input contains a malformed value")
    if any(not np.all(np.isfinite(value)) for value in values.values()):
        fail("input contains a non-finite value")
    geometry_times = np.asarray(geometry_datetimes, dtype="datetime64[s]")
    return [row["row_id"] for row in records], values, times, geometry_times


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
        or (not decomposition and np.any(pressure != 1010))
        or (not decomposition and np.any(direct != 0.8))
    ):
        fail("input violates the kwodzicki-pywbgt run configuration")
    return row_ids, arrays, np.asarray(timestamps, dtype="datetime64[s]")


def calculate_outputs(
    values: dict[str, np.ndarray],
    times: np.ndarray,
    urban: int | np.ndarray,
    averaging_period: float = 60.0,
):
    size = len(times)
    return pywbgt.wbgt(
        times,
        values["latitude_deg_north"],
        values["longitude_deg_east"],
        units.Quantity(values["solar_radiation_w_m2"].copy(), "watt/meter**2"),
        units.Quantity(values["pressure_hpa"], "hPa"),
        units.Quantity(values["air_temperature_c"], "degree_Celsius"),
        units.Quantity(values["dew_point_c"], "degree_Celsius"),
        units.Quantity(values["wind_speed_m_s"], "meter/second"),
        method="liljegren",
        urban=np.broadcast_to(np.asarray(urban, dtype=np.int32), (size,)),
        gmt=0,
        avg=averaging_period,
        zspeed=units.Quantity(10.0, "meter"),
        dT=units.Quantity(np.full(size, -1.0), "degree_Celsius"),
        min_speed=units.Quantity(2.0, "knot"),
        d_globe=units.Quantity(0.0508, "meter"),
    )


def calculate(values, times, urban, averaging_period=60.0):
    result = calculate_outputs(values, times, urban, averaging_period)[3]
    return np.asarray(result.to("degree_Celsius").magnitude, dtype=np.float64)


def prepare(path, config, purpose):
    native = config.get("mode") == "native-use"
    if (
        purpose == "performance"
        and not native
        and any(os.environ.get(k) != v for k, v in THREAD_ENVIRONMENT.items())
    ):
        fail("thread environment differs")
    if purpose == "performance" and native:
        timestamp = config.get("native_controls", {}).get("timestamp")
        if timestamp != {
            "averaging_period_minutes": "60",
            "effective_geometry_time": "interval-midpoint",
            "source_timestamp": "interval-start",
            "supplied_target_timestamp": "interval-end",
        }:
            fail("timestamp control differs")
    urban = wind_terrain(config)
    if native:
        row_ids, arrays, times, _ = load(path, automatic=urban is None)
    else:
        decomposition = (
            purpose != "performance"
            or config.get("source", {}).get("schema_id") == "hsb-wbgt-decomposition-sweep-v2"
        )
        row_ids, arrays, times = read_input(path, decomposition=decomposition)
    return (
        row_ids,
        arrays,
        times,
        arrays["urban"] if urban is None else urban,
        60.0 if native else 1.0,
    )


def performance(workload):
    _, arrays, times, urban, averaging_period = workload
    return calculate(arrays, times, urban, averaging_period), None


def components(workload, component_evidence):
    _, arrays, timestamps, urban, averaging_period = workload
    outputs = calculate_outputs(arrays, timestamps, urban, averaging_period)

    def celsius(index: int) -> np.ndarray:
        return np.asarray(outputs[index].to("degree_Celsius").magnitude, dtype=np.float64)

    wet = celsius(2)
    precomponents: tuple[np.ndarray, ...] = ()
    if component_evidence:
        from metpy.calc import relative_humidity_from_dewpoint
        from pywbgt.solar import solar_parameters

        solar, cosine, direct = solar_parameters(
            timestamps,
            arrays["latitude_deg_north"],
            arrays["longitude_deg_east"],
            arrays["solar_radiation_w_m2"].copy(),
            gmt=0,
            avg=averaging_period,
        )
        returned_solar = np.asarray(outputs[4].to("watt/meter**2").magnitude, dtype=float)
        returned = np.isfinite(returned_solar)
        if not np.allclose(solar[returned], returned_solar[returned], rtol=0.0, atol=1e-4):
            raise RuntimeError("kwodzicki-pywbgt solar preprocessing replay differs")
        humidity_fraction = np.asarray(
            relative_humidity_from_dewpoint(
                units.Quantity(arrays["air_temperature_c"], "degree_Celsius"),
                units.Quantity(arrays["dew_point_c"], "degree_Celsius"),
            ).magnitude,
            dtype=float,
        )

        def esat(temperature_k: np.ndarray) -> np.ndarray:
            y = (temperature_k - 273.15) / (temperature_k - 32.18)
            return 1.004 * 6.1121 * np.exp(17.502 * y)

        air_vapour_pressure = humidity_fraction * esat(arrays["air_temperature_c"] + 273.15)
        precomponents = (
            100.0 * humidity_fraction,
            air_vapour_pressure,
            cosine,
            solar,
            direct,
            np.asarray(outputs[5].to("meter/second").magnitude, dtype=float),
            arrays["pressure_hpa"],
            0.575 * air_vapour_pressure**0.143,
            esat(wet + 273.15),
        )
    return celsius(0), wet, celsius(3), precomponents


def metadata(config, statistics):
    version = importlib.metadata.version("pywbgt")
    result = {
        "target_commit": "2cdb656d4ca2019e4374239b0c3eb33df06bbfed",
        "target_version": version,
    }
    if config.get("mode") == "native-use":
        result["timestamp_policy"] = {
            "averaging_period_minutes": 60,
            "effective_geometry_time": "interval-midpoint",
            "source_timestamp": "interval-start",
            "supplied_target_timestamp": "interval-end",
        }
    else:
        result.update(
            pywbgt_version=version,
            workers=1,
            runtime=f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        )
    return result
