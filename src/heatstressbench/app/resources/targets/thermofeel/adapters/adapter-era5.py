# SPDX-License-Identifier: Apache-2.0
"""Global ERA5 native-use adapter for thermofeel 2.3.0."""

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
import thermofeel
from earthkit.meteo.solar.array import cos_solar_zenith_angle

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


def fail(message: str) -> None:
    print(f"adapter-error: {message}", file=sys.stderr)
    raise SystemExit(2)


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


def calculate(values: dict[str, np.ndarray], times: list[datetime]) -> np.ndarray:
    cosines = np.empty(len(times))
    groups: dict[datetime, list[int]] = {}
    for index, instant in enumerate(times):
        groups.setdefault(instant, []).append(index)
    for instant, ordinals in groups.items():
        selected = np.asarray(ordinals)
        cosines[selected] = cos_solar_zenith_angle(
            instant, values["latitude_deg_north"][selected], values["longitude_deg_east"][selected]
        )
    air_k = thermofeel.celsius_to_kelvin(values["air_temperature_c"])
    dew_k = thermofeel.celsius_to_kelvin(values["dew_point_c"])
    rh = thermofeel.calculate_relative_humidity_percent(air_k, dew_k)
    result = thermofeel.calculate_wbgt_liljegren(
        air_k,
        rh,
        values["pressure_hpa"],
        values["wind_speed_m_s"],
        values["solar_radiation_w_m2"],
        values["direct_fraction"],
        cosines,
        wind_scaling="liljegren",
    )
    return np.asarray(thermofeel.kelvin_to_celsius(result), dtype=np.float64)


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
        or config.get("target_id") != "thermofeel"
        or config.get("mode") != "native-use"
        or not output_dir.is_dir()
    ):
        fail("invocation or run configuration differs")
    image_id = os.environ.get("HSB_IMAGE_ID", "")
    if re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None:
        fail("image identity differs")
    row_ids, values, times = load(input_path)
    results = output_dir / "results.csv"
    compute_duration_ns = 0
    with results.open("w", encoding="ascii", newline="\n") as stream:
        stream.write("cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c\n")
        for cycle in range(1, cycles + 1):
            started_ns = time.perf_counter_ns()
            calculated = calculate(values, times)
            compute_duration_ns += time.perf_counter_ns() - started_ns
            for ordinal, (row_id, value) in enumerate(zip(row_ids, calculated, strict=True), 1):
                status = "non-convergent" if math.isnan(float(value)) else "non-finite"
                if math.isfinite(float(value)):
                    status = "ok"
                rendered = repr(float(value)) if status == "ok" else ""
                stream.write(f"{cycle},{row_id},{ordinal},{status},{rendered}\n")
    digest = hashlib.sha256(results.read_bytes()).hexdigest()
    manifest = {
        "adapter_revision": "thermofeel-era5-global-native-v2",
        "cycles": cycles,
        "compute_duration_ns": compute_duration_ns,
        "format_version": 1,
        "image_id": image_id,
        "operation_id": "liljegren-outdoor-wbgt-v1",
        "result_rows": len(row_ids) * cycles,
        "results_sha256": digest,
        "run_configuration_sha256": hashlib.sha256(config_content).hexdigest(),
        "target_commit": "5f3d05ec8f3520da39b8356ee3a032a4df944479",
        "target_id": "thermofeel",
        "target_version": importlib.metadata.version("thermofeel"),
    }
    (output_dir / "adapter-report.json").write_text(
        json.dumps(manifest, separators=(",", ":"), sort_keys=True) + "\n", encoding="ascii"
    )


if __name__ == "__main__":
    main(sys.argv[1:])
