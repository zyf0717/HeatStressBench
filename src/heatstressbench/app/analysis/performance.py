"""WBGT result validation for performance runs."""

from __future__ import annotations

import json
import random
import statistics
from pathlib import Path

from heatstressbench.app.contracts import PERFORMANCE_REPORT_SCHEMA_ID
from heatstressbench.errors import RunError
from heatstressbench.framework.execution import cyclic_orders
from heatstressbench.framework.records import sha256_file

BOOTSTRAP_RESAMPLES = 10_000
BOOTSTRAP_SEED = 20260730


def summarize_performance(
    *,
    targets: tuple[str, ...],
    rounds: int,
    observations: list[dict[str, object]],
    logical_evaluations: int,
) -> dict[str, object]:
    """Validate a cyclic schedule and summarize measured target durations."""

    schedule = cyclic_orders(targets, rounds)
    expected = [target for order in schedule for target in order]
    actual = [item.get("target") for item in observations]
    durations = [item.get("native_duration_ns") for item in observations]
    if (
        actual != expected
        or len(durations) != len(expected)
        or any(
            not isinstance(item, int) or isinstance(item, bool) or item <= 0 for item in durations
        )
        or logical_evaluations < 1
    ):
        raise RunError("performance observations do not match the cyclic schedule")
    timing = {}
    for target in targets:
        samples = [
            item["native_duration_ns"] / 1e9
            for item in observations
            if item.get("target") == target
        ]
        mean = statistics.mean(samples)
        generator = random.Random(BOOTSTRAP_SEED)
        bootstrap = sorted(
            statistics.mean(generator.choice(samples) for _ in samples)
            for _ in range(BOOTSTRAP_RESAMPLES)
        )
        timing[target] = {
            "bootstrap_95_percent": [f"{bootstrap[249]:.9f}", f"{bootstrap[9749]:.9f}"],
            "maximum_seconds": f"{max(samples):.9f}",
            "mean_seconds": f"{mean:.9f}",
            "mean_throughput_evaluations_per_second": (f"{logical_evaluations / mean:.6f}"),
            "median_seconds": f"{statistics.median(samples):.9f}",
            "minimum_seconds": f"{min(samples):.9f}",
            "samples_seconds": [f"{sample:.9f}" for sample in samples],
        }
    return {
        "primary_timing": "native-compute",
        "schedule": [list(order) for order in schedule],
        "timing": timing,
        "uncertainty": (
            f"deterministic {BOOTSTRAP_RESAMPLES}-resample percentile bootstrap of mean; "
            f"seed {BOOTSTRAP_SEED}"
        ),
    }


def validate_wbgt_performance_output(
    output: Path, target: str, expected_rows: int, cycles: int
) -> dict[str, object]:
    manifest_path = output / "result-manifest.json"
    results_path = output / "performance-report.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    report = json.loads(results_path.read_text(encoding="utf-8"))
    digest = sha256_file(results_path)
    if (
        manifest.get("target_id") != target
        or manifest.get("cycles") != cycles
        or manifest.get("result_rows") != expected_rows
        or manifest.get("results_sha256") != digest
        or manifest.get("format_version") != 3
        or manifest.get("results_schema_id") != PERFORMANCE_REPORT_SCHEMA_ID
        or report.get("schema_id") != PERFORMANCE_REPORT_SCHEMA_ID
        or report.get("target_id") != target
        or report.get("cycles") != cycles
        or report.get("logical_evaluations") != expected_rows
    ):
        raise RunError(f"{target}: result identity differs")
    statuses = report.get("statuses")
    native_duration_ns = report.get("compute_duration_ns")
    if (
        statuses != {"ok": expected_rows}
        or not isinstance(native_duration_ns, int)
        or isinstance(native_duration_ns, bool)
        or native_duration_ns < 0
    ):
        raise RunError(f"{target}: successful result coverage differs")
    return {
        "manifest_sha256": sha256_file(manifest_path),
        "native_duration_ns": native_duration_ns,
        "result_bytes": results_path.stat().st_size,
        "result_digest": report["result_digest"],
        "results_sha256": digest,
        "results_schema_id": report["schema_id"],
        "statuses": statuses,
    }
