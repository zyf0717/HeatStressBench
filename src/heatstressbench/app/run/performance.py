"""Performance execution on the resolved run manifest and aggregate state model."""

from __future__ import annotations

import csv
import shutil
import tempfile
import uuid
from pathlib import Path

from heatstressbench.app import provenance
from heatstressbench.app.analysis.performance import (
    summarize_performance,
    validate_wbgt_performance_output,
)
from heatstressbench.app.data.sharded import (
    PreparedDataset,
    ShardedDatasetAdapter,
    effective_wind_heights,
)
from heatstressbench.app.provenance import (
    capture_dirty_patch,
    capture_source_identity,
    require_execution_source,
)
from heatstressbench.app.run.common import now, write_manifest
from heatstressbench.app.run.engine.planning import (
    DEFAULT_MAXIMUM_ROWS_PER_SHARD,
    MANIFEST_VERSION,
    configured_targets,
    date_range,
    execution_shards,
)
from heatstressbench.app.run.state import initialize, read, set_phase, unit, write_unit
from heatstressbench.app.targets.capabilities import ResolvedTargetConfiguration
from heatstressbench.errors import RunError
from heatstressbench.framework.execution import (
    common_timeout,
    container_command,
    cyclic_orders,
    remove_tree,
    run_process,
)
from heatstressbench.framework.records import atomic_write, canonical_json, sha256_file

CALIBRATION_TIMEOUT_SECONDS = 7_200


def _append_csv(source: Path, destination: Path, *, first: bool) -> None:
    with source.open("rb") as input_stream, destination.open("ab") as output_stream:
        header = input_stream.readline()
        if not header:
            raise RunError(f"projected performance workload is empty: {source}")
        if first:
            output_stream.write(header)
        else:
            expected = destination.open("rb").readline()
            if header != expected:
                raise RunError("projected performance workload headers differ")
        shutil.copyfileobj(input_stream, output_stream)


def _materialize_workloads(
    adapter: ShardedDatasetAdapter,
    dataset: object,
    maximum_rows: int,
    target_order: tuple[str, ...],
    wind_heights: dict[str, int],
    output: Path,
) -> tuple[dict[str, dict[str, object]], list[dict[str, object]]]:
    shards = execution_shards(adapter, dataset, maximum_rows)
    output.mkdir(parents=True)
    records = {target: {"path": output / f"{target}.csv", "rows": 0} for target in target_order}
    shard_records: list[dict[str, object]] = []
    for index, shard in enumerate(shards):
        temporary = output / f"shard-{index + 1:04d}"
        materialized = adapter.materialize_target_shards(
            dataset, shard, temporary, target_order, wind_heights
        )
        shard_records.append(adapter.shard_record(shard))
        for target in target_order:
            projected = materialized.targets.get(target)
            if projected is None:
                raise RunError(f"projected performance workload is unavailable: {target}")
            path = records[target]["path"]
            assert isinstance(path, Path)
            _append_csv(projected.path, path, first=index == 0)
            records[target]["rows"] = int(records[target]["rows"]) + projected.row_count
        remove_tree(temporary)
    for target, record in records.items():
        path = record["path"]
        assert isinstance(path, Path)
        record["sha256"] = sha256_file(path)
        record["target"] = target
    return records, shard_records


def _configuration_paths(
    output: Path, configurations: dict[str, ResolvedTargetConfiguration]
) -> None:
    for target, configuration in configurations.items():
        destination = output / "targets" / f"{target}.json"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(configuration.content)
        destination.chmod(0o444)


