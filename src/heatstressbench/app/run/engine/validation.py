"""Bounded validation for provider-neutral runs."""

from __future__ import annotations

import os
import tempfile
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path

from heatstressbench.app.data.sharded import (
    PreparedDataset,
    ShardedDatasetAdapter,
    effective_wind_heights,
)
from heatstressbench.app.manifests import RUN_CONTRACT_VERSION
from heatstressbench.app.results import COMPONENT_SCHEMA_ID, result_store
from heatstressbench.app.run import terrain
from heatstressbench.app.run.common import require_audit_workers, valid_image
from heatstressbench.app.run.engine.planning import (
    owned_configuration,
    projection_record,
    result_path,
    state_key,
)
from heatstressbench.app.run.engine.recovery import load_manifest, run_shards
from heatstressbench.app.run.evidence import record_unit_verification, seal_verification_coverage
from heatstressbench.app.run.state import read_run_state, set_phase, unit, write_unit
from heatstressbench.app.wind import effective_wind_terrains
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.execution import remove_tree
from heatstressbench.framework.records import safe_relative, sha256_file


def validate_attempts(
    state: dict[str, object], adapter: ShardedDatasetAdapter, shard: object, target: str
) -> None:
    shard_id = adapter.shard_id(shard)
    attempts = state.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        raise RunError(f"run shard attempt history differs: {shard_id}/{target}")
    for ordinal, attempt in enumerate(attempts, 1):
        if not isinstance(attempt, dict):
            raise RunError(f"run shard attempt history differs: {shard_id}/{target}")
        measurement = attempt.get("measurement")
        adopted_success = (
            ordinal == len(attempts)
            and state.get("status") == "succeeded"
            and isinstance(state.get("result"), dict)
            and attempt.get("failure") is None
            and measurement is None
        )
        required_fields = {
            "completed_at_utc",
            "failure",
            "measurement",
            "ordinal",
            "started_at_utc",
        }
        log_path = attempt.get("log_path")
        try:
            valid_log_path = log_path is None or bool(safe_relative(log_path))
        except (RecordError, TypeError):
            valid_log_path = False
        if (
            set(attempt)
            not in {frozenset(required_fields), frozenset(required_fields | {"log_path"})}
            or not valid_log_path
            or attempt.get("ordinal") != ordinal
            or not isinstance(attempt.get("started_at_utc"), str)
            or not isinstance(attempt.get("completed_at_utc"), str)
            or not isinstance(attempt.get("failure"), (str, type(None)))
            or not isinstance(measurement, (dict, type(None)))
            or (
                measurement is None
                and not isinstance(attempt.get("failure"), str)
                and not adopted_success
            )
        ):
            raise RunError(f"run shard attempt history differs: {shard_id}/{target}")
        if isinstance(measurement, dict) and (
            not {"cleanup_returncode", "duration_ns", "returncode", "timed_out"} <= set(measurement)
            or not isinstance(measurement.get("duration_ns"), int)
            or isinstance(measurement.get("duration_ns"), bool)
            or int(measurement["duration_ns"]) < 0
            or not isinstance(measurement.get("returncode"), int)
            or isinstance(measurement.get("returncode"), bool)
            or not isinstance(measurement.get("timed_out"), bool)
            or not isinstance(measurement.get("cleanup_returncode"), (int, type(None)))
        ):
            raise RunError(f"run shard measurement differs: {shard_id}/{target}")


@dataclass(frozen=True, slots=True)
class VerifiedShard:
    succeeded: int


