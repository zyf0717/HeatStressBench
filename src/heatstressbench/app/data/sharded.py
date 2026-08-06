"""Provider-neutral contracts for bounded campaign datasets."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Protocol

from heatstressbench.errors import CampaignError, RecordError
from heatstressbench.framework.records import read_object


@dataclass(frozen=True, slots=True)
class TargetShard:
    path: Path
    row_count: int
    sha256: str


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
    """Dataset operations required by the generic sharded campaign engine."""

    schema_id: str
    configuration_variant: str
    process_safe_materialization: bool

    def verify_dataset(self, root: Path) -> object: ...

    def dataset_identity(self, dataset: object) -> dict[str, object]: ...

    def select_dataset(self, dataset: object, start: date, end: date) -> object: ...

    def execution_shards(self, dataset: object, maximum_rows: int) -> tuple[object, ...]: ...

    def shard_id(self, shard: object) -> str: ...

    def shard_partition(self, shard: object) -> str: ...

    def shard_ordinal(self, shard: object) -> int: ...

    def shard_record(self, shard: object) -> dict[str, object]: ...

    def materialize_target_shards(
        self, dataset: object, shard: object, output: Path
    ) -> MaterializedShard: ...


def adapter_for_schema(schema_id: str) -> ShardedDatasetAdapter:
    """Resolve one explicitly supported sharded dataset schema."""

    from heatstressbench.app.data.era5_monthly_sharded import ADAPTER as era5_monthly
    from heatstressbench.app.data.era5_sharded import ADAPTER as era5

    adapters: tuple[ShardedDatasetAdapter, ...] = (era5, era5_monthly)
    for adapter in adapters:
        if adapter.schema_id == schema_id:
            return adapter
    raise CampaignError(f"sharded dataset schema is unsupported: {schema_id}")


def adapter_for_manifest(path: Path) -> ShardedDatasetAdapter | None:
    """Resolve a sharded adapter from a readable dataset manifest."""

    try:
        schema_id = read_object(path).get("schema_id")
    except RecordError:
        return None
    if not isinstance(schema_id, str):
        return None
    try:
        return adapter_for_schema(schema_id)
    except CampaignError:
        return None
