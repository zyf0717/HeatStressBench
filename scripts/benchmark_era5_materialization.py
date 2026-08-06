#!/usr/bin/env python3
"""Benchmark one production ERA5 shard materialization without container execution."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import statistics
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from heatstressbench.app.data.sharded import (
    MaterializedShard,
    ShardedDatasetAdapter,
    adapter_for_manifest,
)
from heatstressbench.app.provenance import resolve_source_identity
from heatstressbench.errors import HeatStressBenchError

SCHEMA_ID = "hsb-era5-materialization-benchmark-v1"
DEFAULT_MAXIMUM_ROWS = 1_000_000
EXPECTED_PHYSICAL_WORKLOADS = 4
EXPECTED_MATERIALIZATION_TIMINGS = {
    "coverage_validation_ns",
    "csv_close_ns",
    "csv_setup_ns",
    "csv_write_ns",
    "identity_finalize_ns",
    "invariant_preparation_ns",
    "numeric_formatting_ns",
    "projection_assembly_ns",
    "source_read_ns",
    "total_ns",
    "vector_transform_ns",
    "workload_hash_chmod_ns",
}


def _seconds(start_ns: int) -> float:
    return (time.perf_counter_ns() - start_ns) / 1_000_000_000


def _emit_timing(phase: str, duration_s: float, *, run_ordinal: int | None = None) -> None:
    run = "" if run_ordinal is None else f" run={run_ordinal}"
    print(f"timing phase={phase}{run} duration_s={duration_s:.9f}", file=sys.stderr, flush=True)


def _physical_workloads(materialized: MaterializedShard, output: Path) -> list[dict[str, object]]:
    physical: dict[Path, dict[str, object]] = {}
    for target, workload in sorted(materialized.targets.items()):
        path = workload.path.resolve(strict=True)
        if (
            not path.is_relative_to(output.resolve())
            or workload.row_count != materialized.row_count
        ):
            raise RuntimeError(f"materialized workload differs: {target}")
        current = physical.setdefault(
            path,
            {
                "bytes": path.stat().st_size,
                "path": path.name,
                "sha256": workload.sha256,
                "targets": [],
            },
        )
        if current["sha256"] != workload.sha256:
            raise RuntimeError(f"shared materialized workload identity differs: {target}")
        targets = current["targets"]
        assert isinstance(targets, list)
        targets.append(target)
    if len(physical) != EXPECTED_PHYSICAL_WORKLOADS:
        raise RuntimeError(
            f"expected {EXPECTED_PHYSICAL_WORKLOADS} physical workloads, got {len(physical)}"
        )
    return sorted(physical.values(), key=lambda item: str(item["path"]))


def _materialize_once(
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shard: object,
    work_root: Path,
    *,
    keep_output: bool,
    run_ordinal: int,
) -> dict[str, object]:
    shard_id = adapter.shard_id(shard)
    phase_started = time.perf_counter_ns()
    workspace = Path(
        tempfile.mkdtemp(prefix=f"hsb-era5-materialization-{shard_id}-", dir=work_root)
    )
    workspace_creation_duration = _seconds(phase_started)
    output = workspace / "workloads"
    completed = False
    run: dict[str, object] | None = None
    cleanup_duration: float | None = None
    try:
        started = time.perf_counter_ns()
        materialized = adapter.materialize_target_shards(dataset, shard, output)
        duration = _seconds(started)
        if set(materialized.operational_timings_ns) != EXPECTED_MATERIALIZATION_TIMINGS or any(
            not isinstance(value, int) or isinstance(value, bool) or value < 0
            for value in materialized.operational_timings_ns.values()
        ):
            raise RuntimeError("ERA5 materialization phase timings differ")
        phase_started = time.perf_counter_ns()
        workloads = _physical_workloads(materialized, output)
        output_bytes = sum(int(item["bytes"]) for item in workloads)
        inspection_duration = _seconds(phase_started)
        completed = True
        phase_timings_s = {
            name.removesuffix("_ns"): value / 1_000_000_000
            for name, value in sorted(materialized.operational_timings_ns.items())
        }
        attributed_duration = sum(
            value for name, value in phase_timings_s.items() if name != "total"
        )
        run = {
            "accepted_rows": materialized.row_count,
            "accepted_rows_per_second": materialized.row_count / duration,
            "adapter_wrapper_overhead_s": max(0.0, duration - phase_timings_s["total"]),
            "candidate_rows": materialized.row_count + materialized.rejected_rows,
            "candidate_rows_per_second": (materialized.row_count + materialized.rejected_rows)
            / duration,
            "cleanup_duration_s": cleanup_duration,
            "duration_s": duration,
            "materialization_sha256": materialized.materialization_sha256,
            "materialization_unattributed_s": max(
                0.0, phase_timings_s["total"] - attributed_duration
            ),
            "output_bytes": output_bytes,
            "output_mib": output_bytes / (1024 * 1024),
            "phase_timings_ns": dict(sorted(materialized.operational_timings_ns.items())),
            "phase_timings_s": phase_timings_s,
            "physical_workloads": workloads,
            "rejected_rows": materialized.rejected_rows,
            "rejection_counts": materialized.rejection_counts,
            "result_inspection_duration_s": inspection_duration,
            "row_ids_sha256": materialized.row_ids_sha256,
            "run_ordinal": run_ordinal,
            "workspace_creation_duration_s": workspace_creation_duration,
            "workspace": str(workspace) if keep_output else None,
        }
    finally:
        if not keep_output or not completed:
            phase_started = time.perf_counter_ns()
            shutil.rmtree(workspace, ignore_errors=True)
            cleanup_duration = _seconds(phase_started)
    if run is None:
        raise RuntimeError("ERA5 materialization did not produce a benchmark result")
    run["cleanup_duration_s"] = cleanup_duration
    _emit_timing("workspace_creation", workspace_creation_duration, run_ordinal=run_ordinal)
    for phase, duration_s in run["phase_timings_s"].items():  # type: ignore[union-attr]
        _emit_timing(str(phase), float(duration_s), run_ordinal=run_ordinal)
    _emit_timing("result_inspection", inspection_duration, run_ordinal=run_ordinal)
    if cleanup_duration is not None:
        _emit_timing("workspace_cleanup", cleanup_duration, run_ordinal=run_ordinal)
    return run


def _select_shard(
    adapter: ShardedDatasetAdapter,
    dataset: object,
    maximum_rows: int,
    shard_id: str | None,
) -> tuple[object, tuple[object, ...], float]:
    started = time.perf_counter_ns()
    shards = adapter.execution_shards(dataset, maximum_rows)
    duration = _seconds(started)
    if not shards:
        raise RuntimeError("ERA5 adapter planned no shards")
    if shard_id is None:
        return shards[0], shards, duration
    for shard in shards:
        if adapter.shard_id(shard) == shard_id:
            return shard, shards, duration
    raise RuntimeError(f"ERA5 shard is unavailable for this plan: {shard_id}")


def benchmark(args: argparse.Namespace) -> dict[str, object]:
    started_at_utc = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    dataset_path = args.dataset.resolve(strict=True)
    work_root = args.work_root.resolve()
    if work_root == dataset_path or work_root.is_relative_to(dataset_path):
        raise RuntimeError("benchmark work root cannot be inside the verified dataset")
    manifest = dataset_path / "manifest.json"
    adapter = adapter_for_manifest(manifest)
    if adapter is None:
        raise RuntimeError(f"dataset is not a supported sharded ERA5 bundle: {dataset_path}")

    print(f"Verifying dataset (excluded): {dataset_path}", file=sys.stderr, flush=True)
    verification_started = time.perf_counter_ns()
    dataset = adapter.verify_dataset(dataset_path)
    verification_duration = _seconds(verification_started)
    _emit_timing("dataset_verification", verification_duration)
    shard, shards, planning_duration = _select_shard(
        adapter, dataset, args.maximum_rows_per_shard, args.shard_id
    )
    _emit_timing("shard_planning", planning_duration)
    shard_record = adapter.shard_record(shard)

    phase_started = time.perf_counter_ns()
    work_root.mkdir(parents=True, exist_ok=True)
    work_root_setup_duration = _seconds(phase_started)
    _emit_timing("work_root_setup", work_root_setup_duration)
    runs = []
    for ordinal in range(1, args.repetitions + 1):
        print(
            f"Materializing {adapter.shard_id(shard)} ({ordinal}/{args.repetitions})",
            file=sys.stderr,
            flush=True,
        )
        runs.append(
            _materialize_once(
                adapter,
                dataset,
                shard,
                work_root,
                keep_output=args.keep_output,
                run_ordinal=ordinal,
            )
        )

    durations = [float(run["duration_s"]) for run in runs]
    phase_started = time.perf_counter_ns()
    storage = shutil.disk_usage(work_root)
    source_identity = resolve_source_identity()
    metadata_collection_duration = _seconds(phase_started)
    _emit_timing("metadata_collection", metadata_collection_duration)
    return {
        "benchmark_timings_s": {
            "dataset_verification": verification_duration,
            "metadata_collection": metadata_collection_duration,
            "shard_planning": planning_duration,
            "work_root_setup": work_root_setup_duration,
        },
        "configuration": {
            "keep_output": args.keep_output,
            "maximum_rows_per_shard": args.maximum_rows_per_shard,
            "measurement_scope": (
                "adapter materialization including NetCDF reads, NumPy transformations, "
                "four CSV writes, workload hashing, and chmod; excludes dataset verification, "
                "shard planning, result inspection, and workspace cleanup"
            ),
            "repetitions": args.repetitions,
            "selected_shard_id": adapter.shard_id(shard),
        },
        "dataset": {
            **adapter.dataset_identity(dataset),
            "path": str(dataset_path),
            "planning_duration_s": planning_duration,
            "planned_shards": len(shards),
            "verification_duration_s": verification_duration,
        },
        "environment": {
            "cpu_count": os.cpu_count(),
            "platform": platform.platform(),
            "python": platform.python_version(),
            "source": source_identity,
            "work_root": str(work_root),
            "work_root_storage": {
                "device": work_root.stat().st_dev,
                "free_bytes_after_runs": storage.free,
                "total_bytes": storage.total,
            },
        },
        "runs": runs,
        "schema_id": SCHEMA_ID,
        "shard": shard_record,
        "started_at_utc": started_at_utc,
        "summary": {
            "maximum_duration_s": max(durations),
            "mean_duration_s": statistics.fmean(durations),
            "median_duration_s": statistics.median(durations),
            "minimum_duration_s": min(durations),
        },
    }


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        description="Benchmark production ERA5 direct-CSV materialization for one shard."
    )
    result.add_argument("dataset", type=Path, help="Verified sharded ERA5 dataset bundle")
    result.add_argument(
        "--work-root",
        type=Path,
        required=True,
        help="Filesystem on which transient workload CSVs are measured",
    )
    result.add_argument(
        "--max-rows-per-shard",
        dest="maximum_rows_per_shard",
        type=int,
        default=DEFAULT_MAXIMUM_ROWS,
        help=f"Shard bound used to reproduce the campaign plan (default: {DEFAULT_MAXIMUM_ROWS})",
    )
    result.add_argument("--shard-id", help="Exact planned shard ID (default: first shard)")
    result.add_argument("--repetitions", type=int, default=1)
    result.add_argument("--keep-output", action="store_true")
    return result


def main(argv: list[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    if arguments.maximum_rows_per_shard < 24:
        parser().error("--max-rows-per-shard must be at least 24")
    if arguments.repetitions < 1:
        parser().error("--repetitions must be positive")
    try:
        result = benchmark(arguments)
    except (HeatStressBenchError, OSError, RuntimeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
