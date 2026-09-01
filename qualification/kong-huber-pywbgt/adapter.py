"""Qualification adapter for Kong & Huber PyWBGT v1.0.0."""

from __future__ import annotations

import argparse
import csv
import json
import math
import resource
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import coszenith
import numpy as np
import WBGT

INPUT_HEADER = (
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
)
OUTPUT_HEADER = (
    *INPUT_HEADER,
    "relative_humidity_percent",
    "tas_k",
    "ps_pa",
    "interval_hours",
    "wind_height_m",
    "cosza",
    "coszda",
    "kong_fdir",
    "tg_c",
    "tnwb_c",
    "wbgt_c",
    "composed_wbgt_c",
    "status",
    "error_type",
    "error_message",
)
NUMERIC_INPUTS = (
    "air_temperature_c",
    "dew_point_c",
    "wind_speed_m_s",
    "solar_radiation_w_m2",
    "longitude_deg_east",
    "latitude_deg_north",
    "pressure_hpa",
    "direct_fraction",
)


@dataclass
class Statistics:
    direct_duration_ns: int = 0
    diagnostic_duration_ns: int = 0
    direct_calls: int = 0
    diagnostic_calls: int = 0
    retries: int = 0
    splits: int = 0
    failed_rows: int = 0


def bolton_relative_humidity(air_c: np.ndarray, dew_c: np.ndarray) -> np.ndarray:
    """Match HSB's canonical Bolton dew-point relative-humidity transform."""

    numerator = np.exp(17.67 * dew_c / (dew_c + 243.5))
    denominator = np.exp(17.67 * air_c / (air_c + 243.5))
    return np.clip(100.0 * numerator / denominator, 0.0, 100.0)


def _cube(values: np.ndarray) -> np.ndarray:
    return np.ascontiguousarray(values, dtype=np.float64).reshape((-1, 1, 1))


def _calculate_chunk(
    records: list[dict[str, object]],
    interval_hours: float,
    is2mwind: bool,
    stats: Statistics,
    documented_cosine_sentinel: bool,
    use_input_direct_fraction: bool,
) -> list[dict[str, object]]:
    dates = np.asarray([record["timestamp_utc"] for record in records], dtype="datetime64[s]")
    latitude = np.ascontiguousarray(
        [[math.radians(float(records[0]["latitude_deg_north"]))]], dtype=np.float64
    )
    longitude = np.ascontiguousarray(
        [[math.radians(float(records[0]["longitude_deg_east"]))]], dtype=np.float64
    )
    cza = np.ascontiguousarray(coszenith.cosza(dates, latitude, longitude, interval_hours))
    czda = np.ascontiguousarray(coszenith.coszda(dates, latitude, longitude, interval_hours))
    solver_cosine = (
        np.ascontiguousarray(np.where(czda <= 0.0, -0.5, czda))
        if documented_cosine_sentinel
        else czda
    )
    air_c = np.asarray([record["air_temperature_c"] for record in records], dtype=np.float64)
    dew_c = np.asarray([record["dew_point_c"] for record in records], dtype=np.float64)
    tas = _cube(air_c + 273.15)
    humidity = _cube(bolton_relative_humidity(air_c, dew_c))
    pressure = _cube(
        np.asarray([record["pressure_hpa"] for record in records], dtype=np.float64) * 100.0
    )
    wind = _cube(np.asarray([record["wind_speed_m_s"] for record in records], dtype=np.float64))
    solar = _cube(
        np.asarray([record["solar_radiation_w_m2"] for record in records], dtype=np.float64)
    )
    direct_fraction = (
        _cube(np.asarray([record["direct_fraction"] for record in records], dtype=np.float64))
        if use_input_direct_fraction
        else np.ascontiguousarray(WBGT.fdir(cza, solver_cosine, solar, dates))
    )

    started = time.perf_counter_ns()
    direct = np.asarray(
        WBGT.WBGT_Liljegren(
            tas, humidity, pressure, wind, solar, direct_fraction, solver_cosine, is2mwind
        )
    ).reshape(-1)
    stats.direct_duration_ns += time.perf_counter_ns() - started
    stats.direct_calls += 1

    started = time.perf_counter_ns()
    globe = np.asarray(
        WBGT.Tg_Liljegren(
            tas, humidity, pressure, wind, solar, direct_fraction, solver_cosine, is2mwind
        )
    ).reshape(-1)
    wet = np.asarray(
        WBGT.Tnwb_Liljegren(
            tas, humidity, pressure, wind, solar, direct_fraction, solver_cosine, is2mwind
        )
    ).reshape(-1)
    stats.diagnostic_duration_ns += time.perf_counter_ns() - started
    stats.diagnostic_calls += 2

    results = []
    for ordinal, record in enumerate(records):
        tg_c = float(globe[ordinal] - 273.15)
        tnwb_c = float(wet[ordinal] - 273.15)
        wbgt_c = float(direct[ordinal] - 273.15)
        composed_c = float(0.7 * wet[ordinal] + 0.2 * globe[ordinal] + 0.1 * tas[ordinal, 0, 0] - 273.15)
        finite = all(
            math.isfinite(value)
            for value in (
                float(cza[ordinal, 0, 0]),
                float(czda[ordinal, 0, 0]),
                float(direct_fraction[ordinal, 0, 0]),
                tg_c,
                tnwb_c,
                wbgt_c,
                composed_c,
            )
        )
        results.append(
            {
                **record,
                "relative_humidity_percent": float(humidity[ordinal, 0, 0]),
                "tas_k": float(tas[ordinal, 0, 0]),
                "ps_pa": float(pressure[ordinal, 0, 0]),
                "interval_hours": interval_hours,
                "wind_height_m": 2 if is2mwind else 10,
                "cosza": float(cza[ordinal, 0, 0]),
                "coszda": float(czda[ordinal, 0, 0]),
                "kong_fdir": float(direct_fraction[ordinal, 0, 0]),
                "tg_c": tg_c,
                "tnwb_c": tnwb_c,
                "wbgt_c": wbgt_c,
                "composed_wbgt_c": composed_c,
                "status": "ok" if finite else "non-finite",
                "error_type": "" if finite else "NonFiniteResult",
                "error_message": "" if finite else "target returned a non-finite value",
            }
        )
    return results


