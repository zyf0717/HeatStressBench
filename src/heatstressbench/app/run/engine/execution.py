"""Bounded materialization and execution for run shards."""

from __future__ import annotations

import sys
import tempfile
import uuid
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from dataclasses import asdict, dataclass
from multiprocessing import get_context
from pathlib import Path
from time import monotonic, perf_counter_ns

from heatstressbench.app.data.sharded import (
    MaterializedShard,
    PreparedDataset,
    ShardedDatasetAdapter,
    effective_wind_heights,
)
from heatstressbench.app.results import COMPONENT_SCHEMA_ID, result_store
from heatstressbench.app.run import terrain
from heatstressbench.app.run.common import now
from heatstressbench.app.run.engine.attempts import adopt_orphan, attempt_state
from heatstressbench.app.run.engine.planning import (
    owned_configuration,
    projection_record,
    result_path,
    scheduler_limits,
    state_key,
)
from heatstressbench.app.run.engine.recovery import execution_candidates
from heatstressbench.app.run.evidence import (
    cached_artifacts_present,
    cached_verified,
    record_unit_verification,
    seal_verification_coverage,
)
from heatstressbench.app.run.state import (
    STATE_FILENAME,
    keepalive,
    running_execution,
    set_phase,
    transition_unit,
    unit,
)
from heatstressbench.app.run.timings import record, record_many, record_scheduler_summary
from heatstressbench.app.run.units import ExecutionUnit
from heatstressbench.app.run.units import execute_unit as execute_container_unit
from heatstressbench.errors import RunError
from heatstressbench.framework.execution import remove_tree, run_process


@dataclass(frozen=True, slots=True)
class PreparedShard:
    shard: object
    materialized: MaterializedShard
    temporary: Path
    ready_at_ns: int


_PROCESS_ADAPTER: ShardedDatasetAdapter | None = None
_PROCESS_DATASET: object | None = None
_PROCESS_URBAN_MASK: object | None = None
_PROGRESS_HEARTBEAT_SECONDS = 300.0
_MAX_DETAILED_TARGET_UNITS = 20


def _progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def initialize_materializer_process(
    adapter: ShardedDatasetAdapter, dataset: object, urban_mask: object | None = None
) -> None:
    global _PROCESS_ADAPTER, _PROCESS_DATASET, _PROCESS_URBAN_MASK
    _PROCESS_ADAPTER = adapter
    _PROCESS_DATASET = dataset
    _PROCESS_URBAN_MASK = urban_mask


def materialize_shard_in_process(
    root: Path,
    shard: object,
    targets: tuple[str, ...],
    wind_heights: dict[str, int],
    submitted_at_ns: int,
    wind_terrains: dict[str, str] | None = None,
) -> PreparedShard:
    if _PROCESS_ADAPTER is None or _PROCESS_DATASET is None:
        raise RunError("materializer process is not initialized")
    return materialize_queued_shard(
        root,
        _PROCESS_ADAPTER,
        _PROCESS_DATASET,
        shard,
        targets,
        wind_heights,
        submitted_at_ns,
        wind_terrains,
        _PROCESS_URBAN_MASK,
    )


