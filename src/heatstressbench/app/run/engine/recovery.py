"""Manifest-backed dataset restoration and run recovery."""

from __future__ import annotations

from pathlib import Path

from heatstressbench.app import provenance
from heatstressbench.app.contracts import purpose_contract
from heatstressbench.app.data.sharded import PreparedDataset, ShardedDatasetAdapter, prepare_dataset
from heatstressbench.app.parquet import result_schema_id as parquet_result_schema_id
from heatstressbench.app.results import result_store
from heatstressbench.app.run import terrain
from heatstressbench.app.run.engine.planning import (
    execution_shards,
    result_path,
    scheduler_limits,
    selected_dates,
    state_key,
)
from heatstressbench.app.run.evidence import committed_artifacts_present
from heatstressbench.app.run.manifests import load_run
from heatstressbench.app.run.state import incomplete_units, set_phase, unit_keys
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.app.wind import effective_wind_terrains
from heatstressbench.errors import ExecutionError, RunError
from heatstressbench.framework.execution import inspect_image


def load_manifest(root: Path, *, terminal: bool) -> dict[str, object]:
    loaded = load_run(root)
    run = loaded.manifest
    state = loaded.state
    execution_state = state.get("execution")
    if not isinstance(execution_state, dict):
        raise RunError("run execution state differs")
    status = execution_state.get("status")
    if terminal and status not in {"failed", "succeeded"}:
        raise RunError("run execution is not terminal")
    return {
        **run,
        "completed_at_utc": execution_state.get("completed_at_utc"),
        "status": status,
        "updated_at_utc": state.get("updated_at_utc"),
    }


def restore_dataset(
    root: Path,
    run: dict[str, object],
    override: Path | None,
    external_source: Path | None = None,
) -> PreparedDataset:
    record = run.get("dataset")
    if (
        not isinstance(record, dict)
        or not isinstance(record.get("schema_id"), str)
        or not isinstance(record.get("source_path"), str)
    ):
        raise RunError("sharded run dataset identity differs")
    recorded_path = Path(str(record["source_path"]))
    path = (
        override.absolute()
        if override is not None
        else (root / recorded_path).absolute()
        if not recorded_path.is_absolute()
        else recorded_path
    )
    try:
        execution = run.get("execution")
        selection = execution.get("date_range") if isinstance(execution, dict) else object()
        selected = selected_dates(selection)
        prepared = prepare_dataset(
            path,
            start=selected[0] if selected is not None else None,
            end=selected[1] if selected is not None else None,
            external_source=external_source,
        )
        if prepared.adapter.schema_id != record["schema_id"]:
            raise RunError("sharded run dataset identity differs")
    except Exception as error:
        raise RunError(str(error)) from error
    current_identity = prepared.identity
    expected_identity = {**record, "source_path": str(path)}
    if (
        any(
            expected_identity.get(key) != value
            for key, value in current_identity.items()
            if key != "preset"
        )
        or record.get("verification") != prepared.verification
    ):
        raise RunError("sharded run dataset identity differs")
    return terrain.restore(root, run, prepared)


