"""Preparation of immutable format-v2 campaign definitions."""

from __future__ import annotations

import uuid
from datetime import date
from pathlib import Path

from heatstressbench.app.campaigns import sharded as runtime
from heatstressbench.app.campaigns.sharded import (
    FORMAT_VERSION,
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
from heatstressbench.errors import CampaignError
from heatstressbench.framework.execution import remove_tree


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
    source_identity = runtime.resolve_source_identity()
    if source_identity["source_state"] == "dirty":
        raise CampaignError("HeatStressBench source tree is dirty")
    if output.exists() or output.is_symlink():
        raise CampaignError(f"campaign output already exists: {output}")
    if not isinstance(diagnostics, bool):
        raise CampaignError("campaign diagnostics setting must be boolean")
    if (
        not target_order
        or target_order != tuple(target for target in TARGETS if target in target_order)
    ):
        raise CampaignError("campaign target order must be a canonical nonempty subset")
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
        created = _now()
        campaign: dict[str, object] = {
            "completed_at_utc": None,
            "created_at_utc": created,
            "dataset": adapter.dataset_identity(source_dataset),
            "execution": {
                "cycles": cycles,
                "date_range": selection,
                "diagnostics": diagnostics,
                "maximum_rows_per_shard": maximum_rows_per_shard,
                "shard_order": [adapter.shard_record(shard) for shard in shards],
                "target_order": list(target_order),
                "timeout_seconds": effective_timeout,
            },
            "exploratory": True,
            "format_version": FORMAT_VERSION,
            "heatstressbench": source_identity,
            "id": f"campaign-{uuid.uuid4().hex}",
            "scheduler": {
                "maximum_materializers": maximum_materializers,
                "maximum_workers": maximum_workers,
                "mode": "shard-affine-direct-csv-v2",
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

