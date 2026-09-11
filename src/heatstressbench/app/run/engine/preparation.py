"""Preparation of immutable run definitions."""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path

from heatstressbench.app import provenance
from heatstressbench.app.contracts import (
    DECOMPOSITION_EVIDENCE_SCHEMA_ID,
    RunPurpose,
    purpose_contract,
)
from heatstressbench.app.data.sharded import PreparedDataset, effective_wind_heights
from heatstressbench.app.parquet import result_schema_id as parquet_result_schema_id
from heatstressbench.app.provenance import (
    capture_dirty_patch,
    capture_source_identity,
    require_execution_source,
)
from heatstressbench.app.results import result_store
from heatstressbench.app.run import terrain
from heatstressbench.app.run.common import now
from heatstressbench.app.run.common import write_manifest as _write
from heatstressbench.app.run.engine.planning import (
    MANIFEST_VERSION,
    TARGETS,
    configured_targets,
    date_range,
    execution_shards,
)
from heatstressbench.app.run.state import initialize as initialize_state
from heatstressbench.app.run.timeout import timeout_for_rows
from heatstressbench.app.wind import effective_wind_terrains
from heatstressbench.errors import RunError
from heatstressbench.framework.execution import remove_tree
from heatstressbench.framework.records import sha256_file


def prepare(
    prepared: PreparedDataset,
    output: Path,
    images: dict[str, dict[str, object]],
    *,
    cycles: int,
    timeout: int | None,
    maximum_rows_per_shard: int,
    maximum_workers: int,
    maximum_materializers: int,
    diagnostics: bool,
    parquet: object | None,
    target_order: tuple[str, ...],
    wind_heights: dict[str, int] | None = None,
    wind_terrains: dict[str, str] | None = None,
    input_bytes: bytes | None,
    pairwise: bool,
    dataset_availability: str | None,
    expected_targets: dict[str, object] | None,
    dataset_metadata: dict[str, object] | None,
    purpose: RunPurpose = "comparison",
) -> tuple[dict[str, object], PreparedDataset, tuple[object, ...]]:
    source_identity = capture_source_identity(provenance.resolve_source_identity)
    if output.exists() or output.is_symlink():
        raise RunError(f"run output already exists: {output}")
    if not isinstance(diagnostics, bool):
        raise RunError("run diagnostics setting must be boolean")
    if purpose not in {"comparison", "decomposition"}:
        raise RunError("sharded execution purpose differs")
    decomposition_dataset = prepared.adapter.schema_id == "hsb-wbgt-decomposition-sweep-v2"
    if decomposition_dataset != (purpose == "decomposition"):
        raise RunError("run purpose and dataset semantics differ")
    if (
        not target_order
        or len(target_order) != len(set(target_order))
        or not set(target_order) <= set(TARGETS)
    ):
        raise RunError("run target order must be a distinct nonempty subset")
    resolved_wind_heights = effective_wind_heights(target_order, wind_heights)
    resolved_wind_terrains = effective_wind_terrains(
        target_order, wind_terrains, variant=prepared.adapter.configuration_variant
    )
    if (
        not isinstance(maximum_workers, int)
        or isinstance(maximum_workers, bool)
        or maximum_workers < 1
    ):
        raise RunError("run maximum workers must be positive")
    if (
        not isinstance(maximum_materializers, int)
        or isinstance(maximum_materializers, bool)
        or maximum_materializers < 1
    ):
        raise RunError("run maximum materializers must be positive")
    if (
        not isinstance(cycles, int)
        or isinstance(cycles, bool)
        or cycles < 1
        or (
            timeout is not None
            and (not isinstance(timeout, int) or isinstance(timeout, bool) or timeout < 1)
        )
    ):
        raise RunError("run cycles and timeout must be positive")
    selection = date_range(prepared.start, prepared.end)
    adapter = prepared.adapter
    dataset = prepared.value
    dataset_path = prepared.root
    try:
        shards = execution_shards(adapter, dataset, maximum_rows_per_shard)
        output_format = adapter.result_format
        store = result_store(output_format, shard_count=len(shards), parquet=parquet)
    except Exception as error:
        if isinstance(error, RunError):
            raise
        raise RunError(str(error)) from error
    effective_timeout = timeout
    if effective_timeout is None:
        effective_timeout = timeout_for_rows(
            max(int(adapter.shard_record(shard)["candidate_rows"]) for shard in shards)
        )
    prepared = terrain.resolve(prepared, resolved_wind_terrains)
    target_records, configurations = configured_targets(
        images,
        adapter.configuration_variant,
        target_order,
        expected_targets,
        wind_heights=resolved_wind_heights,
        wind_terrains=resolved_wind_terrains,
        wind_terrain_source=terrain.record(prepared),
    )
    dataset_availability = dataset_availability or (
        "bundled"
        if adapter.schema_id
        in {
            "hsb-wbgt-input-v1",
            "hsb-wbgt-dataset-v1",
            "hsb-wbgt-decomposition-sweep-v2",
            "hsb-wbgt-nasa-power-hourly-sharded-v2",
        }
        else "external-content-addressed"
    )
    if dataset_availability not in {
        "bundled",
        "external-content-addressed",
        "external-source-required",
    }:
        raise RunError("run reproduction classification differs")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.mkdir()
    try:
        source_identity = capture_dirty_patch(source_identity, output)
        require_execution_source(
            source_identity, root=output, resolver=provenance.resolve_source_identity
        )
        input_record = None
        if input_bytes is not None:
            input_path = output / "input.yaml"
            input_path.write_bytes(input_bytes)
            input_path.chmod(0o444)
            input_record = {"path": "input.yaml", "sha256": sha256_file(input_path)}
        for target, configuration in configurations.items():
            destination = output / "targets" / f"{target}.json"
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(configuration.content)
            destination.chmod(0o444)
        bundled_dataset = output / "dataset"
        prepared = terrain.persist(output, prepared)
        shutil.copytree(dataset_path, bundled_dataset)
        dataset_record = dict(prepared.identity)
        dataset_record.update(dataset_metadata or {})
        dataset_record["source_path"] = "dataset"
        dataset_record["verification"] = prepared.verification
        supporting = getattr(adapter, "run_artifacts", lambda _dataset: {})(dataset)
        if supporting:
            records = []
            for role, source in supporting.items():
                destination = bundled_dataset / source.relative_to(dataset_path)
                records.append(
                    {
                        "path": destination.relative_to(output).as_posix(),
                        "role": role,
                        "sha256": sha256_file(destination),
                    }
                )
            dataset_record["analysis_artifacts"] = records
        created = now()
        contract = purpose_contract(purpose)
        run: dict[str, object] = {
            "analysis": {"pairwise": pairwise},
            "created_at_utc": created,
            "dataset": dataset_record,
            "execution": {
                "evidence_schema_id": (
                    DECOMPOSITION_EVIDENCE_SCHEMA_ID if purpose == "decomposition" else None
                ),
                "cycles": cycles,
                "date_range": selection,
                "diagnostics": diagnostics,
                "maximum_rows_per_shard": maximum_rows_per_shard,
                "result_format": output_format,
                "result_schema_id": (
                    parquet_result_schema_id(str(store.options["float_type"]))
                    if store.id == "parquet" and store.options is not None
                    else contract.artifact_schema_id
                ),
                "parquet": dict(store.options) if store.id == "parquet" else None,
                "shard_order": [adapter.shard_record(shard) for shard in shards],
                "target_order": list(target_order),
                "wind_height_m": resolved_wind_heights,
                "wind_terrain": resolved_wind_terrains,
                "wind_terrain_raster": terrain.record(prepared),
                "timeout_seconds": effective_timeout,
            },
            "heatstressbench": source_identity,
            "id": f"run-{uuid.uuid4().hex}",
            "input": input_record,
            "manifest_type": "run",
            "manifest_version": MANIFEST_VERSION,
            "metric": {
                "id": "wbgt",
                "operation_id": "liljegren-outdoor-wbgt-v1",
            },
            "purpose": purpose,
            "reproduction": {
                "dataset": dataset_availability,
                "format_version": 1,
                "runtime_images": "external-content-addressed",
                "upstream_sources": "external-identified",
            },
            "scheduler": {
                "maximum_materializers": maximum_materializers,
                "maximum_workers": maximum_workers,
                "mode": contract.scheduler,
                "timings": contract.timing,
            },
            "targets": target_records,
        }
        _write(output / "run-manifest.json", run)
        initialize_state(output, str(run["id"]))
        return run, prepared, shards
    except BaseException:
        remove_tree(output)
        raise