def prepare(
    dataset: PreparedDataset,
    output: Path,
    images: dict[str, dict[str, object]],
    *,
    target_order: tuple[str, ...],
    wind_heights: dict[str, int] | None = None,
    rounds: int,
    warmup_rounds: int,
    cycles: int,
    cpu: int | None,
    timeout: int | None,
    maximum_rows_per_shard: int,
    input_bytes: bytes | None,
    dataset_availability: str,
    expected_targets: dict[str, object] | None = None,
    expected_workloads: dict[str, object] | None = None,
    dataset_metadata: dict[str, object] | None = None,
    maximum_workers: int = 1,
    maximum_materializers: int = 1,
) -> dict[str, object]:
    """Resolve all performance identities and write the immutable manifest once."""

    if not isinstance(dataset, PreparedDataset):
        raise RunError("performance preparation requires a prepared dataset")
    if output.exists() or output.is_symlink():
        raise RunError(f"run output already exists: {output}")
    if rounds < 1 or warmup_rounds < 0 or cycles < 1:
        raise RunError("performance rounds, warmups, and cycles are invalid")
    if cpu is not None and (isinstance(cpu, bool) or not isinstance(cpu, int) or cpu < 0):
        raise RunError("performance CPU affinity is invalid")
    if timeout is not None and (
        isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1
    ):
        raise RunError("performance timeout must be positive")
    adapter = dataset.adapter
    verified = dataset.value
    dataset_path = dataset.root
    selected_range = date_range(dataset.start, dataset.end)
    resolved_wind_heights = effective_wind_heights(target_order, wind_heights)
    target_records, configurations = configured_targets(
        images,
        adapter.configuration_variant,
        target_order,
        expected_targets,
        execution_mode="performance",
        wind_heights=resolved_wind_heights,
    )
    staging = Path(tempfile.mkdtemp(prefix="hsb-performance-resolve-", dir=output.parent))
    try:
        workloads, shard_order = _materialize_workloads(
            adapter,
            verified,
            maximum_rows_per_shard,
            target_order,
            resolved_wind_heights,
            staging / "workloads",
        )
        workload_manifest = {
            target: {"rows": record["rows"], "sha256": record["sha256"]}
            for target, record in workloads.items()
        }
        if expected_workloads is not None and workload_manifest != expected_workloads:
            raise RunError("resolved rerun performance workload identity differs")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.mkdir()
        try:
            source_identity = capture_dirty_patch(
                capture_source_identity(provenance.resolve_source_identity), output
            )
            require_execution_source(
                source_identity, root=output, resolver=provenance.resolve_source_identity
            )
            input_record = None
            if input_bytes is not None:
                input_path = output / "input.yaml"
                input_path.write_bytes(input_bytes)
                input_path.chmod(0o444)
                input_record = {"path": "input.yaml", "sha256": sha256_file(input_path)}
            _configuration_paths(output, configurations)
            shutil.copytree(dataset_path, output / "dataset")
            dataset_record = dict(dataset.identity)
            dataset_record.update(dataset_metadata or {})
            dataset_record["source_path"] = "dataset"
            dataset_record["verification"] = dataset.verification
            run_id = f"run-{uuid.uuid4().hex}"
            manifest: dict[str, object] = {
                "analysis": {"pairwise": False},
                "created_at_utc": now(),
                "dataset": dataset_record,
                "execution": {
                    "cycles": cycles,
                    "date_range": selected_range,
                    "performance": {
                        "calibration_timeout_seconds": CALIBRATION_TIMEOUT_SECONDS,
                        "cpu": cpu,
                        "rounds": rounds,
                        "timeout_policy": (
                            {"kind": "explicit", "seconds": timeout}
                            if timeout is not None
                            else {"kind": "calibrated", "minimum_seconds": 300, "multiplier": 5}
                        ),
                        "warmup_rounds": warmup_rounds,
                    },
                    "shard_order": shard_order,
                    "target_order": list(target_order),
                    "wind_height_m": resolved_wind_heights,
                    "workloads": workload_manifest,
                    "result_format": "csv",
                    "result_schema_id": "hsb-performance-observations-v1",
                },
                "heatstressbench": source_identity,
                "id": run_id,
                "input": input_record,
                "manifest_type": "run",
                "manifest_version": MANIFEST_VERSION,
                "metric": {"id": "wbgt", "operation_id": "liljegren-outdoor-wbgt-v1"},
                "mode": "performance",
                "reproduction": {
                    "dataset": dataset_availability,
                    "format_version": 1,
                    "runtime_images": "external-content-addressed",
                    "upstream_sources": "external-identified",
                },
                "scheduler": {
                    "maximum_materializers": maximum_materializers,
                    "maximum_workers": maximum_workers,
                    "mode": "cyclic-target-order",
                    "timings": "measured-container-runtime",
                },
                "targets": target_records,
            }
            write_manifest(output / "run-manifest.json", manifest)
            initialize(output, run_id)
            return manifest
        except BaseException:
            remove_tree(output)
            raise
    finally:
        remove_tree(staging)


