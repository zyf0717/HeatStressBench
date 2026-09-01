# SPDX-License-Identifier: Apache-2.0
"""Strict, crash-isolating adapter for Kong-Huber PyWBGT v1.0.0."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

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
CHUNK_ROWS = 16384
THREAD_ENVIRONMENT = {
    "MKL_NUM_THREADS": "1",
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
}
EVIDENCE_COUNT = 9


def fail(message: str) -> None:
    print("adapter-error: " + message, file=sys.stderr)
    raise SystemExit(2)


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


def _cube(values: np.ndarray) -> np.ndarray:
    return np.ascontiguousarray(values, dtype=np.float64).reshape((-1, 1, 1))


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


def _worker(input_path: Path, output_path: Path, include_components: bool) -> None:
    import coszenith
    import WBGT

    with np.load(str(input_path), allow_pickle=False) as payload:
        air_c = payload["air_c"]
        dew_c = payload["dew_c"]
        wind = payload["wind"]
        solar_1d = payload["solar"]
        pressure_hpa = payload["pressure_hpa"]
        dates = payload["timestamp_s"].astype("datetime64[s]")
        latitude = float(payload["latitude"][0])
        longitude = float(payload["longitude"][0])

    latitude_radians = np.ascontiguousarray([[math.radians(latitude)]], dtype=np.float64)
    longitude_radians = np.ascontiguousarray([[math.radians(longitude)]], dtype=np.float64)
    raw_cosza = np.ascontiguousarray(
        coszenith.cosza(dates, latitude_radians, longitude_radians, 1.0), dtype=np.float64
    )
    raw_coszda = np.ascontiguousarray(
        coszenith.coszda(dates, latitude_radians, longitude_radians, 1.0), dtype=np.float64
    )
    solver_cosine = np.ascontiguousarray(np.where(raw_coszda <= 0.0, -0.5, raw_coszda))
    air_k = _cube(air_c + 273.15)
    humidity = _cube(bolton_relative_humidity(air_c, dew_c))
    pressure_pa = _cube(pressure_hpa * 100.0)
    wind_cube = _cube(wind)
    solar = _cube(solar_1d)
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
    direct_k = np.asarray(WBGT.WBGT_Liljegren(*arguments), dtype=np.float64).reshape(-1)
    if not include_components:
        np.savez(str(output_path), direct_c=direct_k - 273.15)
        return
    globe_k = np.asarray(WBGT.Tg_Liljegren(*arguments), dtype=np.float64).reshape(-1)
    wet_k = np.asarray(WBGT.Tnwb_Liljegren(*arguments), dtype=np.float64).reshape(-1)
    composed_k = 0.7 * wet_k + 0.2 * globe_k + 0.1 * air_k.reshape(-1)
    if not np.allclose(direct_k, composed_k, rtol=1e-12, atol=1e-10, equal_nan=True):
        raise RuntimeError("target direct and component WBGT differ")

    humidity_1d = humidity.reshape(-1)
    pressure_pa_1d = pressure_pa.reshape(-1)
    air_vapour_pressure_hpa = (
        humidity_1d / 100.0 * _saturation_pressure_pa(air_k.reshape(-1), pressure_pa_1d) / 100.0
    )
    effective_wind = _effective_wind(wind, solver_cosine.reshape(-1), solar_1d)
    np.savez(
        str(output_path),
        direct_c=direct_k - 273.15,
        globe_c=globe_k - 273.15,
        wet_c=wet_k - 273.15,
        humidity=humidity_1d,
        air_vapour_pressure_hpa=air_vapour_pressure_hpa,
        cosine=raw_coszda.reshape(-1),
        solar=solar_1d,
        direct_fraction=direct_fraction.reshape(-1),
        effective_wind=effective_wind,
        pressure_hpa=pressure_hpa,
        atmospheric_emissivity=0.575 * np.power(air_vapour_pressure_hpa, 0.143),
        wet_saturation_hpa=_saturation_pressure_pa(wet_k, pressure_pa_1d) / 100.0,
    )


def _invoke_once(arrays, timestamps, indices, directory: Path, include_components: bool):
    input_path = directory / "input.npz"
    output_path = directory / "output.npz"
    np.savez(
        str(input_path),
        air_c=arrays["air_temperature_c"][indices],
        dew_c=arrays["dew_point_c"][indices],
        wind=arrays["wind_speed_m_s"][indices],
        solar=arrays["solar_radiation_w_m2"][indices],
        pressure_hpa=arrays["pressure_hpa"][indices],
        timestamp_s=timestamps[indices].astype("datetime64[s]").astype(np.int64),
        latitude=arrays["latitude_deg_north"][indices[:1]],
        longitude=arrays["longitude_deg_east"][indices[:1]],
    )
    completed = subprocess.run(
        [
            sys.executable,
            __file__,
            "--worker-components" if include_components else "--worker-direct",
            str(input_path),
            str(output_path),
        ],
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0 or not output_path.is_file():
        return None
    names = ("direct_c",)
    if include_components:
        names += (
            "globe_c",
            "wet_c",
            "humidity",
            "air_vapour_pressure_hpa",
            "cosine",
            "solar",
            "direct_fraction",
            "effective_wind",
            "pressure_hpa",
            "atmospheric_emissivity",
            "wet_saturation_hpa",
        )
    try:
        with np.load(str(output_path), allow_pickle=False) as payload:
            values = tuple(np.asarray(payload[name], dtype=np.float64) for name in names)
    except (OSError, ValueError, KeyError):
        return None
    if any(value.shape != indices.shape for value in values):
        return None
    return values


def _isolate(
    arrays, timestamps, indices, workspace: Path, outputs, stats, include_components: bool
) -> None:
    with tempfile.TemporaryDirectory(prefix="kong-worker-", dir=str(workspace)) as temporary:
        result = _invoke_once(arrays, timestamps, indices, Path(temporary), include_components)
        stats["calls"] += 1
        if result is None:
            stats["retries"] += 1
            result = _invoke_once(arrays, timestamps, indices, Path(temporary), include_components)
            stats["calls"] += 1
    if result is not None:
        for target, values in zip(outputs, result):  # noqa: B905 - target supports Python 3.8
            target[indices] = values
        return
    if indices.size == 1:
        stats["failed_rows"] += 1
        return
    stats["splits"] += 1
    midpoint = indices.size // 2
    _isolate(
        arrays,
        timestamps,
        indices[:midpoint],
        workspace,
        outputs,
        stats,
        include_components,
    )
    _isolate(
        arrays,
        timestamps,
        indices[midpoint:],
        workspace,
        outputs,
        stats,
        include_components,
    )


def _calculate_outputs(arrays, timestamps, workspace: Path, include_components: bool):
    size = timestamps.size
    output_count = 12 if include_components else 1
    outputs = [np.full(size, np.nan, dtype=np.float64) for _ in range(output_count)]
    valid = _valid_rows(arrays)
    stats = {
        "calls": 0,
        "failed_rows": int((~valid).sum()),
        "retries": 0,
        "splits": 0,
    }
    groups = defaultdict(list)
    for ordinal in np.flatnonzero(valid):
        groups[
            (
                float(arrays["latitude_deg_north"][ordinal]),
                float(arrays["longitude_deg_east"][ordinal]),
            )
        ].append(int(ordinal))
    for members in groups.values():
        indices = np.asarray(members, dtype=np.int64)
        for start in range(0, indices.size, CHUNK_ROWS):
            _isolate(
                arrays,
                timestamps,
                indices[start : start + CHUNK_ROWS],
                workspace,
                outputs,
                stats,
                include_components,
            )
    return outputs, stats


def calculate_components(arrays, timestamps, workspace: Path | None = None):
    if workspace is None:
        workspace = Path(os.environ.get("TMPDIR", "/tmp"))
    outputs, stats = _calculate_outputs(arrays, timestamps, workspace, True)
    direct, globe, wet = outputs[:3]
    evidence = tuple(outputs[3:])
    return globe, wet, direct, evidence, stats


def calculate(arrays, timestamps, workspace: Path | None = None):
    if workspace is None:
        workspace = Path(os.environ.get("TMPDIR", "/tmp"))
    outputs, stats = _calculate_outputs(arrays, timestamps, workspace, False)
    return outputs[0], stats


def _adapter_revision() -> str:
    profile = os.environ.get("HSB_WORKLOAD_PROFILE", "")
    if profile.startswith("nasa-power-"):
        return "kong-huber-pywbgt-nasa-power-native-v1"
    if profile.startswith("era5-"):
        return "kong-huber-pywbgt-era5-global-native-v1"
    return "kong-huber-pywbgt-v1.0.0-native-v1"


def main(arguments: list[str]) -> None:
    if len(arguments) != 4:
        fail("expected INPUT OUTPUT_DIR CYCLES RUN_CONFIG")
    input_path = Path(arguments[0])
    output_dir = Path(arguments[1])
    config_path = Path(arguments[3])
    try:
        cycles = int(arguments[2])
        config_content = config_path.read_bytes()
        config = json.loads(config_content)
    except (ValueError, OSError, json.JSONDecodeError):
        fail("cycles or run configuration is malformed")
    if (
        cycles < 1
        or config.get("format_version") != 3
        or config.get("operation_id") != "liljegren-outdoor-wbgt-v1"
        or config.get("target_id") != "kong-huber-pywbgt"
        or not output_dir.is_dir()
    ):
        fail("invocation or run configuration differs")
    image_id = os.environ.get("HSB_IMAGE_ID", "")
    if re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None:
        fail("image identity differs")
    if any(os.environ.get(name) != value for name, value in THREAD_ENVIRONMENT.items()):
        fail("thread environment differs")

    row_ids, arrays, timestamps = load(input_path)
    results_path = output_dir / "results.csv"
    compute_duration_ns = 0
    aggregate = {"calls": 0, "failed_rows": 0, "retries": 0, "splits": 0}
    try:
        with results_path.open("w", encoding="ascii", newline="\n") as stream:
            stream.write("cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c\n")
            for cycle in range(1, cycles + 1):
                started_ns = time.perf_counter_ns()
                values, stats = calculate(arrays, timestamps, output_dir)
                compute_duration_ns += time.perf_counter_ns() - started_ns
                for name in aggregate:
                    aggregate[name] += stats[name]
                for ordinal, pair in enumerate(
                    zip(row_ids, values),  # noqa: B905 - target supports Python 3.8
                    1,
                ):
                    row_id, value = pair
                    if np.isnan(value):
                        stream.write(f"{cycle},{row_id},{ordinal},non-convergent,\n")
                    elif not np.isfinite(value):
                        stream.write(f"{cycle},{row_id},{ordinal},non-finite,\n")
                    else:
                        stream.write(f"{cycle},{row_id},{ordinal},ok,{float(value)!r}\n")
    except OSError as error:
        fail("target execution failed: " + str(error))

    results_content = results_path.read_bytes()
    manifest = {
        "adapter_revision": _adapter_revision(),
        "cycles": cycles,
        "compute_duration_ns": compute_duration_ns,
        "failed_rows": aggregate["failed_rows"],
        "format_version": 1,
        "image_id": image_id,
        "operation_id": "liljegren-outdoor-wbgt-v1",
        "result_rows": len(row_ids) * cycles,
        "results_sha256": hashlib.sha256(results_content).hexdigest(),
        "run_configuration_sha256": hashlib.sha256(config_content).hexdigest(),
        "runtime": f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "subprocess_calls": aggregate["calls"],
        "subprocess_retries": aggregate["retries"],
        "subprocess_splits": aggregate["splits"],
        "target_commit": TARGET_COMMIT,
        "target_id": "kong-huber-pywbgt",
        "target_version": TARGET_VERSION,
        "workers": 1,
    }
    (output_dir / "adapter-report.json").write_text(
        json.dumps(manifest, ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="ascii",
    )


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] in {"--worker-components", "--worker-direct"}:
        _worker(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[1] == "--worker-components")
    else:
        main(sys.argv[1:])
