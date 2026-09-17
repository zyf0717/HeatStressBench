# SPDX-License-Identifier: Apache-2.0
"""Python process/CSV runner; target modules own all scientific interpretation.

The container dispatcher passes the same six arguments to every runtime. Performance
is timed once per cycle. Python components intentionally execute once per invocation
and are serialized for each requested cycle, preserving the pre-refactor contract.
Keep this module compatible with Kong-Huber's Python 3.8 runtime.
"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import math
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np

INPUT_HEADER = [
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


def fail(message: str) -> None:
    print(f"adapter-error: {message}", file=sys.stderr)
    raise SystemExit(2)


def parse_float(value: str, *, field: str, ordinal: int) -> float:
    try:
        parsed = float(value)
    except ValueError:
        fail(f"row {ordinal} {field} is malformed")
    if not math.isfinite(parsed):
        fail(f"row {ordinal} {field} is non-finite")
    return parsed


def read_canonical(path: Path) -> tuple[list[str], dict[str, np.ndarray], list[datetime]]:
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
    if header != INPUT_HEADER:
        fail("input header differs")

    row_ids: list[str] = []
    values = {name: [] for name in INPUT_HEADER[1:] if name != "timestamp_utc"}
    timestamps: list[datetime] = []
    seen: set[str] = set()
    try:
        for ordinal, fields in enumerate(reader, start=1):
            if len(fields) != len(INPUT_HEADER):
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
            for index, name in enumerate(INPUT_HEADER[1:], start=1):
                if name != "timestamp_utc":
                    values[name].append(parse_float(fields[index], field=name, ordinal=ordinal))
    except csv.Error:
        fail("input CSV is malformed")
    if not row_ids:
        fail("input contains no rows")

    arrays = {name: np.asarray(column, dtype=np.float64) for name, column in values.items()}
    return row_ids, arrays, timestamps


COMPONENT_HEADER = (
    "cycle_ordinal",
    "row_id",
    "row_ordinal",
    "wbgt_status",
    "wbgt_c",
    "tg_status",
    "tg_c",
    "tnwb_status",
    "tnwb_c",
)
EVIDENCE_HEADER = (
    "relative_humidity_percent",
    "air_vapour_pressure_hpa",
    "cosine_solar_zenith",
    "effective_solar_radiation_w_m2",
    "effective_direct_fraction",
    "effective_wind_speed_m_s",
    "effective_pressure_hpa",
    "atmospheric_emissivity",
    "wet_bulb_saturation_vapour_pressure_hpa",
)


def _status(value: float) -> str:
    if np.isnan(value):
        return "non-convergent"
    if not np.isfinite(value):
        return "non-finite"
    return "ok"


def _field(value: float, status: str) -> str:
    return repr(float(value)) if status == "ok" else ""


def _component_field(value: float, *, available: bool = True) -> str:
    return _field(value, _status(value)) if available else ""


def load_target():
    spec = importlib.util.spec_from_file_location(
        "target_adapter", Path(__file__).with_name("adapter.py")
    )
    target = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(target)
    return target


def main(arguments=None):
    arguments = sys.argv[1:] if arguments is None else arguments
    if len(arguments) != 6:
        fail("expected INPUT OUTPUT_DIR TARGET PURPOSE CYCLES RUN_CONFIG")
    input_text, output_text, target_id, purpose, cycles_text, config_text = arguments
    input_path, output_dir, config_path = map(Path, (input_text, output_text, config_text))
    try:
        cycles = int(cycles_text)
        config_content = config_path.read_bytes()
        config = json.loads(config_content)
    except (ValueError, OSError):
        fail("cycles or run configuration is malformed")
    if (
        cycles < 1
        or not isinstance(config, dict)
        or config.get("format_version") != 3
        or config.get("operation_id") != "liljegren-outdoor-wbgt-v1"
        or config.get("target_id") != target_id
        or purpose not in {"performance", "comparison", "decomposition"}
        or not output_dir.is_dir()
    ):
        fail("invocation or run configuration differs")
    image_id = os.environ.get("HSB_IMAGE_ID", "")
    if re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None:
        fail("image identity differs")
    target = load_target()
    if target_id != target.TARGET_ID:
        fail("target module differs")
    workload = target.prepare(input_path, config, purpose)
    row_ids = workload[0]
    evidence = purpose == "decomposition"
    result_path = output_dir / ("evidence.csv" if evidence else "results.csv")
    duration = 0
    statistics = []
    with result_path.open("w", encoding="ascii", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        if purpose == "performance":
            writer.writerow(COMPONENT_HEADER[:5])
            for cycle in range(1, cycles + 1):
                started = time.perf_counter_ns()
                calculated = target.performance(workload)
                duration += time.perf_counter_ns() - started
                values, stats = calculated
                statistics.append(stats)
                if len(values) != len(row_ids):
                    fail("target result length differs")
                for ordinal, (row_id, value) in enumerate(zip(row_ids, values), 1):  # noqa: B905
                    status = _status(value)
                    writer.writerow((cycle, row_id, ordinal, status, _field(value, status)))
        else:
            writer.writerow(COMPONENT_HEADER + (EVIDENCE_HEADER if evidence else ()))
            globe, wet, wbgt, precursors = target.components(workload, evidence)
            if not (len(row_ids) == len(globe) == len(wet) == len(wbgt)):
                fail("target component result lengths differ")
            for cycle in range(1, cycles + 1):
                for ordinal, (row_id, g, w, value) in enumerate(zip(row_ids, globe, wet, wbgt), 1):  # noqa: B905
                    statuses = tuple(_status(v) for v in (value, g, w))
                    row = (
                        cycle,
                        row_id,
                        ordinal,
                        statuses[0],
                        _field(value, statuses[0]),
                        statuses[1],
                        _field(g, statuses[1]),
                        statuses[2],
                        _field(w, statuses[2]),
                    )
                    if evidence:
                        row += tuple(
                            _component_field(
                                column[ordinal - 1], available=i != 8 or statuses[2] == "ok"
                            )
                            for i, column in enumerate(precursors)
                        )
                    writer.writerow(row)
    report = {
        "adapter_revision": target_id + "-adapter-v1",
        "cycles": cycles,
        "format_version": 1,
        "image_id": image_id,
        "operation_id": "liljegren-outdoor-wbgt-v1",
        "target_id": target_id,
        "run_configuration_sha256": hashlib.sha256(config_content).hexdigest(),
    }
    if purpose == "performance":
        report.update(target.metadata(config, statistics))
        report.update(
            compute_duration_ns=duration,
            result_rows=len(row_ids) * cycles,
            results_sha256=hashlib.sha256(result_path.read_bytes()).hexdigest(),
        )
    (output_dir / "adapter-report.json").write_text(
        json.dumps(report, separators=(",", ":"), sort_keys=True) + "\n", encoding="ascii"
    )


if __name__ == "__main__":
    main()