def verify_shard(
    root: Path,
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shard: object,
    urban_mask: object | None = None,
) -> VerifiedShard:
    shard_id = adapter.shard_id(shard)
    temporary = Path(tempfile.mkdtemp(prefix=f".{root.name}-verify-{shard_id}-", dir=root.parent))
    succeeded = 0
    targets = run["targets"]
    execution = run["execution"]
    assert isinstance(targets, dict) and isinstance(execution, dict)
    target_order = execution.get("target_order")
    if not isinstance(target_order, list):
        raise RunError("run target order differs")
    wind_heights = execution.get("wind_height_m")
    wind_terrains = execution.get("wind_terrain")
    result_format = execution.get("result_format")
    if (
        not isinstance(wind_heights, dict)
        or not isinstance(wind_terrains, dict)
        or not isinstance(result_format, str)
    ):
        raise RunError("run result execution identity differs")
    try:
        selected_targets = tuple(target_order)
        wind_heights = effective_wind_heights(
            selected_targets,
            wind_heights,
        )
        effective_wind_terrains(selected_targets, wind_terrains)
        materialized = adapter.materialize_target_shards(
            dataset,
            shard,
            temporary / "workloads",
            selected_targets,
            wind_heights,
            **(
                {"wind_terrains": wind_terrains, "urban_mask": urban_mask}
                if urban_mask is not None
                else {}
            ),
        )
        if set(materialized.targets) != set(selected_targets):
            raise RunError(f"run shard materialization differs: {shard_id}")
        for target in target_order:
            key = state_key(adapter, shard, target)
            state = unit(root, key)
            if state is None:
                raise RunError(f"run shard state is unavailable: {shard_id}/{target}")
            if (
                not {
                    "attempts",
                    "failure",
                    "manifest_type",
                    "manifest_version",
                    "projection",
                    "result",
                    "shard_id",
                    "status",
                    "target_id",
                }
                <= set(state)
                or not isinstance(state.get("projection"), dict)
                or state.get("manifest_type") != "run-state"
                or state.get("manifest_version") != RUN_CONTRACT_VERSION
                or state.get("shard_id") != shard_id
                or state.get("target_id") != target
                or state.get("status") not in {"failed", "succeeded"}
            ):
                raise RunError(f"run shard state differs: {shard_id}/{target}")
            validate_attempts(state, adapter, shard, target)
            attempts = state["attempts"]
            assert isinstance(attempts, list) and isinstance(attempts[-1], dict)
            projected = materialized.targets[target]
            if state.get("projection") != projection_record(materialized, projected):
                raise RunError(f"run shard projection differs: {shard_id}/{target}")
            destination = result_path(root, adapter, shard, target)
            if state["status"] == "succeeded":
                if state.get("failure") is not None or attempts[-1].get("failure") is not None:
                    raise RunError(f"run shard failure differs: {shard_id}/{target}")
                target_record = targets[target]
                assert isinstance(target_record, dict)
                image = target_record["image"]
                configuration = target_record["configuration"]
                assert isinstance(image, dict) and isinstance(configuration, dict)
                store = result_store(result_format, parquet=execution.get("parquet"))
                result = store.verify(
                    destination,
                    workload=projected.path,
                    cycles=int(execution["cycles"]),
                    components_required=(
                        execution.get("evidence_schema_id") == COMPONENT_SCHEMA_ID
                    ),
                )
                if (
                    result != state.get("result")
                    or result.get("target_id") != target
                    or result.get("cycles") != execution["cycles"]
                    or result.get("image_id") != image["resolved_id"]
                    or result.get("configuration_sha256") != configuration["sha256"]
                    or result.get("workload_sha256") != projected.sha256
                ):
                    raise RunError(f"run shard result differs: {shard_id}/{target}")
                succeeded += 1
            elif (
                state.get("result") is not None
                or not isinstance(state.get("failure"), str)
                or attempts[-1].get("failure") != state.get("failure")
                or destination.exists()
            ):
                raise RunError(f"failed run shard state differs: {shard_id}/{target}")
        return VerifiedShard(succeeded)
    finally:
        remove_tree(temporary)


_PROCESS_ADAPTER: ShardedDatasetAdapter | None = None
_PROCESS_DATASET: object | None = None
_PROCESS_URBAN_MASK: object | None = None


def initialize_verifier_process(
    adapter: ShardedDatasetAdapter, dataset: object, urban_mask: object | None = None
) -> None:
    global _PROCESS_ADAPTER, _PROCESS_DATASET, _PROCESS_URBAN_MASK
    _PROCESS_ADAPTER = adapter
    _PROCESS_DATASET = dataset
    _PROCESS_URBAN_MASK = urban_mask


def verify_shard_in_process(root: Path, run: dict[str, object], shard: object) -> VerifiedShard:
    if _PROCESS_ADAPTER is None or _PROCESS_DATASET is None:
        raise RunError("verification process is not initialized")
    return verify_shard(
        root,
        run,
        _PROCESS_ADAPTER,
        _PROCESS_DATASET,
        shard,
        _PROCESS_URBAN_MASK,
    )


