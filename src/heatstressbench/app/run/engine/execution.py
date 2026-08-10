"""Bounded materialization and execution for run shards."""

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

from heatstressbench.app.data.sharded import (
    MaterializedShard,
    PreparedDataset,
    ShardedDatasetAdapter,
)
from heatstressbench.app.results import result_store
from heatstressbench.app.run import engine as runtime
from heatstressbench.app.run.engine import (
    DEFAULT_VERIFICATION_WORKERS,
    TARGETS,
    _adopt_orphan,
    _attempt_state,
    _cached_artifacts_present,
    _cached_verified,
    _complete_cached_verification,
    _load_state,
    _now,
    _owned_configuration,
    _PreparedShard,
    _projection_record,
    _require_verification_workers,
    _result_path,
    _set_verified,
    _state_key,
    _write_state,
)
from heatstressbench.app.run.state import set_phase
from heatstressbench.errors import RunError
from heatstressbench.framework.execution import container_command, remove_tree


def _execute_unit(
    root: Path,
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    shard: object,
    target: str,
    materialized: MaterializedShard,
    temporary: Path,
) -> bool:
    target_records = run["targets"]
    execution = run["execution"]
    assert isinstance(target_records, dict) and isinstance(execution, dict)
    target_record = target_records[target]
    assert isinstance(target_record, dict)
    image = target_record["image"]
    configuration = target_record["configuration"]
    assert isinstance(image, dict) and isinstance(configuration, dict)
    state_key = _state_key(adapter, shard, target)
    destination = _result_path(root, adapter, shard, target)
    previous = _load_state(root, state_key)
    store = result_store(execution.get("result_format", "parquet"))
    projected = materialized.targets.get(target)
    if (
        projected is None
        or projected.row_count != materialized.row_count
        or not projected.path.is_file()
        or not projected.path.resolve().is_relative_to(temporary.resolve())
    ):
        raise RunError("target shard materialization differs")
    if _cached_verified(run, previous) and _cached_artifacts_present(destination, previous):
        return True
    workload = projected.path
    adoption_state = previous
    adoption_attempt = None
    if previous is None or previous.get("status") != "running":
        adoption_state, adoption_attempt = _attempt_state(previous, adapter, shard, target)
        adoption_state["projection"] = _projection_record(materialized, projected)
    adopted = _adopt_orphan(
        destination,
        adoption_state,
        projected,
        target=target,
        cycles=int(execution["cycles"]),
        configuration_sha256=str(configuration["sha256"]),
        image_id=str(image["resolved_id"]),
        result_format=store.id,
    )
    if adopted is not None:
        adopted["projection"] = _projection_record(materialized, projected)
        for artifact in destination.rglob("*"):
            if artifact.is_file() and not artifact.is_symlink():
                artifact.chmod(0o444)
        _set_verified(run, adopted)
        _write_state(root, state_key, adopted)
        return True
    if adoption_attempt is not None:
        assert isinstance(adoption_state, dict)
        state, attempt = adoption_state, adoption_attempt
    else:
        state, attempt = _attempt_state(previous, adapter, shard, target)
    state["projection"] = _projection_record(materialized, projected)
    _write_state(root, state_key, state)
    adapter_output = temporary / f"adapter-{target}"
    adapter_output.mkdir(mode=0o777)
    adapter_output.chmod(0o777)
    converted = temporary / f"converted-{target}"
    name = f"hsb-run-{target}-{uuid.uuid4().hex[:8]}"
    log_path = (
        root
        / "logs"
        / adapter.shard_partition(shard)
        / f"{adapter.shard_ordinal(shard):04d}"
        / target
        / f"attempt-{attempt['ordinal']}.log"
    )
    attempt["log_path"] = log_path.relative_to(root).as_posix()
    _write_state(root, state_key, state)
    try:
        workload.chmod(0o444)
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
            log_path=log_path,
        )
        attempt["measurement"] = asdict(measurement)
        if measurement.returncode or measurement.cleanup_returncode not in {None, 0}:
            reason = (
                f"timed out after {execution['timeout_seconds']} seconds"
                if measurement.timed_out
                else f"exited with code {measurement.returncode}"
            )
            raise RunError(
                f"{target}/{adapter.shard_id(shard)} {reason}; "
                f"log: {log_path}; resume: hsb resume {root}"
            )
        result = store.finalize(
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
            raise RunError("HeatStress.jl diagnostics execution differs")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            remove_tree(destination)
        converted.replace(destination)
        for artifact in destination.rglob("*"):
            if artifact.is_file() and not artifact.is_symlink():
                artifact.chmod(0o444)
        state.update({"failure": None, "result": result, "status": "succeeded"})
        _set_verified(run, state)
        return True
    except Exception as error:
        attempt["failure"] = str(error)
        state.update({"failure": str(error), "result": None, "status": "failed"})
        return False
    finally:
        attempt["completed_at_utc"] = _now()
        remove_tree(adapter_output)
        remove_tree(converted)
        _write_state(root, state_key, state)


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
            raise RunError("target shard materialization coverage differs")
        return _PreparedShard(shard, materialized, temporary)
    except BaseException:
        remove_tree(temporary)
        raise


def _execute_prepared_shard(
    root: Path,
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    prepared: _PreparedShard,
) -> bool:
    succeeded = True
    execution = run.get("execution")
    target_order = execution.get("target_order") if isinstance(execution, dict) else None
    if not isinstance(target_order, list):
        target_order = list(TARGETS)
    try:
        for target in target_order:
            if not runtime._execute_unit(
                root,
                run,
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


def _scheduler_limits(run: dict[str, object]) -> tuple[int, int]:
    scheduler = run.get("scheduler")
    if (
        not isinstance(scheduler, dict)
        or not {"maximum_materializers", "maximum_workers"} <= set(scheduler)
        or not isinstance(scheduler.get("maximum_materializers"), int)
        or isinstance(scheduler.get("maximum_materializers"), bool)
        or int(scheduler["maximum_materializers"]) < 1
        or not isinstance(scheduler.get("maximum_workers"), int)
        or isinstance(scheduler.get("maximum_workers"), bool)
        or int(scheduler["maximum_workers"]) < 1
    ):
        raise RunError("sharded run scheduler definition differs")
    return int(scheduler["maximum_materializers"]), int(scheduler["maximum_workers"])


def _execute(
    root: Path,
    run: dict[str, object],
    prepared_dataset: PreparedDataset,
    shards: tuple[object, ...],
    *,
    verification_workers: int = DEFAULT_VERIFICATION_WORKERS,
) -> dict[str, object]:
    _require_verification_workers(verification_workers)
    adapter = prepared_dataset.adapter
    dataset = prepared_dataset.value
    set_phase(root, "running", section="execution", status="running")
    succeeded = True
    execution_definition = run.get("execution")
    target_order = (
        execution_definition.get("target_order") if isinstance(execution_definition, dict) else None
    )
    cache_enabled = isinstance(target_order, list) and (root / "state.json").is_file()
    if cache_enabled:
        shards = tuple(
            shard
            for shard in shards
            if any(
                not (
                    _cached_verified(
                        run, runtime._load_state(root, _state_key(adapter, shard, target))
                    )
                    and runtime._cached_artifacts_present(
                        runtime._result_path(root, adapter, shard, target),
                        runtime._load_state(root, _state_key(adapter, shard, target)),
                    )
                )
                for target in target_order
            )
        )
    maximum_materializers, maximum_workers = _scheduler_limits(run)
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
                    runtime._execute_prepared_shard, root, run, adapter, prepared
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
    set_phase(
        root,
        "verifying" if succeeded else "failed",
        section="execution",
        status="succeeded" if succeeded else "failed",
        failure=None if succeeded else "one or more execution units failed",
        terminal=not succeeded,
    )
    if not succeeded:
        raise RunError(f"sharded run has failed execution units; manifest: {root}")
    if cache_enabled:
        all_shards = runtime._run_shards(run, prepared_dataset)
        _complete_cached_verification(root, run, adapter, all_shards)
        return {**run, "status": "succeeded"}
    verified = runtime._verify_prepared(root, prepared_dataset, verification_workers)
    return {**verified, "status": "succeeded"}