def run_shards(run: dict[str, object], prepared: PreparedDataset) -> tuple[object, ...]:
    adapter = prepared.adapter
    dataset = prepared.value
    scheduler_limits(run)
    execution = run.get("execution")
    if (
        not isinstance(execution, dict)
        or not {
            "cycles",
            "date_range",
            "diagnostics",
            "maximum_rows_per_shard",
            "parquet",
            "result_format",
            "shard_order",
            "target_order",
            "timeout_seconds",
            "wind_height_m",
            "wind_terrain",
        }
        <= set(execution)
        or not isinstance(execution.get("target_order"), list)
        or not execution["target_order"]
        or len(execution["target_order"]) != len(set(execution["target_order"]))
        or not set(execution["target_order"]) <= set(TARGETS)
        or not isinstance(execution.get("diagnostics"), bool)
        or not isinstance(execution.get("result_format"), str)
        or not isinstance(execution.get("wind_height_m"), dict)
        or not isinstance(execution.get("wind_terrain"), dict)
        or not isinstance(execution.get("cycles"), int)
        or isinstance(execution.get("cycles"), bool)
        or int(execution["cycles"]) < 1
        or not isinstance(execution.get("timeout_seconds"), int)
        or isinstance(execution.get("timeout_seconds"), bool)
        or int(execution["timeout_seconds"]) < 1
    ):
        raise RunError("sharded run execution definition differs")
    effective_wind_terrains(tuple(execution["target_order"]), execution["wind_terrain"])
    try:
        shards = execution_shards(adapter, dataset, execution.get("maximum_rows_per_shard"))
    except Exception as error:
        raise RunError(str(error)) from error
    if execution.get("shard_order") != [adapter.shard_record(shard) for shard in shards]:
        raise RunError("sharded run execution order differs")
    store = result_store(
        execution["result_format"],
        shard_count=len(shards),
        parquet=execution.get("parquet"),
    )
    expected_schema_id = (
        parquet_result_schema_id(str(store.options["float_type"]))
        if store.id == "parquet" and store.options is not None
        else purpose_contract(run.get("purpose")).artifact_schema_id
    )
    if execution.get("result_schema_id") != expected_schema_id or (
        store.id == "csv" and execution.get("parquet") is not None
    ):
        raise RunError("sharded run result storage differs")
    return shards


def require_images(
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    shards: tuple[object, ...],
    root: Path,
) -> None:
    targets = run.get("targets")
    assert isinstance(targets, dict)
    execution = run.get("execution")
    assert isinstance(execution, dict)
    target_order = execution.get("target_order")
    assert isinstance(target_order, list)
    candidates = execution_candidates(root, run, adapter, shards)
    incomplete = {target for _shard, target in candidates}
    for target in incomplete:
        record = targets[target]
        assert isinstance(record, dict)
        image = record.get("image")
        assert isinstance(image, dict)
        try:
            inspect_image(str(image["resolved_id"]))
        except ExecutionError as error:
            raise RunError(f"run image is unavailable: {target}") from error


def execution_candidates(
    root: Path,
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    shards: tuple[object, ...],
) -> set[tuple[str, str]]:
    execution = run.get("execution")
    target_order = execution.get("target_order") if isinstance(execution, dict) else None
    if not isinstance(target_order, list):
        raise RunError("run target order differs")
    existing = unit_keys(root)
    incomplete = {record[0] for record in incomplete_units(root)}
    candidates: set[tuple[str, str]] = set()
    for shard in shards:
        shard_id = adapter.shard_id(shard)
        for target in target_order:
            key = state_key(adapter, shard, target)
            if (
                key not in existing
                or key in incomplete
                or not committed_artifacts_present(
                    result_path(root, adapter, shard, target), run, target
                )
            ):
                candidates.add((shard_id, target))
    return candidates


def resume(
    root: Path,
    *,
    dataset: Path | None = None,
    external_source: Path | None = None,
) -> dict[str, object]:
    from heatstressbench.app.run.engine.execution import execute
    from heatstressbench.app.run.engine.validation import verify_prepared

    root = root.resolve()
    run = load_manifest(root, terminal=False)
    provenance.require_execution_source(
        run.get("heatstressbench"), root=root, resolver=provenance.resolve_source_identity
    )
    prepared = restore_dataset(root, run, dataset, external_source)
    shards = run_shards(run, prepared)
    needs_execution = bool(execution_candidates(root, run, prepared.adapter, shards))
    if not needs_execution:
        if run.get("status") not in {"failed", "succeeded"}:
            raise RunError("run execution is not terminal")
        if run.get("status") == "failed":
            set_phase(root, "finalizing", section="execution", status="succeeded")
        return {**verify_prepared(root, prepared), "resumed_execution": False}
    require_images(run, prepared.adapter, shards, root)
    return {**execute(root, run, prepared, shards), "resumed_execution": True}