def _failed(record: dict[str, object], interval_hours: float, is2mwind: bool, error: Exception):
    return {
        **record,
        "relative_humidity_percent": "",
        "tas_k": "",
        "ps_pa": "",
        "interval_hours": interval_hours,
        "wind_height_m": 2 if is2mwind else 10,
        "cosza": "",
        "coszda": "",
        "kong_fdir": "",
        "tg_c": "",
        "tnwb_c": "",
        "wbgt_c": "",
        "composed_wbgt_c": "",
        "status": "target-error",
        "error_type": type(error).__name__,
        "error_message": str(error),
    }


def _isolated(
    records: list[dict[str, object]],
    interval_hours: float,
    is2mwind: bool,
    stats: Statistics,
    documented_cosine_sentinel: bool,
    use_input_direct_fraction: bool,
) -> list[dict[str, object]]:
    try:
        return _calculate_chunk(
            records,
            interval_hours,
            is2mwind,
            stats,
            documented_cosine_sentinel,
            use_input_direct_fraction,
        )
    except Exception:
        stats.retries += 1
        try:
            return _calculate_chunk(
                records,
                interval_hours,
                is2mwind,
                stats,
                documented_cosine_sentinel,
                use_input_direct_fraction,
            )
        except Exception as error:
            if len(records) == 1:
                stats.failed_rows += 1
                return [_failed(records[0], interval_hours, is2mwind, error)]
            stats.splits += 1
            split = len(records) // 2
            return _isolated(
                records[:split],
                interval_hours,
                is2mwind,
                stats,
                documented_cosine_sentinel,
                use_input_direct_fraction,
            ) + _isolated(
                records[split:],
                interval_hours,
                is2mwind,
                stats,
                documented_cosine_sentinel,
                use_input_direct_fraction,
            )


