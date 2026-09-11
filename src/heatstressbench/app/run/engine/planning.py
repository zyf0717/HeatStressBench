"""Pure planning and identity helpers shared by run engines."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from heatstressbench.app.data.sharded import (
    MaterializedShard,
    ShardedDatasetAdapter,
    TargetShard,
)
from heatstressbench.app.run.common import valid_image
from heatstressbench.app.run.manifests import RUN_MANIFEST_VERSION
from heatstressbench.app.run.state import unit_key
from heatstressbench.app.targets.capabilities import (
    ResolvedTargetConfiguration,
    resolve_target_configuration,
)
from heatstressbench.app.targets.service import check as check_target
from heatstressbench.app.targets.versions import default_version
from heatstressbench.app.wbgt.realistic import TARGETS as TARGETS
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.records import canonical_json, safe_relative, sha256_bytes

MANIFEST_VERSION = RUN_MANIFEST_VERSION
DEFAULT_MAXIMUM_ROWS_PER_SHARD = 1_055_544
DEFAULT_MAXIMUM_WORKERS = 1
DEFAULT_MAXIMUM_MATERIALIZERS = 1


def date_range(start: date | None, end: date | None) -> dict[str, str] | None:
    if start is None and end is None:
        return None
    if (
        not isinstance(start, date)
        or isinstance(start, datetime)
        or not isinstance(end, date)
        or isinstance(end, datetime)
        or start > end
    ):
        raise RunError("run date range must have ordered start and end dates")
    return {"end": end.isoformat(), "start": start.isoformat()}


def selected_dates(value: object) -> tuple[date, date] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not {"end", "start"} <= set(value):
        raise RunError("sharded run date range differs")
    try:
        start = date.fromisoformat(str(value["start"]))
        end = date.fromisoformat(str(value["end"]))
    except ValueError as error:
        raise RunError("sharded run date range differs") from error
    if value != {"end": end.isoformat(), "start": start.isoformat()} or start > end:
        raise RunError("sharded run date range differs")
    return start, end


def state_key(adapter: ShardedDatasetAdapter, shard: object, target: str) -> str:
    return unit_key(adapter.shard_id(shard), target)


def result_path(root: Path, adapter: ShardedDatasetAdapter, shard: object, target: str) -> Path:
    try:
        partition = safe_relative(adapter.shard_partition(shard))
    except RecordError as error:
        raise RunError("run shard partition is unsafe") from error
    return root / "results" / partition / f"{adapter.shard_ordinal(shard):04d}" / target


def execution_shards(
    adapter: ShardedDatasetAdapter, dataset: object, maximum_rows: object
) -> tuple[object, ...]:
    if not isinstance(maximum_rows, int) or isinstance(maximum_rows, bool) or maximum_rows < 1:
        raise RunError("maximum rows per shard must be positive")
    shards = adapter.execution_shards(dataset, maximum_rows)
    if not shards:
        raise RunError("sharded dataset produced no execution shards")
    identities: set[str] = set()
    locations: set[tuple[str, int]] = set()
    for shard in shards:
        shard_id = adapter.shard_id(shard)
        partition = adapter.shard_partition(shard)
        ordinal = adapter.shard_ordinal(shard)
        record = adapter.shard_record(shard)
        candidate_rows = record.get("candidate_rows")
        try:
            safe_relative(partition)
        except RecordError as error:
            raise RunError("run shard partition is unsafe") from error
        if (
            not shard_id
            or record.get("id") != shard_id
            or not isinstance(ordinal, int)
            or isinstance(ordinal, bool)
            or ordinal < 1
            or record.get("ordinal") != ordinal
            or not isinstance(candidate_rows, int)
            or isinstance(candidate_rows, bool)
            or candidate_rows < 1
            or (getattr(adapter, "enforce_maximum_rows", True) and candidate_rows > maximum_rows)
            or shard_id in identities
            or (partition, ordinal) in locations
        ):
            raise RunError("sharded dataset execution plan differs")
        identities.add(shard_id)
        locations.add((partition, ordinal))
    return shards


def configured_targets(
    images: dict[str, dict[str, object]],
    configuration_variant: str,
    target_order: tuple[str, ...],
    expected: dict[str, object] | None = None,
    *,
    wind_heights: dict[str, int] | None = None,
    wind_terrains: dict[str, str] | None = None,
    wind_terrain_source: dict[str, object] | None = None,
) -> tuple[dict[str, dict[str, object]], dict[str, ResolvedTargetConfiguration]]:
    if set(images) != set(target_order) or any(not valid_image(image) for image in images.values()):
        raise RunError("run image identities differ")
    records: dict[str, dict[str, object]] = {}
    configurations: dict[str, ResolvedTargetConfiguration] = {}
    for target in target_order:
        image_version = images[target].get("target_version", default_version(target))
        if not isinstance(image_version, str) or not image_version:
            raise RunError(f"run target version is unavailable: {target}")
        checked = check_target(target, image_version)
        image_record = dict(images[target])
        image_record.setdefault("target_version", image_version)
        image_record.setdefault("version_resolution", checked["version"])
        recipe = checked["recipe"]
        assert isinstance(recipe, dict)
        configuration = resolve_target_configuration(
            target,
            configuration_variant,
            image_version,
            wind_height_m=(wind_heights or {}).get(target, 10),
            wind_terrain=(wind_terrains or {}).get(target),
            wind_terrain_source=wind_terrain_source,
        )
        configurations[target] = configuration
        records[target] = {
            "configuration": {
                "capability_sha256": configuration.capability_sha256,
                "id": configuration.id,
                "path": f"targets/{target}.json",
                "sha256": configuration.sha256,
            },
            "image": image_record,
            "invocation": {"diagnostics_supported": target == "heatstress-jl"},
            "display_name": recipe.get("display_name", target),
            "adapter_build_sha256": sha256_bytes(canonical_json(checked["files"])),
            "redistribution": recipe.get("license"),
            "recipe_sha256": checked["recipe_sha256"],
            "upstream": checked["upstream"],
            "version": image_record["version_resolution"],
        }
        if expected is None:
            continue
        recorded = expected.get(target)
        if not isinstance(recorded, dict):
            raise RunError(f"resolved rerun target is unavailable: {target}")
        for field in (
            "adapter_build_sha256",
            "image",
            "invocation",
            "recipe_sha256",
            "upstream",
            "version",
        ):
            if records[target][field] != recorded.get(field):
                raise RunError(f"resolved rerun target identity differs: {target}/{field}")
        recorded_configuration = recorded.get("configuration")
        if not isinstance(recorded_configuration, dict) or any(
            records[target]["configuration"].get(field)  # type: ignore[union-attr]
            != recorded_configuration.get(field)
            for field in ("capability_sha256", "id", "sha256")
        ):
            raise RunError(f"resolved rerun target configuration differs: {target}")
    return records, configurations


def owned_configuration(root: Path, target_record: dict[str, object]) -> Path:
    configuration = target_record.get("configuration")
    if not isinstance(configuration, dict) or not isinstance(configuration.get("path"), str):
        raise RunError("run target configuration is malformed")
    try:
        path = root / safe_relative(str(configuration["path"]))
        resolved = path.resolve(strict=True)
    except (OSError, RecordError) as error:
        raise RunError("run target configuration path is unsafe") from error
    if path.is_symlink() or not resolved.is_relative_to(root):
        raise RunError("run target configuration path is unsafe")
    return resolved


def projection_record(materialized: MaterializedShard, projected: TargetShard) -> dict[str, object]:
    return {
        "accepted_rows": materialized.row_count,
        "materialization_sha256": materialized.materialization_sha256,
        "rejected_rows": materialized.rejected_rows,
        "rejection_counts": materialized.rejection_counts,
        "row_ids_sha256": materialized.row_ids_sha256,
        "projection_profile": projected.projection_profile,
        "workload_schema_id": projected.schema_id,
        "workload_sha256": projected.sha256,
    }


def scheduler_limits(run: dict[str, object]) -> tuple[int, int]:
    scheduler = run.get("scheduler")
    if (
        not isinstance(scheduler, dict)
        or set(scheduler) != {"maximum_materializers", "maximum_workers", "mode", "timings"}
        or scheduler.get("mode") != "shard-affine"
        or scheduler.get("timings") != "operational-only"
        or not isinstance(scheduler.get("maximum_materializers"), int)
        or isinstance(scheduler.get("maximum_materializers"), bool)
        or int(scheduler["maximum_materializers"]) < 1
        or not isinstance(scheduler.get("maximum_workers"), int)
        or isinstance(scheduler.get("maximum_workers"), bool)
        or int(scheduler["maximum_workers"]) < 1
    ):
        raise RunError("sharded run scheduler definition differs")
    return int(scheduler["maximum_materializers"]), int(scheduler["maximum_workers"])
