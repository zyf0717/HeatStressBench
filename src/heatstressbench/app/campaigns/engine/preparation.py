"""Preparation of immutable campaign definitions."""

from __future__ import annotations

import uuid
from datetime import date
from pathlib import Path

from heatstressbench.app.campaigns import engine as runtime
from heatstressbench.app.campaigns.engine import (
    MANIFEST_VERSION,
    TARGETS,
    _configured_targets,
    _date_range,
    _execution_shards,
    _now,
    _select_dataset,
    _write,
)
from heatstressbench.app.campaigns.timeout import timeout_for_rows
from heatstressbench.app.data.sharded import ShardedDatasetAdapter
from heatstressbench.app.provenance import capture_source_identity
from heatstressbench.app.results import result_store
from heatstressbench.errors import CampaignError
from heatstressbench.framework.execution import remove_tree
from heatstressbench.framework.records import sha256_file


def _prepare(
    adapter: ShardedDatasetAdapter,
    dataset_path: Path,
    output: Path,
    images: dict[str, dict[str, object]],
    *,
    cycles: int,
    timeout: int | None,
    maximum_rows_per_shard: int,
    maximum_workers: int,
    maximum_materializers: int,
    diagnostics: bool,
    date_from: date | None,
    date_to: date | None,
    target_order: tuple[str, ...],
) -> tuple[dict[str, object], object, tuple[object, ...]]:
    source_identity = capture_source_identity(runtime.resolve_source_identity)
    if output.exists() or output.is_symlink():
        raise CampaignError(f"campaign output already exists: {output}")
    if not isinstance(diagnostics, bool):
        raise CampaignError("campaign diagnostics setting must be boolean")
    if (
        not target_order
        or len(target_order) != len(set(target_order))
        or not set(target_order) <= set(TARGETS)
    ):
        raise CampaignError("campaign target order must be a distinct nonempty subset")
    if (
        not isinstance(maximum_workers, int)
        or isinstance(maximum_workers, bool)
        or maximum_workers < 1
    ):
        raise CampaignError("campaign maximum workers must be positive")
    if (
        not isinstance(maximum_materializers, int)
        or isinstance(maximum_materializers, bool)
        or maximum_materializers < 1
    ):
        raise CampaignError("campaign maximum materializers must be positive")
    if (
        not isinstance(cycles, int)
        or isinstance(cycles, bool)
        or cycles < 1
        or (
            timeout is not None
            and (not isinstance(timeout, int) or isinstance(timeout, bool) or timeout < 1)
        )
    ):
        raise CampaignError("campaign cycles and timeout must be positive")
    selection = _date_range(date_from, date_to)
    try:
        source_dataset = adapter.verify_dataset(dataset_path)
        dataset = _select_dataset(adapter, source_dataset, selection)
        shards = _execution_shards(adapter, dataset, maximum_rows_per_shard)
        output_format = getattr(adapter, "result_format", "parquet")
        result_store(output_format, shard_count=len(shards))
    except Exception as error:
        if isinstance(error, CampaignError):
            raise
        raise CampaignError(str(error)) from error
    effective_timeout = timeout
    if effective_timeout is None:
        effective_timeout = timeout_for_rows(
            max(int(adapter.shard_record(shard)["candidate_rows"]) for shard in shards)
        )
    target_records, configurations = _configured_targets(
        images, adapter.configuration_variant, target_order
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.mkdir()
    try:
        for target, source in configurations.items():
            destination = output / "configurations" / f"{target}.json"
            destination.parent.mkdir(parents=True, exist_ok=True)
            runtime.shutil.copyfile(source, destination)
            destination.chmod(0o444)
        dataset_record = adapter.dataset_identity(source_dataset)
        supporting = getattr(adapter, "campaign_artifacts", lambda _dataset: {})(source_dataset)
        if supporting:
            records = []
            for role, source in supporting.items():
                destination = output / "dataset" / source.name
                destination.parent.mkdir(parents=True, exist_ok=True)
                runtime.shutil.copyfile(source, destination)
                destination.chmod(0o444)
                records.append(
                    {
                        "path": destination.relative_to(output).as_posix(),
                        "role": role,
                        "sha256": sha256_file(destination),
                    }
                )
            dataset_record["analysis_artifacts"] = records
        created = _now()
        campaign: dict[str, object] = {
            "completed_at_utc": None,
            "created_at_utc": created,
            "dataset": dataset_record,
            "execution": {
                "cycles": cycles,
                "date_range": selection,
                "diagnostics": diagnostics,
                "maximum_rows_per_shard": maximum_rows_per_shard,
                "result_format": output_format,
                "shard_order": [adapter.shard_record(shard) for shard in shards],
                "target_order": list(target_order),
                "timeout_seconds": effective_timeout,
            },
            "exploratory": True,
            "handler": "campaign",
            "heatstressbench": source_identity,
            "id": f"campaign-{uuid.uuid4().hex}",
            "manifest_type": "campaign",
            "manifest_version": MANIFEST_VERSION,
            "scheduler": {
                "maximum_materializers": maximum_materializers,
                "maximum_workers": maximum_workers,
                "mode": "shard-affine",
                "timings": "operational-only",
            },
            "status": "running",
            "targets": target_records,
            "updated_at_utc": created,
        }
        _write(output / "campaign.json", campaign)
        return campaign, dataset, shards
    except BaseException:
        remove_tree(output)
        raise
