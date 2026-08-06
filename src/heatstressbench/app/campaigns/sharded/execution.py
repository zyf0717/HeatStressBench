"""Bounded materialization and execution for format-v2 campaign shards."""

from __future__ import annotations

import uuid
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from dataclasses import asdict
from multiprocessing import get_context
from pathlib import Path

from heatstressbench.app.campaigns import sharded as runtime
from heatstressbench.app.campaigns.sharded import (
    DEFAULT_VERIFICATION_WORKERS,
    TARGETS,
    _adopt_orphan,
    _attempt_state,
    _load_state,
    _now,
    _owned_configuration,
    _PreparedShard,
    _projection_record,
    _require_verification_workers,
    _result_path,
    _state_path,
    _write,
)
from heatstressbench.app.data.sharded import MaterializedShard, ShardedDatasetAdapter
from heatstressbench.app.parquet import convert_adapter_result, verify_parquet_result
from heatstressbench.errors import CampaignError
from heatstressbench.framework.execution import container_command, remove_tree


def _execute_unit(
    root: Path,
    campaign: dict[str, object],
    adapter: ShardedDatasetAdapter,
    shard: object,
    target: str,
    materialized: MaterializedShard,
    temporary: Path,
) -> bool:
    target_records = campaign["targets"]
    execution = campaign["execution"]
    assert isinstance(target_records, dict) and isinstance(execution, dict)
    target_record = target_records[target]
    assert isinstance(target_record, dict)
    image = target_record["image"]
    configuration = target_record["configuration"]
    assert isinstance(image, dict) and isinstance(configuration, dict)
    state_path = _state_path(root, adapter, shard, target)
    destination = _result_path(root, adapter, shard, target)
    previous = _load_state(state_path)
    if previous is not None and previous.get("status") == "succeeded":
        verify_parquet_result(destination)
        return True
    projected = materialized.targets.get(target)
    if (
        projected is None
        or projected.row_count != materialized.row_count
        or not projected.path.is_file()
        or not projected.path.resolve().is_relative_to(temporary.resolve())
    ):
        raise CampaignError("target shard materialization differs")
    workload = projected.path
    adopted = _adopt_orphan(
        destination,
        previous,
        projected,
        target=target,
        cycles=int(execution["cycles"]),
        configuration_sha256=str(configuration["sha256"]),
        image_id=str(image["resolved_id"]),
    )
    if adopted is not None:
        adopted["projection"] = _projection_record(materialized, projected)
        _write(state_path, adopted)
        return True
    state, attempt = _attempt_state(previous, adapter, shard, target)
    state["projection"] = _projection_record(materialized, projected)
    _write(state_path, state)
    adapter_output = temporary / f"adapter-{target}"
    adapter_output.mkdir(mode=0o777)
    adapter_output.chmod(0o777)
    converted = temporary / f"converted-{target}"
    name = f"hsb-campaign-{target}-{uuid.uuid4().hex[:8]}"
    try:
        measurement = runtime.run_process(
            container_command(
                image=str(image["resolved_id"]),
                image_id=str(image["resolved_id"]),
                workload=workload,
                output=adapter_output,
                run_config=_owned_configuration(root, target_record),
                cycles=int(execution["cycles"]),
                name=name,
                cpu=None,
                environment=(
                    {"HSB_DIAGNOSTICS": "1"}
                    if target == "heatstress-jl" and execution["diagnostics"] is True
                    else None
                ),
            ),
            int(execution["timeout_seconds"]),
            name,
        )
        attempt["measurement"] = asdict(measurement)
        if measurement.returncode or measurement.cleanup_returncode not in {None, 0}:
            raise CampaignError(f"target shard process failed: {asdict(measurement)}")
        result = convert_adapter_result(
            adapter_output,
            converted,
            workload,
            target=target,
            cycles=int(execution["cycles"]),
            configuration_sha256=str(configuration["sha256"]),
            image_id=str(image["resolved_id"]),
            workload_sha256=projected.sha256,
        )
        if target == "heatstress-jl" and (
            (result.get("diagnostics") is not None) is not execution["diagnostics"]
        ):
            raise CampaignError("HeatStress.jl diagnostics execution differs")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            remove_tree(destination)
        converted.replace(destination)
        state.update({"failure": None, "result": result, "status": "succeeded"})
        return True
    except Exception as error:
        attempt["failure"] = str(error)
        state.update({"failure": str(error), "result": None, "status": "failed"})
        return False
    finally:
        attempt["completed_at_utc"] = _now()
        remove_tree(adapter_output)
        remove_tree(converted)
        _write(state_path, state)



def _materialize_shard(
    root: Path,
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shard: object,
) -> _PreparedShard:
    shard_id = adapter.shard_id(shard)
    temporary = Path(runtime.tempfile.mkdtemp(prefix=f".{root.name}-{shard_id}-", dir=root.parent))
    temporary.chmod(0o777)
    try:
        materialized = adapter.materialize_target_shards(dataset, shard, temporary / "workloads")
        if (
            set(materialized.targets) != set(TARGETS)
            or materialized.row_count < 1
            or materialized.row_count + materialized.rejected_rows
            != adapter.shard_record(shard).get("candidate_rows")
        ):
            raise CampaignError("target shard materialization coverage differs")
        return _PreparedShard(shard, materialized, temporary)
    except BaseException:
        remove_tree(temporary)
        raise