def execute_unit(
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
    invocation = target_record.get("invocation")
    diagnostics_supported = (
        isinstance(invocation, dict) and invocation.get("diagnostics_supported") is True
    )
    key = state_key(adapter, shard, target)
    destination = result_path(root, adapter, shard, target)
    previous = unit(root, key)
    previous_status = previous.get("status") if isinstance(previous, dict) else None
    if previous_status is not None and not isinstance(previous_status, str):
        raise RunError(f"run unit status differs: {key}")
    result_format = execution.get("result_format")
    if not isinstance(result_format, str):
        raise RunError("run result format differs")
    store = result_store(result_format, parquet=execution.get("parquet"))
    components_required = execution.get("evidence_schema_id") == COMPONENT_SCHEMA_ID
    if components_required and store.id != "csv":
        raise RunError("component decomposition requires CSV results")
    projected = materialized.targets.get(target)
    if (
        projected is None
        or projected.row_count != materialized.row_count
        or not projected.path.is_file()
        or not projected.path.resolve().is_relative_to(temporary.resolve())
    ):
        raise RunError("target shard materialization differs")
    if cached_verified(run, previous) and cached_artifacts_present(destination, previous):
        return True
    workload = projected.path
    adoption_state = previous
    adoption_attempt = None
    if previous is None or previous.get("status") != "running":
        adoption_state, adoption_attempt = attempt_state(previous, adapter, shard, target)
        adoption_state["projection"] = projection_record(materialized, projected)
    adopted = adopt_orphan(
        destination,
        adoption_state,
        projected,
        target=target,
        cycles=int(execution["cycles"]),
        configuration_sha256=str(configuration["sha256"]),
        image_id=str(image["resolved_id"]),
        result_format=store.id,
        parquet=execution.get("parquet"),
        components_required=components_required,
    )
    if adopted is not None:
        adopted["projection"] = projection_record(materialized, projected)
        record_unit_verification(run, adopted)
        transition_unit(root, key, adopted, expected_status=previous_status)
        return True
    if adoption_attempt is not None:
        assert isinstance(adoption_state, dict)
        state, attempt = adoption_state, adoption_attempt
    else:
        state, attempt = attempt_state(previous, adapter, shard, target)
    state["projection"] = projection_record(materialized, projected)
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
    transition_unit(root, key, state, expected_status=previous_status)
    finalization_timings: dict[str, int] = {}
    try:
        workload.chmod(0o444)
        executed = execute_container_unit(
            ExecutionUnit(
                target=target,
                purpose=str(run["purpose"]),  # type: ignore[arg-type]
                image_id=str(image["resolved_id"]),
                workload=workload,
                output=adapter_output,
                configuration=owned_configuration(root, target_record),
                configuration_sha256=str(configuration["sha256"]),
                cycles=int(execution["cycles"]),
                timeout_seconds=int(execution["timeout_seconds"]),
                container_name=name,
                log_path=log_path,
                environment={
                    "HSB_WORKLOAD_PROFILE": projected.projection_profile,
                    **(
                        {"HSB_DIAGNOSTICS": "1"}
                        if diagnostics_supported and execution["diagnostics"] is True
                        else {}
                    ),
                },
                runner=run_process,
            )
        )
        measurement = executed.measurement
        record(
            root,
            "container_execution",
            measurement.duration_ns,
            shard_id=adapter.shard_id(shard),
            target_id=target,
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
        if executed.artifact is None:
            raise RunError(f"{target}: adapter artifact was not bound")
        result = store.finalize(
            adapter_output,
            converted,
            workload,
            target=target,
            cycles=int(execution["cycles"]),
            configuration_sha256=str(configuration["sha256"]),
            image_id=str(image["resolved_id"]),
            workload_sha256=projected.sha256,
            operational_timings_ns=finalization_timings,
            components_required=components_required,
        )
        if diagnostics_supported and (
            (result.get("diagnostics") is not None) is not execution["diagnostics"]
        ):
            raise RunError("HeatStress.jl diagnostics execution differs")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            remove_tree(destination)
        converted.replace(destination)
        state.update({"failure": None, "result": result, "status": "succeeded"})
        record_unit_verification(run, state)
        return True
    except Exception as error:
        attempt["failure"] = str(error)
        state.update({"failure": str(error), "result": None, "status": "failed"})
        return False
    finally:
        attempt["completed_at_utc"] = now()
        remove_tree(adapter_output)
        remove_tree(converted)
        transition_unit(root, key, state, expected_status="running")
        record_many(
            root,
            finalization_timings,
            shard_id=adapter.shard_id(shard),
            target_id=target,
        )


def materialize_shard(
    root: Path,
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shard: object,
    targets: tuple[str, ...],
    wind_heights: dict[str, int],
    wind_terrains: dict[str, str] | None = None,
    urban_mask: object | None = None,
) -> PreparedShard:
    shard_id = adapter.shard_id(shard)
    temporary = Path(tempfile.mkdtemp(prefix=f".{root.name}-{shard_id}-", dir=root.parent))
    temporary.chmod(0o777)
    try:
        materialized = adapter.materialize_target_shards(
            dataset,
            shard,
            temporary / "workloads",
            targets,
            effective_wind_heights(targets, wind_heights),
            **(
                {"wind_terrains": wind_terrains, "urban_mask": urban_mask}
                if urban_mask is not None
                else {}
            ),
        )
        if (
            set(materialized.targets) != set(targets)
            or materialized.row_count < 1
            or materialized.row_count + materialized.rejected_rows
            != adapter.shard_record(shard).get("candidate_rows")
        ):
            raise RunError("target shard materialization coverage differs")
        return PreparedShard(shard, materialized, temporary, perf_counter_ns())
    except BaseException:
        remove_tree(temporary)
        raise


def materialize_queued_shard(
    root: Path,
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shard: object,
    targets: tuple[str, ...],
    wind_heights: dict[str, int],
    submitted_at_ns: int,
    wind_terrains: dict[str, str] | None = None,
    urban_mask: object | None = None,
) -> PreparedShard:
    started_at_ns = perf_counter_ns()
    prepared = materialize_shard(
        root, adapter, dataset, shard, targets, wind_heights, wind_terrains, urban_mask
    )
    prepared.materialized.operational_timings_ns["materialization_queue_wait_ns"] = (
        started_at_ns - submitted_at_ns
    )
    return prepared


def execute_prepared_shard(
    root: Path,
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    prepared: PreparedShard,
    *,
    report_targets: bool = False,
) -> bool:
    succeeded = True
    execution = run.get("execution")
    target_order = execution.get("target_order") if isinstance(execution, dict) else None
    if not isinstance(target_order, list):
        raise RunError("run target order differs")
    try:
        for index, target in enumerate(target_order, 1):
            unit_succeeded = execute_unit(
                root,
                run,
                adapter,
                prepared.shard,
                target,
                prepared.materialized,
                prepared.temporary,
            )
            if report_targets:
                status = "complete" if unit_succeeded else "failed"
                _progress(
                    f"[targets {index}/{len(target_order)}] "
                    f"{adapter.shard_id(prepared.shard)}/{target}: {status}"
                )
            if not unit_succeeded:
                succeeded = False
        return succeeded
    finally:
        remove_tree(prepared.temporary)


def execute_queued_shard(
    root: Path,
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    prepared: PreparedShard,
    *,
    report_targets: bool = False,
) -> bool:
    started_at_ns = perf_counter_ns()
    shard_id = adapter.shard_id(prepared.shard)
    record(
        root,
        "execution_queue_wait",
        started_at_ns - prepared.ready_at_ns,
        shard_id=shard_id,
    )
    try:
        return execute_prepared_shard(root, run, adapter, prepared, report_targets=report_targets)
    finally:
        record(root, "shard_execution", perf_counter_ns() - started_at_ns, shard_id=shard_id)


def _execute_running(
    root: Path,
    run: dict[str, object],
    prepared_dataset: PreparedDataset,
    shards: tuple[object, ...],
) -> dict[str, object]:
    adapter = prepared_dataset.adapter
    dataset = prepared_dataset.value
    succeeded = True
    execution_definition = run.get("execution")
    target_order = (
        execution_definition.get("target_order") if isinstance(execution_definition, dict) else None
    )
    if not isinstance(target_order, list) or not (root / STATE_FILENAME).is_file():
        raise RunError("run execution state is incomplete")
    selected_targets = tuple(target_order)
    wind_terrains = execution_definition.get("wind_terrain")
    urban_mask = terrain.mask(prepared_dataset)
    configured_wind_heights = execution_definition.get("wind_height_m")
    if not isinstance(configured_wind_heights, dict):
        raise RunError("run wind-height identity differs")
    wind_heights = effective_wind_heights(
        selected_targets,
        configured_wind_heights,
    )
    all_shards = shards
    candidates = execution_candidates(root, run, adapter, shards)
    candidate_shards = {shard_id for shard_id, _target in candidates}
    shards = tuple(shard for shard in shards if adapter.shard_id(shard) in candidate_shards)
    maximum_materializers, maximum_workers = scheduler_limits(run)
    shard_count = len(shards)
    target_unit_count = len(candidates)
    report_targets = shard_count * len(selected_targets) <= _MAX_DETAILED_TARGET_UNITS
    _progress(
        f"Run plan: {shard_count} pending shard{'s' if shard_count != 1 else ''}, "
        f"{target_unit_count} pending target unit{'s' if target_unit_count != 1 else ''} "
        f"({len(all_shards)} total shard{'s' if len(all_shards) != 1 else ''}; "
        f"workers={maximum_workers}, materializers={maximum_materializers})"
    )
    process_materialization = maximum_materializers > 1 and bool(
        getattr(adapter, "process_safe_materialization", False)
    )
    materializer = (
        ProcessPoolExecutor(
            max_workers=maximum_materializers,
            initializer=initialize_materializer_process,
            initargs=(adapter, dataset, urban_mask),
            mp_context=get_context("spawn"),
        )
        if process_materialization
        else ThreadPoolExecutor(max_workers=maximum_materializers)
    )
    executor = ThreadPoolExecutor(max_workers=maximum_workers)
    materializing: dict[Future[PreparedShard], object] = {}
    executing: dict[Future[bool], PreparedShard] = {}
    next_shard = 0
    max_materializing = 0
    max_executing = 0
    max_prepared_waiting = 0
    materialized_count = 0
    completed_count = 0
    last_shard_progress = monotonic()

    def observe_scheduler() -> None:
        nonlocal max_materializing, max_executing, max_prepared_waiting
        max_materializing = max(
            max_materializing, sum(not future.done() for future in materializing)
        )
        max_executing = max(max_executing, sum(not future.done() for future in executing))
        max_prepared_waiting = max(
            max_prepared_waiting, sum(future.done() for future in materializing)
        )

    def fill_materializers() -> None:
        nonlocal next_shard
        while len(materializing) < maximum_materializers and next_shard < len(shards):
            shard = shards[next_shard]
            next_shard += 1
            submitted_at_ns = perf_counter_ns()
            future = (
                materializer.submit(
                    materialize_shard_in_process,
                    root,
                    shard,
                    selected_targets,
                    wind_heights,
                    submitted_at_ns,
                    wind_terrains,
                )
                if process_materialization
                else materializer.submit(
                    materialize_queued_shard,
                    root,
                    adapter,
                    dataset,
                    shard,
                    selected_targets,
                    wind_heights,
                    submitted_at_ns,
                    wind_terrains,
                    urban_mask,
                )
            )
            materializing[future] = shard
            observe_scheduler()

    fill_materializers()
    try:
        while materializing or executing:
            observe_scheduler()
            progressed = False
            for future in tuple(executing):
                if not future.done():
                    continue
                prepared = executing.pop(future)
                shard_succeeded = future.result()
                if not shard_succeeded:
                    succeeded = False
                completed_count += 1
                status = "complete" if shard_succeeded else "failed"
                _progress(
                    f"[shards {completed_count}/{shard_count}] "
                    f"{adapter.shard_id(prepared.shard)}: {status}"
                )
                last_shard_progress = monotonic()
                progressed = True
            for future in tuple(materializing):
                if not future.done() or len(executing) >= maximum_workers:
                    continue
                materializing.pop(future)
                prepared = future.result()
                materialized_count += 1
                if materialized_count == 1:
                    _progress(
                        f"[materialized {materialized_count}/{shard_count}] "
                        f"{adapter.shard_id(prepared.shard)}: "
                        f"{prepared.materialized.row_count:,} accepted, "
                        f"{prepared.materialized.rejected_rows:,} rejected"
                    )
                record_many(
                    root,
                    prepared.materialized.operational_timings_ns,
                    shard_id=adapter.shard_id(prepared.shard),
                )
                execution = executor.submit(
                    execute_queued_shard,
                    root,
                    run,
                    adapter,
                    prepared,
                    report_targets=report_targets,
                )
                executing[execution] = prepared
                fill_materializers()
                observe_scheduler()
                progressed = True
            if not progressed:
                pending = tuple(
                    future for future in (*materializing, *executing) if not future.done()
                )
                if pending:
                    elapsed = monotonic() - last_shard_progress
                    completed, _ = wait(
                        pending,
                        timeout=max(0.0, _PROGRESS_HEARTBEAT_SECONDS - elapsed),
                        return_when=FIRST_COMPLETED,
                    )
                    if not completed:
                        active_materializers = sum(not future.done() for future in materializing)
                        active_executors = sum(not future.done() for future in executing)
                        _progress(
                            f"[run] {completed_count}/{shard_count} shards complete; "
                            f"{active_executors} running, "
                            f"{active_materializers} materializing"
                        )
                        last_shard_progress = monotonic()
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
    finally:
        observe_scheduler()
        record_scheduler_summary(
            root,
            maximum_materializers_configured=maximum_materializers,
            maximum_workers_configured=maximum_workers,
            max_materializing=max_materializing,
            max_executing=max_executing,
            max_prepared_waiting=max_prepared_waiting,
        )
    set_phase(
        root,
        "finalizing" if succeeded else "failed",
        section="execution",
        status="succeeded" if succeeded else "failed",
        failure=None if succeeded else "one or more execution units failed",
        terminal=not succeeded,
    )
    if not succeeded:
        raise RunError(f"sharded run has failed execution units; manifest: {root}")
    _progress(f"Shard execution complete: {completed_count}/{shard_count}")
    try:
        seal_verification_coverage(root, run, adapter, all_shards)
    except Exception as error:
        set_phase(
            root,
            "failed",
            section="verification",
            status="failed",
            failure=str(error),
            terminal=True,
        )
        raise
    return {**run, "status": "succeeded"}


def _execute(
    root: Path,
    run: dict[str, object],
    prepared_dataset: PreparedDataset,
    shards: tuple[object, ...],
) -> dict[str, object]:
    with running_execution(root):
        return _execute_running(root, run, prepared_dataset, shards)


def execute(
    root: Path,
    run: dict[str, object],
    prepared_dataset: PreparedDataset,
    shards: tuple[object, ...],
) -> dict[str, object]:
    prepared_dataset = terrain.restore(root, run, prepared_dataset)
    with keepalive(root):
        return _execute(root, run, prepared_dataset, shards)
