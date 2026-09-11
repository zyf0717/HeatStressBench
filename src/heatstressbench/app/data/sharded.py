"""Provider-neutral contracts for bounded run datasets."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from heatstressbench.app.wind import CONFIGURABLE_WIND_TARGETS
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.records import canonical_json, read_object, sha256_bytes

if TYPE_CHECKING:
    from heatstressbench.app.data.era5.gurs import TerrainGrid


def effective_wind_heights(
    targets: tuple[str, ...], values: Mapping[str, object] | None = None
) -> dict[str, int]:
    """Validate and complete the target wind-height projection contract."""

    supplied = {} if values is None else dict(values)
    if set(supplied) - set(targets):
        raise RunError("target wind-height configuration differs")
    result: dict[str, int] = {}
    for target in targets:
        height = supplied.get(target, 10)
        if (
            isinstance(height, bool)
            or not isinstance(height, int)
            or height not in {2, 10}
            or (target not in CONFIGURABLE_WIND_TARGETS and height != 10)
        ):
            raise RunError(f"target wind height differs: {target}")
        result[target] = height
    return result


@dataclass(frozen=True, slots=True)
class TargetShard:
    path: Path
    row_count: int
    sha256: str
    projection_profile: str = ""
    schema_id: str = "hsb-wbgt-target-workload-csv-v1"


@dataclass(frozen=True, slots=True)
class MaterializedShard:
    row_count: int
    rejected_rows: int
    row_ids_sha256: str
    rejection_counts: dict[str, int]
    materialization_sha256: str
    targets: dict[str, TargetShard]
    operational_timings_ns: dict[str, int] = field(default_factory=dict, compare=False)


class ShardedDatasetAdapter(Protocol):
    """Dataset operations required by the generic sharded run engine."""

    schema_id: str
    configuration_variant: str
    process_safe_materialization: bool
    result_format: str

    def verify_dataset(self, root: Path, external_source: Path | None = None) -> object: ...

    def verify_selected_dataset(
        self, root: Path, start: date, end: date, external_source: Path | None = None
    ) -> object: ...

    def dataset_identity(self, dataset: object) -> dict[str, object]: ...

    def select_dataset(self, dataset: object, start: date, end: date) -> object: ...

    def execution_shards(self, dataset: object, maximum_rows: int) -> tuple[object, ...]: ...

    def shard_id(self, shard: object) -> str: ...

    def shard_partition(self, shard: object) -> str: ...

    def shard_ordinal(self, shard: object) -> int: ...

    def shard_record(self, shard: object) -> dict[str, object]: ...

    def materialize_target_shards(
        self,
        dataset: object,
        shard: object,
        output: Path,
        targets: tuple[str, ...],
        wind_heights: Mapping[str, object] | None = None,
        wind_terrains: Mapping[str, object] | None = None,
        urban_mask: object | None = None,
    ) -> MaterializedShard: ...


@dataclass(frozen=True, slots=True)
class PreparedDataset:
    """One dataset verified and resolved for a single run invocation."""

    root: Path
    adapter: ShardedDatasetAdapter
    value: object
    identity: dict[str, object]
    verification: dict[str, object]
    start: date | None = None
    end: date | None = None
    terrain: TerrainGrid | None = None


def prepare_dataset(
    root: Path,
    *,
    start: date | None = None,
    end: date | None = None,
    verified: object | None = None,
    external_source: Path | None = None,
) -> PreparedDataset:
    """Create the mandatory verified boundary consumed by run engines."""

    if (start is None) != (end is None) or (start is not None and end is not None and start > end):
        raise RunError("dataset preparation date range is invalid")
    root = root.resolve()
    adapter = adapter_for_manifest(root / "manifest.json")
    if adapter is None:
        raise RunError("dataset does not declare a supported sharded schema")
    value = verified
    if value is None:
        value = (
            adapter.verify_selected_dataset(root, start, end, external_source)
            if start is not None and end is not None
            else adapter.verify_dataset(root, external_source)
        )
    identity = adapter.dataset_identity(value)
    if not isinstance(identity, dict):
        raise RunError("prepared dataset identity differs")
    scope: dict[str, object] = {"kind": "complete"}
    if start is not None and end is not None:
        scope = {"date_from": start.isoformat(), "date_to": end.isoformat(), "kind": "selected"}
    verification = {"method": "adapter-schema-and-content-v1", "scope": scope}
    return PreparedDataset(root, adapter, value, identity, verification, start, end)


@dataclass(frozen=True, slots=True)
class SingleShard:
    id: str
    candidate_rows: int


@dataclass(frozen=True, slots=True)
class SingleShardDataset:
    preset: str
    variant: str
    bundle: object


class SingleShardAdapter:
    """Expose an ordinary WBGT bundle through the common run contract."""

    process_safe_materialization = False
    result_format = "csv"
    enforce_maximum_rows = False

    def __init__(self, schema_id: str, preset: str, variant: str) -> None:
        self.schema_id = schema_id
        self.configuration_variant = variant
        self.preset = preset
        self.variant = variant

    def verify_dataset(self, root: Path, external_source: Path | None = None) -> SingleShardDataset:
        if external_source is not None:
            raise RunError("dataset does not accept an external source")
        from heatstressbench.app.data.adapters import wbgt_bundle

        preset, variant, bundle = wbgt_bundle(root)
        if preset != self.preset or variant != self.variant or bundle.schema_id != self.schema_id:
            raise RunError("dataset run handler differs from its manifest")
        return SingleShardDataset(preset, variant, bundle)

    def verify_selected_dataset(
        self,
        root: Path,
        start: date,
        end: date,
        external_source: Path | None = None,
    ) -> SingleShardDataset:
        return self.select_dataset(self.verify_dataset(root, external_source), start, end)

    def dataset_identity(self, dataset: object) -> dict[str, object]:
        value = self._dataset(dataset)
        bundle = value.bundle
        return {
            "accepted_rows": bundle.accepted_rows,  # type: ignore[attr-defined]
            "bundle_id": bundle.bundle_id,  # type: ignore[attr-defined]
            "classification": bundle.classification,  # type: ignore[attr-defined]
            "preset": value.preset,
            "result_format": self.result_format,
            "schema_id": self.schema_id,
            "source_path": str(bundle.root),  # type: ignore[attr-defined]
        }

    def select_dataset(self, dataset: object, start: date, end: date) -> SingleShardDataset:
        raise RunError("dataset does not support date selection")

    def execution_shards(self, dataset: object, maximum_rows: int) -> tuple[object, ...]:
        value = self._dataset(dataset)
        bundle = value.bundle
        rows = bundle.accepted_rows + bundle.rejected_rows  # type: ignore[attr-defined]
        return (SingleShard(f"{value.preset}-all", rows),)

    def shard_id(self, shard: object) -> str:
        return self._shard(shard).id

    def shard_partition(self, shard: object) -> str:
        self._shard(shard)
        return "all"

    def shard_ordinal(self, shard: object) -> int:
        self._shard(shard)
        return 1

    def shard_record(self, shard: object) -> dict[str, object]:
        value = self._shard(shard)
        return {
            "candidate_rows": value.candidate_rows,
            "id": value.id,
            "ordinal": 1,
            "partition": "all",
        }

    def materialize_target_shards(
        self,
        dataset: object,
        shard: object,
        output: Path,
        targets: tuple[str, ...] | None = None,
        wind_heights: Mapping[str, object] | None = None,
        wind_terrains: Mapping[str, object] | None = None,
        urban_mask: object | None = None,
    ) -> MaterializedShard:
        from heatstressbench.app.data.decomposition import project_decomposition_workload
        from heatstressbench.app.wbgt.realistic import (
            TARGETS,
            project_canonical_workload,
            project_gridded_realistic_workload,
            project_realistic_workload,
            projected_wind_values,
            projection_profile,
            validate_canonical_projection_maps,
            validate_gridded_projection_maps,
            validate_projection_maps,
        )

        value = self._dataset(dataset)
        selected_targets = TARGETS if targets is None else targets
        effective_heights = effective_wind_heights(selected_targets, wind_heights)
        if urban_mask is not None or (wind_terrains and "auto" in wind_terrains.values()):
            raise RunError("wind_terrain: auto requires ERA5; specify urban or rural")
        if (
            not selected_targets
            or len(selected_targets) != len(set(selected_targets))
            or not set(selected_targets) <= set(TARGETS)
        ):
            raise RunError("target projection selection differs")
        source = value.bundle.artifacts.get("data")  # type: ignore[attr-defined]
        if not isinstance(source, Path) or not source.is_file():
            raise RunError("dataset has no executable data artifact")
        self._shard(shard)
        output.mkdir(parents=True)
        maps = output / "maps"
        projector = (
            project_canonical_workload
            if value.variant == "generated"
            else project_decomposition_workload
            if value.variant == "decomposition"
            else project_realistic_workload
            if value.variant == "nasa-power"
            else project_gridded_realistic_workload
        )
        target_shards: dict[str, TargetShard] = {}
        map_paths: dict[str, Path] = {}
        two_metre_winds = (
            projected_wind_values(source, value.variant, 2)
            if 2 in effective_heights.values()
            else None
        )
        materialized_profiles: dict[str, tuple[TargetShard, Path]] = {}
        for target in selected_targets:
            height = effective_heights[target]
            profile = projection_profile(value.variant, target, height)
            existing = materialized_profiles.get(profile)
            if existing is not None:
                target_shards[target], map_paths[target] = existing
                continue
            workload = output / f"{profile}.csv"
            row_map = maps / f"{profile}.csv"
            projected = (
                projector(source, workload, row_map, target)
                if height == 10
                else projector(
                    source,
                    workload,
                    row_map,
                    target,
                    wind_height_m=height,
                    wind_values=two_metre_winds,
                )
            )
            target_shards[target] = TargetShard(
                workload, projected.row_count, projected.input_sha256, profile
            )
            map_paths[target] = row_map
            materialized_profiles[profile] = (target_shards[target], row_map)
        if value.variant in {"generated", "decomposition"}:
            validate_canonical_projection_maps(map_paths)
        elif value.variant == "nasa-power":
            validate_projection_maps(map_paths)
        else:
            validate_gridded_projection_maps(map_paths)
        identity = {target: projected.sha256 for target, projected in target_shards.items()}
        materialization_sha256 = sha256_bytes(canonical_json(identity))
        first_map = map_paths[next(iter(map_paths))]
        from heatstressbench.framework.records import sha256_file

        bundle = value.bundle
        return MaterializedShard(
            bundle.accepted_rows,  # type: ignore[attr-defined]
            bundle.rejected_rows,  # type: ignore[attr-defined]
            sha256_file(first_map),
            {},
            materialization_sha256,
            target_shards,
        )

    def run_artifacts(self, dataset: object) -> dict[str, Path]:
        bundle = self._dataset(dataset).bundle
        return {
            role: path
            for role in ("design", "design-cases")
            if isinstance((path := bundle.artifacts.get(role)), Path)  # type: ignore[attr-defined]
        }

    @staticmethod
    def _shard(shard: object) -> SingleShard:
        if not isinstance(shard, SingleShard):
            raise RunError("single-shard execution identity differs")
        return shard

    def _dataset(self, dataset: object) -> SingleShardDataset:
        if not isinstance(dataset, SingleShardDataset):
            raise RunError("single-shard dataset identity differs")
        return dataset


_SINGLE_SHARD_SCHEMAS = {
    "hsb-wbgt-input-v1": ("generator-n", "generated"),
    "hsb-wbgt-dataset-v1": ("local-csv", "generated"),
    "hsb-wbgt-decomposition-sweep-v2": ("decomposition-sweep", "decomposition"),
}


def adapter_for_schema(schema_id: str) -> ShardedDatasetAdapter:
    """Resolve one explicitly supported sharded dataset schema."""

    from heatstressbench.app.data.era5.monthly import ADAPTER as era5_monthly
    from heatstressbench.app.data.era5.sharded import ADAPTER as era5
    from heatstressbench.app.data.nasa_power.sharded import ADAPTER as nasa_power

    adapters: tuple[ShardedDatasetAdapter, ...] = (era5, era5_monthly, nasa_power)
    for adapter in adapters:
        if adapter.schema_id == schema_id:
            return adapter
    single = _SINGLE_SHARD_SCHEMAS.get(schema_id)
    if single is not None:
        return SingleShardAdapter(schema_id, *single)
    raise RunError(f"sharded dataset schema is unsupported: {schema_id}")


def adapter_for_manifest(path: Path) -> ShardedDatasetAdapter | None:
    """Resolve a sharded adapter from a readable dataset manifest."""

    try:
        manifest = read_object(path)
        schema_id = manifest.get("schema_id")
        if not isinstance(schema_id, str):
            schema = manifest.get("schema")
            if isinstance(schema, str):
                schema_id = schema
            elif isinstance(schema, dict):
                schema_id = schema.get("id")
    except RecordError:
        return None
    if not isinstance(schema_id, str):
        return None
    try:
        return adapter_for_schema(schema_id)
    except RunError:
        return None
