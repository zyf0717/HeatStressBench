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
from heatstressbench.app.contracts import (
    PERFORMANCE_OBSERVATIONS_SCHEMA_ID,
    PERFORMANCE_REPORT_SCHEMA_ID,
    purpose_contract,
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
from heatstressbench.app.run import terrain
from heatstressbench.app.run.common import now, valid_image, write_manifest
from heatstressbench.app.run.engine.planning import (
    DEFAULT_MAXIMUM_ROWS_PER_SHARD,
    MANIFEST_VERSION,
    configured_targets,
    date_range,
    execution_shards,
    owned_configuration,
)
from heatstressbench.app.run.state import (
    initialize,
    keepalive,
    read_run_state,
    running_execution,
    set_phase,
    transition_unit,
    unit,
)
from heatstressbench.app.run.units import ExecutionUnit
from heatstressbench.app.run.units import execute_unit as execute_container_unit
from heatstressbench.app.targets.capabilities import ResolvedTargetConfiguration
from heatstressbench.app.wind import effective_wind_terrains
from heatstressbench.errors import RunError
from heatstressbench.framework.execution import (
    common_timeout,
    cyclic_orders,
    remove_tree,
    run_process,
)
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json,
    read_object,
    sha256_file,
)

CALIBRATION_TIMEOUT_SECONDS = 7_200