def _execute_prepared_shard(
    root: Path,
    campaign: dict[str, object],
    adapter: ShardedDatasetAdapter,
    prepared: _PreparedShard,
) -> bool:
    succeeded = True
    execution = campaign.get("execution")
    target_order = execution.get("target_order") if isinstance(execution, dict) else None
    if not isinstance(target_order, list):
        target_order = list(TARGETS)
    try:
        for target in target_order:
            if not runtime._execute_unit(
                root,
                campaign,
                adapter,
                prepared.shard,
                target,
                prepared.materialized,
                prepared.temporary,
            ):
                succeeded = False
        return succeeded
    finally:
        remove_tree(prepared.temporary)


def _scheduler_limits(campaign: dict[str, object]) -> tuple[int, int]:
    scheduler = campaign.get("scheduler")
    if (
        not isinstance(scheduler, dict)
        or set(scheduler) != {"maximum_materializers", "maximum_workers", "mode", "timings"}
        or scheduler.get("mode") != "shard-affine-direct-csv-v2"
        or scheduler.get("timings") != "operational-only"
        or not isinstance(scheduler.get("maximum_materializers"), int)
        or isinstance(scheduler.get("maximum_materializers"), bool)
        or int(scheduler["maximum_materializers"]) < 1
        or not isinstance(scheduler.get("maximum_workers"), int)
        or isinstance(scheduler.get("maximum_workers"), bool)
        or int(scheduler["maximum_workers"]) < 1
    ):
        raise CampaignError("sharded campaign scheduler definition differs")
    return int(scheduler["maximum_materializers"]), int(scheduler["maximum_workers"])


def _execute(
    root: Path,
    campaign: dict[str, object],
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shards: tuple[object, ...],
    *,
    verification_workers: int = DEFAULT_VERIFICATION_WORKERS,
) -> dict[str, object]:
    _require_verification_workers(verification_workers)
    succeeded = True
    maximum_materializers, maximum_workers = _scheduler_limits(campaign)
    process_materialization = maximum_materializers > 1 and bool(
        getattr(adapter, "process_safe_materialization", False)
    )
    materializer = (
        ProcessPoolExecutor(
            max_workers=maximum_materializers,
            initializer=runtime._initialize_materializer_process,
            initargs=(adapter, dataset),
            mp_context=get_context("spawn"),
        )
        if process_materialization
        else ThreadPoolExecutor(max_workers=maximum_materializers)
    )
    executor = ThreadPoolExecutor(max_workers=maximum_workers)
    materializing: dict[Future[_PreparedShard], object] = {}
    executing: dict[Future[bool], _PreparedShard] = {}
    next_shard = 0

    def fill_materializers() -> None:
        nonlocal next_shard
        while len(materializing) < maximum_materializers and next_shard < len(shards):
            shard = shards[next_shard]
            next_shard += 1
            future = (
                materializer.submit(runtime._materialize_shard_in_process, root, shard)
                if process_materialization
                else materializer.submit(runtime._materialize_shard, root, adapter, dataset, shard)
            )
            materializing[future] = shard

    fill_materializers()
    try:
        while materializing or executing:
            progressed = False
            for future in tuple(executing):
                if not future.done():
                    continue
                executing.pop(future)
                if not future.result():
                    succeeded = False
                progressed = True
            for future in tuple(materializing):
                if not future.done() or len(executing) >= maximum_workers:
                    continue
                materializing.pop(future)
                prepared = future.result()
                execution = executor.submit(
                    runtime._execute_prepared_shard, root, campaign, adapter, prepared
                )
                executing[execution] = prepared
                fill_materializers()
                progressed = True
            if not progressed:
                pending = tuple(
                    future for future in (*materializing, *executing) if not future.done()
                )
                if pending:
                    wait(pending, return_when=FIRST_COMPLETED)
    except BaseException:
        for future in materializing:
            future.cancel()
        for future, prepared in executing.items():
            if future.cancel():
                remove_tree(prepared.temporary)
        materializer.shutdown(wait=True, cancel_futures=True)
        executor.shutdown(wait=True, cancel_futures=True)
        for future in materializing:
            if future.cancelled():
                continue
            try:
                prepared = future.result()
            except BaseException:
                continue
            remove_tree(prepared.temporary)
        raise
    else:
        materializer.shutdown(wait=True)
        executor.shutdown(wait=True)
    campaign["status"] = "succeeded" if succeeded else "failed"
    campaign["completed_at_utc"] = _now()
    campaign["updated_at_utc"] = _now()
    _write(root / "campaign.json", campaign)
    if not succeeded:
        raise CampaignError(f"sharded campaign has failed execution units; manifest: {root}")
    return (
        runtime.verify(root)
        if verification_workers == DEFAULT_VERIFICATION_WORKERS
        else runtime.verify(root, verification_workers=verification_workers)
    )