def _attempt(root: Path, key: str, target: str, kind: str, ordinal: int) -> dict[str, object]:
    previous = unit(root, key)
    attempts = [] if previous is None else previous.get("attempts")
    if not isinstance(attempts, list):
        raise RunError(f"performance attempt history differs: {key}")
    if attempts and isinstance(attempts[-1], dict) and attempts[-1].get("completed_at_utc") is None:
        attempts[-1]["completed_at_utc"] = now()
        attempts[-1]["failure"] = "execution interrupted before attempt completion"
    attempt = {
        "completed_at_utc": None,
        "failure": None,
        "ordinal": len(attempts) + 1,
        "started_at_utc": now(),
    }
    attempts.append(attempt)
    value = {
        "attempts": attempts,
        "failure": None,
        "kind": kind,
        "ordinal": ordinal,
        "result": None,
        "status": "running",
        "target_id": target,
    }
    write_unit(root, key, value)
    return value


def _invoke(
    root: Path,
    manifest: dict[str, object],
    workloads: dict[str, dict[str, object]],
    *,
    kind: str,
    ordinal: int,
    target: str,
    timeout: int,
    cpu: int | None,
) -> dict[str, object]:
    key = f"performance::{kind}::{ordinal:04d}::{target}"
    previous = unit(root, key)
    if isinstance(previous, dict) and previous.get("status") == "succeeded":
        result = previous.get("result")
        if isinstance(result, dict):
            return result
        raise RunError(f"performance result state differs: {key}")
    state = _attempt(root, key, target, kind, ordinal)
    attempt = state["attempts"][-1]  # type: ignore[index]
    targets = manifest["targets"]
    assert isinstance(targets, dict)
    target_record = targets[target]
    assert isinstance(target_record, dict)
    image = target_record["image"]
    assert isinstance(image, dict)
    workload = workloads[target]["path"]
    assert isinstance(workload, Path)
    execution = manifest["execution"]
    assert isinstance(execution, dict)
    cycles = int(execution["cycles"])
    row_count = int(workloads[target]["rows"])
    temporary = Path(tempfile.mkdtemp(prefix=f"hsb-{kind}-{target}-", dir=root / "diagnostics"))
    output = temporary / "output"
    output.mkdir(mode=0o777)
    output.chmod(0o777)
    name = f"hsb-{kind[:4]}-{ordinal:03d}-{target}-{uuid.uuid4().hex[:6]}"
    log_path = root / "logs" / "performance" / kind / f"{ordinal:03d}-{target}.log"
    attempt["log_path"] = log_path.relative_to(root).as_posix()  # type: ignore[index]
    write_unit(root, key, state)
    try:
        measurement = run_process(
            container_command(
                image=str(image["resolved_id"]),
                image_id=str(image["resolved_id"]),
                workload=workload,
                output=output,
                run_config=root / "targets" / f"{target}.json",
                cycles=cycles,
                name=name,
                cpu=cpu,
            ),
            timeout,
            name,
            log_path=log_path,
        )
        record: dict[str, object] = {
            "cleanup_returncode": measurement.cleanup_returncode,
            "duration_ns": measurement.duration_ns,
            "returncode": measurement.returncode,
            "target": target,
            "timed_out": measurement.timed_out,
        }
        if measurement.returncode != 0 or measurement.cleanup_returncode not in {None, 0}:
            reason = (
                f"timeout after {timeout}s"
                if measurement.timed_out
                else f"container return code {measurement.returncode}"
            )
            raise RunError(
                f"{target}: performance {kind} {ordinal} failed: {reason}; "
                f"log: {log_path}; resume: hsb resume {root}"
            )
        record.update(validate_wbgt_performance_output(output, target, row_count * cycles, cycles))
        attempt["completed_at_utc"] = now()  # type: ignore[index]
        state.update({"result": record, "status": "succeeded"})
        write_unit(root, key, state)
        return record
    except Exception as error:
        attempt["completed_at_utc"] = now()  # type: ignore[index]
        attempt["failure"] = str(error)  # type: ignore[index]
        state.update({"failure": str(error), "status": "failed"})
        write_unit(root, key, state)
        raise
    finally:
        remove_tree(temporary)


def _resolved_workloads(
    root: Path,
    manifest: dict[str, object],
    workspace: Path,
    prepared_dataset: PreparedDataset,
) -> dict[str, dict[str, object]]:
    adapter = prepared_dataset.adapter
    execution = manifest["execution"]
    assert isinstance(execution, dict)
    dataset = prepared_dataset.value
    expected = execution["workloads"]
    target_order = tuple(execution["target_order"])  # type: ignore[arg-type]
    wind_heights = effective_wind_heights(
        target_order,
        execution.get("wind_height_m")
        if isinstance(execution.get("wind_height_m"), dict)
        else None,
    )
    records, shard_order = _materialize_workloads(
        adapter,
        dataset,
        DEFAULT_MAXIMUM_ROWS_PER_SHARD,
        target_order,
        wind_heights,
        workspace,
    )
    identities = {
        target: {"rows": record["rows"], "sha256": record["sha256"]}
        for target, record in records.items()
    }
    if identities != expected or shard_order != execution.get("shard_order"):
        raise RunError("performance workload reproduction differs")
    return records


