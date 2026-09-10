# SPDX-License-Identifier: Apache-2.0
"""Strict process adapter for kwodzicki-pywbgt 3.0.7."""

from __future__ import annotations

import csv
import hashlib
import importlib.metadata
import json
import math
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pywbgt
from metpy.units import units

EXPECTED_HEADER = [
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
ROW_ID = re.compile(r"wbgt-row-[0-9]{8}\Z")
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:00:00Z\Z")
THREAD_ENVIRONMENT = {
    "MKL_NUM_THREADS": "1",
    "NUMBA_NUM_THREADS": "1",
    "NUMBA_THREADING_LAYER": "workqueue",
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
}


def fail(message: str) -> None:
    print(f"adapter-error: {message}", file=sys.stderr)
    raise SystemExit(2)


def wind_terrain(config: dict[str, object]) -> int:
    controls = config.get("controls")
    control = controls.get("wind_terrain") if isinstance(controls, dict) else None
    if control == {"kind": "scalar", "value": "urban"}:
        terrain = "urban"
    elif control == {"kind": "scalar", "value": "rural"}:
        terrain = "rural"
    else:
        fail("terrain control differs")
    native = config.get("native_controls")
    if isinstance(native, dict) and native.get("terrain") != terrain:
        fail("native terrain control differs")
    return int(terrain == "urban")


def parse_float(value: str, *, field: str, ordinal: int) -> float:
    try:
        parsed = float(value)
    except ValueError:
        fail(f"row {ordinal} {field} is malformed")
    if not math.isfinite(parsed):
        fail(f"row {ordinal} {field} is non-finite")
    return parsed


def read_input(
    path: Path, *, decomposition: bool = False
) -> tuple[list[str], dict[str, np.ndarray], np.ndarray]:
    try:
        content = path.read_bytes()
    except OSError as error:
        fail(f"cannot read input: {error}")
    if b"\r" in content or not content.endswith(b"\n"):
        fail("input must use LF and end with LF")
    try:
        reader = csv.reader(content.decode("ascii").splitlines())
        header = next(reader)
    except (UnicodeDecodeError, StopIteration, csv.Error):
        fail("input is malformed")
    if header != EXPECTED_HEADER:
        fail("input header differs")

    row_ids: list[str] = []
    values = {name: [] for name in EXPECTED_HEADER[1:] if name != "timestamp_utc"}
    timestamps: list[datetime] = []
    seen: set[str] = set()
    try:
        for ordinal, fields in enumerate(reader, start=1):
            if len(fields) != len(EXPECTED_HEADER):
                fail(f"row {ordinal} width differs")
            row_id = fields[0]
            if ROW_ID.fullmatch(row_id) is None or row_id in seen:
                fail(f"row {ordinal} identity is invalid or duplicated")
            seen.add(row_id)
            row_ids.append(row_id)
            if TIMESTAMP.fullmatch(fields[5]) is None:
                fail(f"row {ordinal} timestamp violates UTC-hour policy")
            try:
                timestamps.append(datetime.strptime(fields[5], "%Y-%m-%dT%H:%M:%SZ"))
            except ValueError:
                fail(f"row {ordinal} timestamp is invalid")
            for index, name in enumerate(EXPECTED_HEADER[1:], start=1):
                if name != "timestamp_utc":
                    values[name].append(parse_float(fields[index], field=name, ordinal=ordinal))
    except csv.Error:
        fail("input CSV is malformed")
    if not row_ids:
        fail("input contains no rows")

    arrays = {name: np.asarray(column, dtype=np.float64) for name, column in values.items()}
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


def calculate(arrays: dict[str, np.ndarray], timestamps: np.ndarray, urban: int) -> np.ndarray:
    size = timestamps.size
    try:
        outputs = pywbgt.wbgt(
            timestamps,
            arrays["latitude_deg_north"],
            arrays["longitude_deg_east"],
            units.Quantity(arrays["solar_radiation_w_m2"].copy(), "watt/meter**2"),
            units.Quantity(arrays["pressure_hpa"], "hPa"),
            units.Quantity(arrays["air_temperature_c"], "degree_Celsius"),
            units.Quantity(arrays["dew_point_c"], "degree_Celsius"),
            units.Quantity(arrays["wind_speed_m_s"], "meter/second"),
            method="liljegren",
            urban=np.full(size, urban, dtype=np.int32),
            gmt=0,
            avg=1.0,
            zspeed=units.Quantity(10.0, "meter"),
            dT=units.Quantity(np.full(size, -1.0), "degree_Celsius"),
            min_speed=units.Quantity(2.0, "knot"),
            d_globe=units.Quantity(0.0508, "meter"),
        )
        result = np.asarray(outputs[3].to("degree_Celsius").magnitude, dtype=np.float64)
    except Exception as error:
        fail(f"target calculation failed: {type(error).__name__}: {error}")
    if result.shape != arrays["air_temperature_c"].shape:
        fail("target result shape differs")
    return result


def main(arguments: list[str]) -> None:
    if len(arguments) != 4:
        fail("expected INPUT OUTPUT_DIR CYCLES RUN_CONFIG")
    input_path = Path(arguments[0])
    output_dir = Path(arguments[1])
    config_path = Path(arguments[3])
    try:
        cycles = int(arguments[2])
    except ValueError:
        fail("cycles must be a positive integer")
    if cycles < 1:
        fail("cycles must be a positive integer")
    if not output_dir.is_dir() or not config_path.is_file():
        fail("output directory or run configuration is missing")
    image_id = os.environ.get("HSB_IMAGE_ID", "")
    if re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None:
        fail("image identity differs")
    if any(os.environ.get(name) != value for name, value in THREAD_ENVIRONMENT.items()):
        fail("thread environment differs")
    try:
        config_content = config_path.read_bytes()
    except OSError as error:
        fail(f"cannot read run configuration: {error}")
    try:
        config = json.loads(config_content)
    except (UnicodeDecodeError, json.JSONDecodeError):
        fail("run configuration is malformed")
    if (
        config.get("format_version") != 3
        or config.get("operation_id") != "liljegren-outdoor-wbgt-v1"
        or config.get("target_id") != "kwodzicki-pywbgt"
    ):
        fail("run configuration does not support kwodzicki-pywbgt")
    config_digest = hashlib.sha256(config_content).hexdigest()
    target_version = importlib.metadata.version("pywbgt")
    urban = wind_terrain(config)

    decomposition = config.get("source", {}).get("schema_id") == "hsb-wbgt-decomposition-sweep-v2"
    row_ids, arrays, timestamps = read_input(input_path, decomposition=decomposition)
    results_path = output_dir / "results.csv"
    compute_duration_ns = 0
    try:
        with results_path.open("w", encoding="ascii", newline="\n") as stream:
            stream.write("cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c\n")
            for cycle in range(1, cycles + 1):
                started_ns = time.perf_counter_ns()
                values = calculate(arrays, timestamps, urban)
                compute_duration_ns += time.perf_counter_ns() - started_ns
                for ordinal, (row_id, value) in enumerate(
                    zip(row_ids, values, strict=True), start=1
                ):
                    if np.isnan(value):
                        stream.write(f"{cycle},{row_id},{ordinal},non-convergent,\n")
                    elif not np.isfinite(value):
                        stream.write(f"{cycle},{row_id},{ordinal},non-finite,\n")
                    else:
                        stream.write(f"{cycle},{row_id},{ordinal},ok,{float(value)!r}\n")
    except (OSError, ValueError, FloatingPointError) as error:
        fail(f"target execution failed: {error}")

    results_content = results_path.read_bytes()
    manifest = {
        "adapter_revision": "kwodzicki-pywbgt-3.0.7-liljegren-v4",
        "cycles": cycles,
        "compute_duration_ns": compute_duration_ns,
        "format_version": 1,
        "image_id": image_id,
        "operation_id": "liljegren-outdoor-wbgt-v1",
        "pywbgt_version": target_version,
        "result_rows": len(row_ids) * cycles,
        "results_sha256": hashlib.sha256(results_content).hexdigest(),
        "run_configuration_sha256": config_digest,
        "runtime": (
            f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        ),
        "target_commit": "2cdb656d4ca2019e4374239b0c3eb33df06bbfed",
        "target_id": "kwodzicki-pywbgt",
        "target_version": target_version,
        "workers": 1,
    }
    manifest_content = (
        json.dumps(manifest, ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n"
    )
    try:
        (output_dir / "adapter-report.json").write_text(
            manifest_content, encoding="ascii", newline="\n"
        )
    except OSError as error:
        fail(f"cannot write result manifest: {error}")


if __name__ == "__main__":
    main(sys.argv[1:])