def verify_shards(
    root: Path,
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shards: tuple[object, ...],
    workers: int,
    urban_mask: object | None = None,
) -> tuple[VerifiedShard, ...]:
    if workers == 1:
        return tuple(
            verify_shard(root, run, adapter, dataset, shard, urban_mask) for shard in shards
        )
    process_verification = bool(getattr(adapter, "process_safe_materialization", False))
    executor = (
        ProcessPoolExecutor(
            max_workers=workers,
            initializer=initialize_verifier_process,
            initargs=(adapter, dataset, urban_mask),
            mp_context=get_context("spawn"),
        )
        if process_verification
        else ThreadPoolExecutor(max_workers=workers)
    )
    futures = [
        (
            executor.submit(verify_shard_in_process, root, run, shard)
            if process_verification
            else executor.submit(verify_shard, root, run, adapter, dataset, shard, urban_mask)
        )
        for shard in shards
    ]
    try:
        results = tuple(future.result() for future in futures)
    except BaseException:
        for future in futures:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)
        return results


def _resolve_workers(requested: int | None, shard_count: int) -> int:
    require_audit_workers(requested)
    return requested or max(1, min(os.cpu_count() or 1, shard_count))


def verify_prepared(
    root: Path,
    prepared: PreparedDataset,
    *,
    workers: int | None = None,
    persist: bool = True,
) -> dict[str, object]:
    _resolve_workers(workers, 1)
    root = root.resolve()
    previous_phase = read_run_state(root).get("phase")
    if persist:
        set_phase(root, "verifying", section="verification", status="running")
    run = load_manifest(root, terminal=True)
    prepared = terrain.restore(root, run, prepared)
    adapter = prepared.adapter
    verified = prepared.value
    shards = run_shards(run, prepared)
    resolved_workers = _resolve_workers(workers, len(shards))
    targets = run.get("targets")
    execution = run.get("execution")
    target_order = execution.get("target_order") if isinstance(execution, dict) else None
    if (
        not isinstance(targets, dict)
        or not isinstance(target_order, list)
        or set(targets) != set(target_order)
        or not isinstance(execution, dict)
    ):
        raise RunError("sharded run target identities differ")
    dataset_record = run.get("dataset")
    analysis_artifacts = (
        dataset_record.get("analysis_artifacts") if isinstance(dataset_record, dict) else None
    )
    if analysis_artifacts is not None:
        if not isinstance(analysis_artifacts, list):
            raise RunError("run analysis artifact declarations differ")
        for artifact in analysis_artifacts:
            if not isinstance(artifact, dict) or not isinstance(artifact.get("path"), str):
                raise RunError("run analysis artifact declaration differs")
            try:
                path = root / safe_relative(str(artifact["path"]))
                resolved = path.resolve(strict=True)
            except (OSError, RecordError) as error:
                raise RunError("run analysis artifact path is unsafe") from error
            if (
                path.is_symlink()
                or not resolved.is_relative_to(root)
                or sha256_file(resolved) != artifact.get("sha256")
            ):
                raise RunError("run analysis artifact identity differs")
    succeeded = 0
    for target in target_order:
        record = targets[target]
        if (
            not isinstance(record, dict)
            or not {"configuration", "image"} <= set(record)
            or not valid_image(record.get("image"))
        ):
            raise RunError(f"sharded run target record differs: {target}")
        configuration = record.get("configuration")
        if not isinstance(configuration, dict):
            raise RunError(f"sharded run target configuration differs: {target}")
        configuration_path = owned_configuration(root, record)
        if (
            configuration.get("path") != f"targets/{target}.json"
            or not isinstance(configuration.get("sha256"), str)
            or sha256_file(configuration_path) != configuration.get("sha256")
        ):
            raise RunError(f"sharded run configuration digest differs: {target}")
    for result in verify_shards(
        root, run, adapter, verified, shards, resolved_workers, terrain.mask(prepared)
    ):
        succeeded += result.succeeded
    expected_status = "succeeded" if succeeded == len(shards) * len(target_order) else "failed"
    if expected_status == "succeeded" and persist:
        for shard in shards:
            for target in target_order:
                key = state_key(adapter, shard, target)
                state = unit(root, key)
                if not isinstance(state, dict):
                    raise RunError(f"run shard state is unavailable: {key}")
                record_unit_verification(run, state)
                write_unit(root, key, state)
        seal_verification_coverage(root, run, adapter, shards)
        if not isinstance(previous_phase, str):
            raise RunError("run phase differs")
        set_phase(root, previous_phase)
    elif expected_status != "succeeded" and persist:
        set_phase(
            root,
            "failed",
            section="verification",
            status="failed",
            failure="result verification failed",
            terminal=True,
        )
    return run