def _write_results(
    root: Path,
    manifest: dict[str, object],
    calibration: list[dict[str, object]],
    observations: list[dict[str, object]],
    timeout: int,
) -> None:
    execution = manifest["execution"]
    assert isinstance(execution, dict)
    performance = execution["performance"]
    assert isinstance(performance, dict)
    targets = tuple(execution["target_order"])  # type: ignore[arg-type]
    workloads = execution["workloads"]
    assert isinstance(workloads, dict)
    logical_evaluations = int(workloads[targets[0]]["rows"]) * int(execution["cycles"])  # type: ignore[index]
    summary = summarize_performance(
        targets=targets,
        rounds=int(performance["rounds"]),
        observations=observations,
        logical_evaluations=logical_evaluations,
    )
    summary.update({"calibration": calibration, "timeout_seconds": timeout})
    output = root / "results" / "performance"
    output.mkdir(parents=True, exist_ok=True)
    fields = ("kind", "round", "order", "target", "duration_ns", "returncode", "timed_out")
    observations_path = output / "observations.csv"
    with observations_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for order, record in enumerate(observations, 1):
            writer.writerow(
                {
                    "kind": "measured",
                    "round": (order - 1) // len(targets) + 1,
                    "order": order,
                    **{field: record.get(field) for field in fields if field in record},
                }
            )
    atomic_write(output / "summary.json", canonical_json(summary))


def execute(
    root: Path, manifest: dict[str, object], prepared_dataset: PreparedDataset
) -> dict[str, object]:
    """Execute or resume performance units declared by an immutable manifest."""

    if not isinstance(prepared_dataset, PreparedDataset):
        raise RunError("performance execution requires a prepared dataset")
    execution = manifest.get("execution")
    if manifest.get("mode") != "performance" or not isinstance(execution, dict):
        raise RunError("run manifest is not a performance run")
    performance = execution.get("performance")
    if not isinstance(performance, dict):
        raise RunError("performance execution definition differs")
    target_order = tuple(execution["target_order"])  # type: ignore[arg-type]
    cpu = performance.get("cpu")
    set_phase(root, "running", section="execution", status="running")
    (root / "diagnostics").mkdir(exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix="hsb-performance-", dir=root.parent))
    try:
        workloads = _resolved_workloads(root, manifest, workspace / "workloads", prepared_dataset)
        calibration = [
            _invoke(
                root,
                manifest,
                workloads,
                kind="calibration",
                ordinal=index,
                target=target,
                timeout=int(performance["calibration_timeout_seconds"]),
                cpu=cpu if isinstance(cpu, int) else None,
            )
            for index, target in enumerate(target_order, 1)
        ]
        policy = performance["timeout_policy"]
        assert isinstance(policy, dict)
        timeout = (
            int(policy["seconds"])
            if policy.get("kind") == "explicit"
            else common_timeout([int(record["duration_ns"]) for record in calibration])
        )
        for ordinal, order in (
            enumerate(cyclic_orders(target_order, int(performance["warmup_rounds"])), 1)
            if int(performance["warmup_rounds"])
            else ()
        ):
            for target in order:
                _invoke(
                    root,
                    manifest,
                    workloads,
                    kind="warmup",
                    ordinal=ordinal,
                    target=target,
                    timeout=timeout,
                    cpu=cpu if isinstance(cpu, int) else None,
                )
        observations = []
        for ordinal, order in enumerate(cyclic_orders(target_order, int(performance["rounds"])), 1):
            for target in order:
                observations.append(
                    _invoke(
                        root,
                        manifest,
                        workloads,
                        kind="measured",
                        ordinal=ordinal,
                        target=target,
                        timeout=timeout,
                        cpu=cpu if isinstance(cpu, int) else None,
                    )
                )
        _write_results(root, manifest, calibration, observations, timeout)
        set_phase(root, "finalizing", section="execution", status="succeeded")
        set_phase(root, "analyzing", section="verification", status="succeeded")
        return read(root)
    except Exception as error:
        set_phase(root, "failed", section="execution", status="failed", failure=str(error))
        raise
    finally:
        remove_tree(workspace)