def calculate(
    records: list[dict[str, object]],
    interval_hours: float,
    is2mwind: bool,
    chunk_size: int,
    documented_cosine_sentinel: bool = False,
    use_input_direct_fraction: bool = False,
) -> tuple[list[dict[str, object]], Statistics]:
    stats = Statistics()
    grouped: dict[tuple[float, float], list[tuple[int, dict[str, object]]]] = defaultdict(list)
    results: list[dict[str, object] | None] = [None] * len(records)
    for ordinal, record in enumerate(records):
        numeric = [float(record[field]) for field in NUMERIC_INPUTS]
        error = None
        if not all(math.isfinite(value) for value in numeric):
            error = ValueError("input contains a non-finite numeric value")
        elif float(record["dew_point_c"]) > float(record["air_temperature_c"]):
            error = ValueError("dew point exceeds air temperature")
        elif float(record["wind_speed_m_s"]) < 0 or float(record["solar_radiation_w_m2"]) < 0:
            error = ValueError("wind or solar radiation is negative")
        elif float(record["pressure_hpa"]) <= 0:
            error = ValueError("pressure is not positive")
        if error is not None:
            stats.failed_rows += 1
            results[ordinal] = _failed(record, interval_hours, is2mwind, error)
            continue
        key = (float(record["latitude_deg_north"]), float(record["longitude_deg_east"]))
        grouped[key].append((ordinal, record))

    for members in grouped.values():
        for start in range(0, len(members), chunk_size):
            portion = members[start : start + chunk_size]
            calculated = _isolated(
                [record for _, record in portion],
                interval_hours,
                is2mwind,
                stats,
                documented_cosine_sentinel,
                use_input_direct_fraction,
            )
            for (ordinal, _), result in zip(portion, calculated):  # noqa: B905 - Python 3.8
                results[ordinal] = result
    assert all(result is not None for result in results)
    return [result for result in results if result is not None], stats


def load(path: Path) -> list[dict[str, object]]:
    with path.open(encoding="ascii", newline="") as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames or ()) != INPUT_HEADER:
            raise ValueError("input header differs")
        records: list[dict[str, object]] = []
        for row in reader:
            parsed: dict[str, object] = dict(row)
            for field in NUMERIC_INPUTS:
                parsed[field] = float(row[field])
            records.append(parsed)
    if not records or len({record["row_id"] for record in records}) != len(records):
        raise ValueError("input rows are empty or duplicated")
    return records


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("metadata", type=Path)
    parser.add_argument("--interval-hours", type=float, default=1.0)
    parser.add_argument("--wind-height-m", type=int, choices=(2, 10), default=10)
    parser.add_argument("--chunk-size", type=int, default=4096)
    parser.add_argument(
        "--cosine-policy", choices=("raw", "documented-sentinel"), default="raw"
    )
    parser.add_argument(
        "--direct-fraction-policy", choices=("native", "input"), default="native"
    )
    arguments = parser.parse_args()
    if arguments.interval_hours <= 0 or arguments.chunk_size < 1:
        raise SystemExit("interval and chunk size must be positive")
    records = load(arguments.input)
    started = time.perf_counter_ns()
    results, stats = calculate(
        records,
        arguments.interval_hours,
        arguments.wind_height_m == 2,
        arguments.chunk_size,
        arguments.cosine_policy == "documented-sentinel",
        arguments.direct_fraction_policy == "input",
    )
    wall_ns = time.perf_counter_ns() - started
    with arguments.output.open("w", encoding="ascii", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=OUTPUT_HEADER, lineterminator="\n")
        writer.writeheader()
        writer.writerows(results)
    status_counts: dict[str, int] = defaultdict(int)
    for result in results:
        status_counts[str(result["status"])] += 1
    metadata = {
        "chunk_size": arguments.chunk_size,
        "cosine_policy": arguments.cosine_policy,
        "diagnostic_calls": stats.diagnostic_calls,
        "diagnostic_duration_ns": stats.diagnostic_duration_ns,
        "direct_calls": stats.direct_calls,
        "direct_duration_ns": stats.direct_duration_ns,
        "direct_fraction_policy": arguments.direct_fraction_policy,
        "failed_rows": stats.failed_rows,
        "interval_hours": arguments.interval_hours,
        "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        "retries": stats.retries,
        "row_count": len(results),
        "splits": stats.splits,
        "status_counts": dict(sorted(status_counts.items())),
        "wall_duration_ns": wall_ns,
        "wind_height_m": arguments.wind_height_m,
    }
    arguments.metadata.write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="ascii"
    )


if __name__ == "__main__":
    main()