def _append_csv(source: Path, destination: Path, *, first: bool) -> None:
    with source.open("rb") as input_stream, destination.open("ab") as output_stream:
        header = input_stream.readline()
        if not header:
            raise RunError(f"projected performance workload is empty: {source}")
        if first:
            output_stream.write(header)
        else:
            with destination.open("rb") as destination_stream:
                expected = destination_stream.readline()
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
    wind_terrains: dict[str, str] | None = None,
    urban_mask: object | None = None,
) -> tuple[dict[str, dict[str, object]], list[dict[str, object]]]:
    shards = execution_shards(adapter, dataset, maximum_rows)
    output.mkdir(parents=True)
    records = {target: {"path": None, "profile": None, "rows": 0} for target in target_order}
    profiles: dict[str, dict[str, object]] = {}
    shard_records: list[dict[str, object]] = []
    for index, shard in enumerate(shards):
        temporary = output / f"shard-{index + 1:04d}"
        materialized = adapter.materialize_target_shards(
            dataset,
            shard,
            temporary,
            target_order,
            wind_heights,
            **(
                {"wind_terrains": wind_terrains, "urban_mask": urban_mask}
                if urban_mask is not None
                else {}
            ),
        )
        shard_records.append(adapter.shard_record(shard))
        appended_profiles: set[str] = set()
        for target in target_order:
            projected = materialized.targets.get(target)
            if projected is None:
                raise RunError(f"projected performance workload is unavailable: {target}")
            profile = records[target]["profile"]
            if profile is None:
                records[target]["profile"] = projected.projection_profile
            elif profile != projected.projection_profile:
                raise RunError(f"projected performance workload profile differs: {target}")
            profile_record = profiles.setdefault(
                projected.projection_profile,
                {"path": output / f"{projected.projection_profile}.csv", "rows": 0},
            )
            path = profile_record["path"]
            assert isinstance(path, Path)
            records[target]["path"] = path
            if projected.projection_profile not in appended_profiles:
                _append_csv(projected.path, path, first=index == 0)
                profile_record["rows"] = int(profile_record["rows"]) + projected.row_count
                appended_profiles.add(projected.projection_profile)
        remove_tree(temporary)
    digests: dict[str, str] = {}
    for profile, record in profiles.items():
        path = record["path"]
        assert isinstance(path, Path)
        path.chmod(0o444)
        digests[profile] = sha256_file(path)
    for target, record in records.items():
        path = record["path"]
        profile = record["profile"]
        if not isinstance(path, Path) or not isinstance(profile, str):
            raise RunError(f"projected performance workload identity differs: {target}")
        record["rows"] = profiles[profile]["rows"]
        record["sha256"] = digests[profile]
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
    wind_terrains: dict[str, str] | None = None,
    rounds: int,
    warmup_cycles: int,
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
    if rounds < 1 or warmup_cycles < 0 or cycles < 1:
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
    resolved_wind_terrains = effective_wind_terrains(
        target_order, wind_terrains, variant=adapter.configuration_variant
    )
    dataset = terrain.resolve(dataset, resolved_wind_terrains)
    target_records, configurations = configured_targets(
        images,
        adapter.configuration_variant,
        target_order,
        expected_targets,
        wind_heights=resolved_wind_heights,
        wind_terrains=resolved_wind_terrains,
        wind_terrain_source=terrain.record(dataset),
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
            resolved_wind_terrains,
            terrain.mask(dataset),
        )
        workload_manifest = {
            target: {
                "projection_profile": record["profile"],
                "rows": record["rows"],
                "sha256": record["sha256"],
            }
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
            dataset = terrain.persist(output, dataset)
            dataset_record = dict(dataset.identity)
            dataset_record.update(dataset_metadata or {})
            dataset_record["source_path"] = "dataset"
            dataset_record["verification"] = dataset.verification
            run_id = f"run-{uuid.uuid4().hex}"
            purpose = purpose_contract("performance")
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
                        "warmup_cycles": warmup_cycles,
                    },
                    "shard_order": shard_order,
                    "target_order": list(target_order),
                    "wind_height_m": resolved_wind_heights,
                    "wind_terrain": resolved_wind_terrains,
                    "wind_terrain_raster": terrain.record(dataset),
                    "workloads": workload_manifest,
                    "result_format": "csv",
                    "result_schema_id": PERFORMANCE_OBSERVATIONS_SCHEMA_ID,
                },
                "heatstressbench": source_identity,
                "id": run_id,
                "input": input_record,
                "manifest_type": "run",
                "manifest_version": MANIFEST_VERSION,
                "metric": {"id": "wbgt", "operation_id": "liljegren-outdoor-wbgt-v1"},
                "purpose": "performance",
                "reproduction": {
                    "dataset": dataset_availability,
                    "format_version": 1,
                    "runtime_images": "external-content-addressed",
                    "upstream_sources": "external-identified",
                },
                "scheduler": {
                    "maximum_materializers": maximum_materializers,
                    "maximum_workers": maximum_workers,
                    "mode": purpose.scheduler,
                    "timings": purpose.timing,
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
    previous_status = previous.get("status") if isinstance(previous, dict) else None
    if previous_status is not None and not isinstance(previous_status, str):
        raise RunError(f"performance unit status differs: {key}")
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
    shard_id = f"performance::{kind}::{ordinal:04d}"
    value = {
        "attempts": attempts,
        "failure": None,
        "kind": kind,
        "manifest_type": "run-state",
        "manifest_version": MANIFEST_VERSION,
        "ordinal": ordinal,
        "result": None,
        "shard_id": shard_id,
        "status": "running",
        "target_id": target,
        "verification": None,
    }
    transition_unit(root, key, value, expected_status=previous_status)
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
    transition_unit(root, key, state, expected_status="running")
    try:
        configuration = target_record["configuration"]
        assert isinstance(configuration, dict)
        executed = execute_container_unit(
            ExecutionUnit(
                target=target,
                purpose="performance",
                image_id=str(image["resolved_id"]),
                workload=workload,
                output=output,
                configuration=root / "targets" / f"{target}.json",
                configuration_sha256=str(configuration["sha256"]),
                cycles=cycles,
                timeout_seconds=timeout,
                container_name=name,
                log_path=log_path,
                cpu=cpu,
                environment={"HSB_WORKLOAD_PROFILE": str(workloads[target]["profile"])},
                runner=run_process,
            )
        )
        measurement = executed.measurement
        record: dict[str, object] = {
            "cleanup_returncode": measurement.cleanup_returncode,
            "duration_ns": measurement.duration_ns,
            "wall_duration_ns": measurement.duration_ns,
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
        if executed.artifact is None:
            raise RunError(f"{target}: performance artifact was not bound")
        record.update(validate_wbgt_performance_output(output, target, row_count * cycles, cycles))
        attempt["completed_at_utc"] = now()  # type: ignore[index]
        state.update(
            {
                "result": record,
                "status": "succeeded",
                "verification": {"status": "succeeded"},
            }
        )
        transition_unit(root, key, state, expected_status="running")
        return record
    except Exception as error:
        attempt["completed_at_utc"] = now()  # type: ignore[index]
        attempt["failure"] = str(error)  # type: ignore[index]
        state.update({"failure": str(error), "status": "failed"})
        transition_unit(root, key, state, expected_status="running")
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
    target_order_value = execution.get("target_order")
    wind_height_value = execution.get("wind_height_m")
    wind_terrain_value = execution.get("wind_terrain")
    if (
        not isinstance(target_order_value, list)
        or not isinstance(wind_height_value, dict)
        or not isinstance(wind_terrain_value, dict)
    ):
        raise RunError("performance execution identity differs")
    target_order = tuple(target_order_value)
    prepared_dataset = terrain.restore(root, manifest, prepared_dataset)
    effective_wind_terrains(target_order, wind_terrain_value)
    wind_heights = effective_wind_heights(
        target_order,
        wind_height_value,
    )
    records, shard_order = _materialize_workloads(
        adapter,
        dataset,
        DEFAULT_MAXIMUM_ROWS_PER_SHARD,
        target_order,
        wind_heights,
        workspace,
        wind_terrain_value,
        terrain.mask(prepared_dataset),
    )
    identities = {
        target: {
            "projection_profile": record["profile"],
            "rows": record["rows"],
            "sha256": record["sha256"],
        }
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
    fields = (
        "kind",
        "round",
        "order",
        "target",
        "native_duration_ns",
        "wall_duration_ns",
        "returncode",
        "timed_out",
    )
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


def _verified_unit(
    root: Path,
    *,
    kind: str,
    ordinal: int,
    target: str,
    logical_evaluations: int,
) -> dict[str, object]:
    key = f"performance::{kind}::{ordinal:04d}::{target}"
    state = unit(root, key)
    if (
        not isinstance(state, dict)
        or state.get("kind") != kind
        or state.get("ordinal") != ordinal
        or state.get("target_id") != target
        or state.get("status") != "succeeded"
        or state.get("failure") is not None
        or not isinstance(state.get("attempts"), list)
        or not state["attempts"]
        or not isinstance(state["attempts"][-1], dict)  # type: ignore[index]
        or state["attempts"][-1].get("failure") is not None  # type: ignore[index]
        or not isinstance(state["attempts"][-1].get("completed_at_utc"), str)  # type: ignore[index]
        or not isinstance(state.get("result"), dict)
    ):
        raise RunError(f"performance unit state differs: {key}")
    result = state["result"]
    assert isinstance(result, dict)
    sha_fields = ("manifest_sha256", "result_digest", "results_sha256")
    if (
        result.get("target") != target
        or result.get("returncode") != 0
        or result.get("cleanup_returncode") not in {None, 0}
        or result.get("timed_out") is not False
        or result.get("statuses") != {"ok": logical_evaluations}
        or result.get("results_schema_id") != PERFORMANCE_REPORT_SCHEMA_ID
        or any(
            not isinstance(result.get(field), int)
            or isinstance(result.get(field), bool)
            or int(result[field]) <= 0
            for field in ("duration_ns", "wall_duration_ns", "native_duration_ns")
        )
        or result.get("duration_ns") != result.get("wall_duration_ns")
        or any(
            not isinstance(result.get(field), str)
            or len(str(result[field])) != 64
            or any(character not in "0123456789abcdef" for character in str(result[field]))
            for field in sha_fields
        )
    ):
        raise RunError(f"performance unit result differs: {key}")
    return result


def verify(
    root: Path,
    manifest: dict[str, object],
    prepared_dataset: PreparedDataset,
    *,
    persist: bool,
) -> dict[str, object]:
    """Audit performance identities, schedule state, and retained aggregate artifacts."""

    execution = manifest.get("execution")
    targets = manifest.get("targets")
    if (
        manifest.get("purpose") != "performance"
        or not isinstance(execution, dict)
        or not isinstance(targets, dict)
        or not isinstance(prepared_dataset, PreparedDataset)
    ):
        raise RunError("run manifest is not a performance run")
    performance = execution.get("performance")
    target_order_value = execution.get("target_order")
    target_order = tuple(target_order_value) if isinstance(target_order_value, list) else ()
    if not isinstance(performance, dict) or not target_order or set(target_order) != set(targets):
        raise RunError("performance audit dimensions differ")
    previous_phase = read_run_state(root).get("phase")
    if persist:
        set_phase(root, "verifying", section="verification", status="running")
    workspace = Path(tempfile.mkdtemp(prefix="hsb-performance-verify-", dir=root.parent))
    try:
        workloads = _resolved_workloads(root, manifest, workspace / "workloads", prepared_dataset)
        cycles = int(execution["cycles"])
        for target in target_order:
            record = targets[target]
            if (
                not isinstance(record, dict)
                or not isinstance(record.get("configuration"), dict)
                or not valid_image(record.get("image"))
            ):
                raise RunError(f"performance target identity differs: {target}")
            configuration = record["configuration"]
            assert isinstance(configuration, dict)
            if sha256_file(owned_configuration(root, record)) != configuration.get("sha256"):
                raise RunError(f"performance target configuration differs: {target}")
        logical_evaluations = int(workloads[target_order[0]]["rows"]) * cycles
        calibration = [
            _verified_unit(
                root,
                kind="calibration",
                ordinal=index,
                target=target,
                logical_evaluations=logical_evaluations,
            )
            for index, target in enumerate(target_order, 1)
        ]
        result_digests = {str(record["target"]): record["result_digest"] for record in calibration}
        for ordinal, order in (
            enumerate(cyclic_orders(target_order, int(performance["warmup_cycles"])), 1)
            if int(performance["warmup_cycles"])
            else ()
        ):
            for target in order:
                result = _verified_unit(
                    root,
                    kind="warmup",
                    ordinal=ordinal,
                    target=target,
                    logical_evaluations=logical_evaluations,
                )
                if result["result_digest"] != result_digests[target]:
                    raise RunError(f"performance result digest drifted: {target}")
        observations: list[dict[str, object]] = []
        for ordinal, order in enumerate(cyclic_orders(target_order, int(performance["rounds"])), 1):
            for target in order:
                result = _verified_unit(
                    root,
                    kind="measured",
                    ordinal=ordinal,
                    target=target,
                    logical_evaluations=logical_evaluations,
                )
                if result["result_digest"] != result_digests[target]:
                    raise RunError(f"performance result digest drifted: {target}")
                observations.append(result)
        policy = performance["timeout_policy"]
        assert isinstance(policy, dict)
        timeout = (
            int(policy["seconds"])
            if policy.get("kind") == "explicit"
            else common_timeout([int(record["duration_ns"]) for record in calibration])
        )
        expected_summary = summarize_performance(
            targets=target_order,
            rounds=int(performance["rounds"]),
            observations=observations,
            logical_evaluations=logical_evaluations,
        )
        expected_summary.update({"calibration": calibration, "timeout_seconds": timeout})
        result_root = root / "results" / "performance"
        if (
            set(result_root.iterdir())
            != {result_root / "observations.csv", result_root / "summary.json"}
            or read_object(result_root / "summary.json") != expected_summary
        ):
            raise RunError("performance retained summary differs")
        with (result_root / "observations.csv").open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        expected_rows = [
            {
                "kind": "measured",
                "round": str((order - 1) // len(target_order) + 1),
                "order": str(order),
                "target": str(record["target"]),
                "native_duration_ns": str(record["native_duration_ns"]),
                "wall_duration_ns": str(record["wall_duration_ns"]),
                "returncode": "0",
                "timed_out": "False",
            }
            for order, record in enumerate(observations, 1)
        ]
        if rows != expected_rows:
            raise RunError("performance retained observations differ")
        if persist:
            set_phase(root, str(previous_phase), section="verification", status="succeeded")
        return {**manifest, "status": "succeeded"}
    except Exception as error:
        if persist:
            set_phase(
                root,
                "failed",
                section="verification",
                status="failed",
                failure=str(error),
                terminal=True,
            )
        raise
    finally:
        remove_tree(workspace)


def _execute_running(
    root: Path, manifest: dict[str, object], prepared_dataset: PreparedDataset
) -> dict[str, object]:
    """Execute or resume performance units declared by an immutable manifest."""

    if not isinstance(prepared_dataset, PreparedDataset):
        raise RunError("performance execution requires a prepared dataset")
    execution = manifest.get("execution")
    if manifest.get("purpose") != "performance" or not isinstance(execution, dict):
        raise RunError("run manifest is not a performance run")
    performance = execution.get("performance")
    if not isinstance(performance, dict):
        raise RunError("performance execution definition differs")
    target_order_value = execution.get("target_order")
    if not isinstance(target_order_value, list):
        raise RunError("performance target order differs")
    target_order = tuple(target_order_value)
    cpu = performance.get("cpu")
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
        expected_digests = {
            str(record["target"]): record["result_digest"] for record in calibration
        }

        def require_stable_digest(record: dict[str, object]) -> None:
            if record.get("result_digest") != expected_digests.get(str(record.get("target"))):
                raise RunError(f"performance result digest drifted: {record.get('target')}")

        policy = performance["timeout_policy"]
        assert isinstance(policy, dict)
        timeout = (
            int(policy["seconds"])
            if policy.get("kind") == "explicit"
            else common_timeout([int(record["duration_ns"]) for record in calibration])
        )
        for ordinal, order in (
            enumerate(cyclic_orders(target_order, int(performance["warmup_cycles"])), 1)
            if int(performance["warmup_cycles"])
            else ()
        ):
            for target in order:
                warmup = _invoke(
                    root,
                    manifest,
                    workloads,
                    kind="warmup",
                    ordinal=ordinal,
                    target=target,
                    timeout=timeout,
                    cpu=cpu if isinstance(cpu, int) else None,
                )
                require_stable_digest(warmup)
        observations = []
        for ordinal, order in enumerate(cyclic_orders(target_order, int(performance["rounds"])), 1):
            for target in order:
                observation = _invoke(
                    root,
                    manifest,
                    workloads,
                    kind="measured",
                    ordinal=ordinal,
                    target=target,
                    timeout=timeout,
                    cpu=cpu if isinstance(cpu, int) else None,
                )
                require_stable_digest(observation)
                observations.append(observation)
        _write_results(root, manifest, calibration, observations, timeout)
        set_phase(root, "finalizing", section="execution", status="succeeded")
        set_phase(root, "finalizing", section="verification", status="succeeded")
        return read_run_state(root)
    finally:
        remove_tree(workspace)


def _execute(
    root: Path, manifest: dict[str, object], prepared_dataset: PreparedDataset
) -> dict[str, object]:
    with running_execution(root):
        return _execute_running(root, manifest, prepared_dataset)


def execute(
    root: Path, manifest: dict[str, object], prepared_dataset: PreparedDataset
) -> dict[str, object]:
    with keepalive(root):
        return _execute(root, manifest, prepared_dataset)
