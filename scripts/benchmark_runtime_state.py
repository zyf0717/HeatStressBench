#!/usr/bin/env python3
"""Measure SQLite runtime-state checkpoint scaling."""

from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import tempfile
from argparse import Namespace
from contextlib import closing
from pathlib import Path
from time import perf_counter_ns

from heatstressbench.app.manifests import RUN_CONTRACT_VERSION
from heatstressbench.app.run import state as run_state

DEFAULT_UNITS = 20_000
DEFAULT_MAXIMUM_MEDIAN_GROWTH = 2.0
WINDOW_UNITS = 2_000


def _unit(index: int, status: str) -> dict[str, object]:
    shard = f"synthetic-{index:05d}"
    return {
        "attempts": [],
        "failure": None,
        "manifest_type": "run-state",
        "manifest_version": RUN_CONTRACT_VERSION,
        "projection": None,
        "result": None,
        "shard_id": shard,
        "status": status,
        "target_id": "benchmark",
        "verification": {"status": "succeeded"} if status == "succeeded" else None,
    }


def _summary(values: list[int], window: int) -> dict[str, float]:
    first = values[:window]
    last = values[-window:]
    return {
        "first_window_median_ns": statistics.median(first),
        "first_window_p95_ns": statistics.quantiles(first, n=20)[18],
        "last_window_median_ns": statistics.median(last),
        "last_window_p95_ns": statistics.quantiles(last, n=20)[18],
        "median_growth_ratio": statistics.median(last) / max(1, statistics.median(first)),
    }


def _timing_sums(root: Path) -> dict[str, int]:
    result = {"state_checkpoint_write": 0, "unit_checkpoint_write": 0}
    for line in (root / "operational-timings.jsonl").read_text().splitlines():
        event = json.loads(line)
        phase = event.get("phase")
        if phase in result:
            result[str(phase)] += int(event["duration_ns"])
    return result


def benchmark(arguments: Namespace) -> dict[str, object]:
    units = int(arguments.units)
    maximum_growth = float(arguments.maximum_median_growth)
    if units < 2 or maximum_growth <= 0:
        raise ValueError("units and maximum median growth must be positive")
    window = min(WINDOW_UNITS, max(2, units // 10))
    with tempfile.TemporaryDirectory(prefix="hsb-runtime-state-") as temporary:
        root = Path(temporary)
        wall_started = perf_counter_ns()
        run_state.initialize(root, "run-state-benchmark")
        insert_latencies: list[int] = []
        update_latencies: list[int] = []
        with run_state.keepalive(root):
            for index in range(units):
                key = f"synthetic-{index:05d}::benchmark"
                started = perf_counter_ns()
                run_state.transition_unit(
                    root, key, _unit(index, "succeeded"), expected_status=None
                )
                insert_latencies.append(perf_counter_ns() - started)
            for index in range(units):
                key = f"synthetic-{index:05d}::benchmark"
                started = perf_counter_ns()
                run_state.transition_unit(
                    root,
                    key,
                    _unit(index, "succeeded"),
                    expected_status="succeeded",
                )
                update_latencies.append(perf_counter_ns() - started)
        query_started = perf_counter_ns()
        counts = run_state.unit_counts(root)
        status_query_ns = perf_counter_ns() - query_started
        query_started = perf_counter_ns()
        incomplete = run_state.incomplete_units(root)
        incomplete_query_ns = perf_counter_ns() - query_started
        wall_ns = perf_counter_ns() - wall_started
        path = root / run_state.STATE_FILENAME
        with closing(sqlite3.connect(path)) as connection:
            status_plan = connection.execute(
                "EXPLAIN QUERY PLAN SELECT status, COUNT(*) FROM units GROUP BY status"
            ).fetchall()
            incomplete_plan = connection.execute(
                "EXPLAIN QUERY PLAN SELECT unit_key FROM units INDEXED BY units_verified_idx "
                "WHERE verified=0 AND status='succeeded'"
            ).fetchall()
        insert = _summary(insert_latencies, window)
        update = _summary(update_latencies, window)
        accepted = (
            units >= DEFAULT_UNITS
            and len(insert_latencies) + len(update_latencies) >= 40_000
            and insert["median_growth_ratio"] <= maximum_growth
            and counts == {"failed": 0, "running": 0, "succeeded": units}
            and not incomplete
        )
        result: dict[str, object] = {
            "accepted": accepted,
            "database_bytes": path.stat().st_size,
            "flatness_basis": "first-versus-last insertion window while cardinality grows",
            "incomplete_query_ns": incomplete_query_ns,
            "insert_latency": insert,
            "maximum_median_growth": maximum_growth,
            "query_plans": {
                "incomplete": [str(row) for row in incomplete_plan],
                "status": [str(row) for row in status_plan],
            },
            "state_checkpoint_sums_ns": _timing_sums(root),
            "status_query_ns": status_query_ns,
            "transitions": len(insert_latencies) + len(update_latencies),
            "units": units,
            "update_latency": update,
            "wall_ns": wall_ns,
        }
        if bool(arguments.enforce) and not accepted:
            raise RuntimeError(f"runtime-state benchmark acceptance failed: {result}")
        return result


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--units", type=int, default=DEFAULT_UNITS)
    result.add_argument(
        "--maximum-median-growth",
        type=float,
        default=DEFAULT_MAXIMUM_MEDIAN_GROWTH,
    )
    result.add_argument("--no-enforce", action="store_false", dest="enforce")
    result.set_defaults(enforce=True)
    return result


def main() -> int:
    result = benchmark(parser().parse_args())
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
