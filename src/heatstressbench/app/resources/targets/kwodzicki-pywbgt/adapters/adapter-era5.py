# SPDX-License-Identifier: Apache-2.0
"""Global ERA5 native-use adapter for kwodzicki-pywbgt 3.0.7."""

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
from realistic_timestamp import AVERAGING_PERIOD_MINUTES, resolve_geometry_times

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
    "source_interval_start_utc",
]


def fail(message: str) -> None:
    print(f"adapter-error: {message}", file=sys.stderr)
    raise SystemExit(2)


def wind_terrain(config: dict[str, object]) -> int | None:
    controls = config.get("controls")
    control = controls.get("wind_terrain") if isinstance(controls, dict) else None
    if control == {"kind": "scalar", "value": "urban"}:
        terrain = "urban"
    elif control == {"kind": "scalar", "value": "rural"}:
        terrain = "rural"
    elif control == {"kind": "column", "value": "urban"}:
        terrain = "auto"
    else:
        fail("terrain control differs")
    native = config.get("native_controls")
    if not isinstance(native, dict) or native.get("terrain") != terrain:
        fail("native terrain control differs")
    return None if terrain == "auto" else int(terrain == "urban")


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


def calculate(
    values: dict[str, np.ndarray], times: np.ndarray, urban: int | np.ndarray
) -> np.ndarray:
    size = len(times)
    result = pywbgt.wbgt(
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
        avg=AVERAGING_PERIOD_MINUTES,
        zspeed=units.Quantity(10.0, "meter"),
        dT=units.Quantity(np.full(size, -1.0), "degree_Celsius"),
        min_speed=units.Quantity(2.0, "knot"),
        d_globe=units.Quantity(0.0508, "meter"),
    )[3]
    return np.asarray(result.to("degree_Celsius").magnitude, dtype=np.float64)


def main(arguments: list[str]) -> None:
    if len(arguments) != 4:
        fail("expected INPUT OUTPUT_DIR CYCLES RUN_CONFIG")
    input_path, output_dir, cycles_text, config_path = map(Path, arguments)
    try:
        cycles = int(cycles_text.name)
        config_content = config_path.read_bytes()
        config = json.loads(config_content)
    except (ValueError, OSError, json.JSONDecodeError):
        fail("cycles or run configuration is malformed")
    if (
        cycles < 1
        or config.get("format_version") != 3
        or config.get("operation_id") != "liljegren-outdoor-wbgt-v1"
        or config.get("target_id") != "kwodzicki-pywbgt"
        or config.get("mode") != "native-use"
        or not output_dir.is_dir()
    ):
        fail("invocation or run configuration differs")
    image_id = os.environ.get("HSB_IMAGE_ID", "")
    if re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None:
        fail("image identity differs")
    controls = config.get("native_controls")
    timestamp = controls.get("timestamp") if isinstance(controls, dict) else None
    if timestamp != {
        "averaging_period_minutes": "60",
        "effective_geometry_time": "interval-midpoint",
        "source_timestamp": "interval-start",
        "supplied_target_timestamp": "interval-end",
    }:
        fail("timestamp control differs")
    urban = wind_terrain(config)
    row_ids, values, times, _geometry_times = load(input_path, automatic=urban is None)
    if urban is None:
        urban = values["urban"]
    results = output_dir / "results.csv"
    compute_duration_ns = 0
    with results.open("w", encoding="ascii", newline="\n") as stream:
        stream.write("cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c\n")
        for cycle in range(1, cycles + 1):
            started_ns = time.perf_counter_ns()
            calculated = calculate(values, times, urban)
            compute_duration_ns += time.perf_counter_ns() - started_ns
            for ordinal, (row_id, value) in enumerate(zip(row_ids, calculated, strict=True), 1):
                status = "non-convergent" if math.isnan(float(value)) else "non-finite"
                if math.isfinite(float(value)):
                    status = "ok"
                rendered = repr(float(value)) if status == "ok" else ""
                stream.write(f"{cycle},{row_id},{ordinal},{status},{rendered}\n")
    digest = hashlib.sha256(results.read_bytes()).hexdigest()
    manifest = {
        "adapter_revision": "kwodzicki-pywbgt-era5-global-native-v4",
        "cycles": cycles,
        "compute_duration_ns": compute_duration_ns,
        "format_version": 1,
        "image_id": image_id,
        "operation_id": "liljegren-outdoor-wbgt-v1",
        "result_rows": len(row_ids) * cycles,
        "results_sha256": digest,
        "run_configuration_sha256": hashlib.sha256(config_content).hexdigest(),
        "target_commit": "2cdb656d4ca2019e4374239b0c3eb33df06bbfed",
        "target_id": "kwodzicki-pywbgt",
        "target_version": importlib.metadata.version("pywbgt"),
        "timestamp_policy": {
            "averaging_period_minutes": 60,
            "effective_geometry_time": "interval-midpoint",
            "source_timestamp": "interval-start",
            "supplied_target_timestamp": "interval-end",
        },
    }
    (output_dir / "adapter-report.json").write_text(
        json.dumps(manifest, separators=(",", ":"), sort_keys=True) + "\n", encoding="ascii"
    )


if __name__ == "__main__":
    main(sys.argv[1:])
