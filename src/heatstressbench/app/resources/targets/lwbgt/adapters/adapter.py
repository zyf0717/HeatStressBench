"""lwbgt target adapter using the public serial batch API."""

from __future__ import annotations

import csv
import importlib.metadata
import sys
from datetime import datetime
from pathlib import Path

import lwbgt
import numpy as np
from runner import INPUT_HEADER, fail, read_canonical

TARGET_ID = "lwbgt"
FAILURE_SENTINEL = -9999.0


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


def load_native(path: Path, automatic: bool):
    header = [*INPUT_HEADER] + (["urban"] if automatic else [])
    with path.open(encoding="ascii", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != header:
            fail("input header differs")
        records = list(reader)
    if not records or len({row["row_id"] for row in records}) != len(records):
        fail("input is empty or row identities differ")
    names = [name for name in INPUT_HEADER[1:] if name != "timestamp_utc"]
    try:
        arrays = {name: np.asarray([float(row[name]) for row in records]) for name in names}
        timestamps = [
            datetime.strptime(row["timestamp_utc"], "%Y-%m-%dT%H:%M:%SZ") for row in records
        ]
        if automatic:
            if any(row.get("urban") not in {"0", "1"} for row in records):
                fail("urban flag differs")
            arrays["urban"] = np.asarray([int(row["urban"]) for row in records])
    except ValueError:
        fail("input contains a malformed value")
    if any(not np.all(np.isfinite(value)) for value in arrays.values()):
        fail("input contains a non-finite value")
    return [row["row_id"] for row in records], arrays, timestamps


def validate(arrays: dict[str, np.ndarray], *, fixed_canonical_controls: bool) -> None:
    if (
        np.any(arrays["dew_point_c"] > arrays["air_temperature_c"])
        or np.any(arrays["wind_speed_m_s"] < 0)
        or np.any(arrays["solar_radiation_w_m2"] < 0)
        or np.any((arrays["longitude_deg_east"] < -180) | (arrays["longitude_deg_east"] > 180))
        or np.any((arrays["latitude_deg_north"] < -90) | (arrays["latitude_deg_north"] > 90))
        or np.any(arrays["pressure_hpa"] <= 0)
        or (fixed_canonical_controls and np.any(arrays["pressure_hpa"] != 1010))
        or (fixed_canonical_controls and np.any(arrays["direct_fraction"] != 0.8))
    ):
        fail("input violates the lwbgt run configuration")


def calculate(workload):
    _, arrays, timestamps, urban, native, temperature_difference = workload
    records = []
    humidities = []
    for index, instant in enumerate(timestamps):
        air = arrays["air_temperature_c"][index]
        dew = arrays["dew_point_c"][index]
        humidity = 100.0 * lwbgt.esat(dew + 273.15) / lwbgt.esat(air + 273.15)
        humidities.append(humidity)
        records.append(
            lwbgt.Input(
                year=instant.year,
                month=instant.month,
                day=instant.day,
                hour=instant.hour,
                minute=instant.minute,
                gmt_offset_hours=0,
                averaging_minutes=0,
                urban=int(arrays["urban"][index]) if urban is None else urban,
                latitude_deg_north=arrays["latitude_deg_north"][index],
                longitude_deg_east=arrays["longitude_deg_east"][index],
                solar_w_m2=arrays["solar_radiation_w_m2"][index],
                pressure_hpa=arrays["pressure_hpa"][index],
                air_temperature_c=air,
                relative_humidity_percent=humidity,
                wind_speed_m_s=arrays["wind_speed_m_s"][index],
                wind_height_m=10.0 if native else 2.0,
                vertical_temperature_difference_c=temperature_difference if native else 0.0,
            )
        )
    return lwbgt.calculate_batch(records), np.asarray(humidities, dtype=np.float64)


def values(results, field: str) -> np.ndarray:
    return np.asarray(
        [
            np.nan
            if result.status not in {0, -1} or getattr(result, field) == FAILURE_SENTINEL
            else getattr(result, field)
            for result in results
        ],
        dtype=np.float64,
    )


def prepare(path, config, purpose):
    native = config.get("mode") == "native-use"
    urban = wind_terrain(config)
    if native:
        row_ids, arrays, timestamps = load_native(path, automatic=urban is None)
    else:
        row_ids, arrays, timestamps = read_canonical(path)
    decomposition = purpose != "performance" or (
        config.get("source", {}).get("schema_id") == "hsb-wbgt-decomposition-sweep-v2"
    )
    validate(arrays, fixed_canonical_controls=not native and not decomposition)
    native_controls = config.get("native_controls", {})
    temperature_difference = native_controls.get("vertical_temperature_difference_c")
    if native:
        try:
            temperature_difference = float(temperature_difference)
        except (TypeError, ValueError):
            fail("vertical temperature control differs")
    else:
        temperature_difference = 0.0
    return row_ids, arrays, timestamps, urban, native, temperature_difference


def performance(workload):
    results, _ = calculate(workload)
    return values(results, "wbgt_c"), None


def components(workload, component_evidence):
    _, arrays, _, _, _, _ = workload
    results, humidity = calculate(workload)
    globe = values(results, "globe_temperature_c")
    wet = values(results, "natural_wet_bulb_c")
    wbgt = values(results, "wbgt_c")
    precursors: tuple[np.ndarray, ...] = ()
    if component_evidence:
        air_vapour = (
            humidity
            / 100.0
            * np.asarray([lwbgt.esat(value + 273.15) for value in arrays["air_temperature_c"]])
        )
        unavailable = np.full(len(wbgt), np.nan)
        effective_wind = np.asarray([result.estimated_wind_speed_m_s for result in results])
        wet_saturation = np.asarray(
            [np.nan if np.isnan(value) else lwbgt.esat(value + 273.15) for value in wet]
        )
        precursors = (
            humidity,
            air_vapour,
            unavailable,
            unavailable,
            unavailable,
            effective_wind,
            arrays["pressure_hpa"],
            unavailable,
            wet_saturation,
        )
    return globe, wet, wbgt, precursors


def metadata(config, statistics):
    return {
        "runtime": f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "target_commit": "5af2be7b7e370405b2fb7c1005e192f814246902",
        "target_version": importlib.metadata.version("lwbgt"),
    }
