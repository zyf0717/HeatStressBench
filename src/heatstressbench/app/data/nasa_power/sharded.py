"""Annual execution adapter for normalized NASA POWER bundles."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import BinaryIO

from heatstressbench.app.data.nasa_power.bundle import verify_nasa_power_bundle
from heatstressbench.app.data.nasa_power.source import (
    HEADER,
    LOCATIONS,
    REJECTIONS_FILENAME,
    SCHEMA_ID,
    WORKLOAD_FILENAME,
    PowerBundleSummary,
    PowerPartition,
)
from heatstressbench.app.data.sharded import (
    MaterializedShard,
    TargetShard,
    effective_wind_heights,
)
from heatstressbench.app.wbgt.realistic import (
    TARGETS,
    project_realistic_workload,
    validate_projection_maps,
)
from heatstressbench.errors import BundleError, RunError
from heatstressbench.framework.records import canonical_json, sha256_bytes, sha256_file

WORKLOAD_HEADER = (",".join(HEADER) + "\n").encode("ascii")


@dataclass(frozen=True, slots=True)
class NasaRunPartition:
    source: PowerPartition
    start: date
    end: date
    candidate_rows: int
    row_count: int
    rejected_row_count: int


@dataclass(frozen=True, slots=True)
class NasaRunDataset:
    summary: PowerBundleSummary
    partitions: tuple[NasaRunPartition, ...]


@dataclass(frozen=True, slots=True)
class NasaExecutionShard:
    id: str
    partition: NasaRunPartition


def _range_lines(stream: BinaryIO, bounds: tuple[int, int]) -> Iterator[bytes]:
    start, end = bounds
    if start < 0 or end < start:
        raise BundleError("NASA POWER artifact range differs")
    stream.seek(start)
    remaining = end - start
    while remaining:
        line = stream.readline()
        if not line or len(line) > remaining or not line.endswith(b"\n"):
            raise BundleError("NASA POWER artifact range is not line-aligned")
        remaining -= len(line)
        yield line


def _workload_date(line: bytes) -> bytes:
    fields = line.split(b",", 4)
    if len(fields) != 5 or len(fields[3]) < 10:
        raise BundleError("NASA POWER workload row is malformed")
    return fields[3][:10]


def _rejection_date(line: bytes) -> bytes:
    row_id = line.split(b",", 1)[0]
    stamp = row_id.rsplit(b"-", 1)[-1]
    if len(stamp) != 10 or not stamp.isdigit():
        raise BundleError("NASA POWER rejection row is malformed")
    return stamp[:4] + b"-" + stamp[4:6] + b"-" + stamp[6:8]


def _selected(line_date: bytes, start: date, end: date) -> bool:
    return start.isoformat().encode("ascii") <= line_date <= end.isoformat().encode("ascii")


def _counts(root: Path, partition: PowerPartition, start: date, end: date) -> tuple[int, int]:
    if start == partition.start and end == partition.end:
        return partition.row_count, partition.rejected_row_count
    accepted = 0
    with (root / WORKLOAD_FILENAME).open("rb") as stream:
        for line in _range_lines(stream, partition.ranges["workload"]):
            accepted += _selected(_workload_date(line), start, end)
    rejected = 0
    with (root / REJECTIONS_FILENAME).open("rb") as stream:
        for line in _range_lines(stream, partition.ranges["rejections"]):
            rejected += _selected(_rejection_date(line), start, end)
    return accepted, rejected


def _selection(summary: PowerBundleSummary, start: date, end: date) -> NasaRunDataset:
    if start > end or not summary.partitions:
        raise BundleError("NASA POWER run date range is invalid")
    coverage_start = summary.partitions[0].start
    coverage_end = summary.partitions[-1].end
    if not (coverage_start <= start <= end <= coverage_end):
        raise BundleError("NASA POWER run date range is unavailable or incomplete")
    partitions = []
    for source in summary.partitions:
        selected_start = max(start, source.start)
        selected_end = min(end, source.end)
        if selected_start > selected_end:
            continue
        accepted, rejected = _counts(summary.output, source, selected_start, selected_end)
        candidate = ((selected_end - selected_start).days + 1) * 24 * len(LOCATIONS)
        if accepted + rejected != candidate:
            raise BundleError("NASA POWER selected row coverage differs")
        partitions.append(
            NasaRunPartition(source, selected_start, selected_end, candidate, accepted, rejected)
        )
    if not partitions or partitions[0].start != start or partitions[-1].end != end:
        raise BundleError("NASA POWER run date range is unavailable or incomplete")
    return NasaRunDataset(summary, tuple(partitions))


def dataset_from_summary(summary: PowerBundleSummary) -> NasaRunDataset:
    """Expose a verified bundle summary as its complete run selection."""

    if not summary.partitions:
        raise BundleError("NASA POWER bundle has no annual partitions")
    return _selection(summary, summary.partitions[0].start, summary.partitions[-1].end)


def _materialize_source(dataset: NasaRunDataset, partition: NasaRunPartition, output: Path) -> Path:
    destination = output / "nasa-power.csv"
    with (
        (dataset.summary.output / WORKLOAD_FILENAME).open("rb") as source,
        destination.open("xb") as target,
    ):
        target.write(WORKLOAD_HEADER)
        for line in _range_lines(source, partition.source.ranges["workload"]):
            if _selected(_workload_date(line), partition.start, partition.end):
                target.write(line)
    return destination


def _rejection_counts(dataset: NasaRunDataset, partition: NasaRunPartition) -> dict[str, int]:
    counts: Counter[str] = Counter()
    with (dataset.summary.output / REJECTIONS_FILENAME).open("rb") as stream:
        for line in _range_lines(stream, partition.source.ranges["rejections"]):
            if _selected(_rejection_date(line), partition.start, partition.end):
                fields = line.decode("ascii").rstrip("\n").split(",", 2)
                if len(fields) != 3 or not fields[1]:
                    raise BundleError("NASA POWER rejection row is malformed")
                counts[fields[1]] += 1
    return dict(sorted(counts.items()))


class NasaPowerShardedAdapter:
    """Expose annual NASA POWER partitions through the generic run engine."""

    configuration_variant = "nasa-power"
    process_safe_materialization = True
    result_format = "parquet"
    schema_id = SCHEMA_ID

    def verify_dataset(self, root: Path, external_source: Path | None = None) -> NasaRunDataset:
        if external_source is not None:
            raise RunError("NASA POWER dataset does not accept an external source")
        return dataset_from_summary(verify_nasa_power_bundle(root))

    def verify_selected_dataset(
        self,
        root: Path,
        start: date,
        end: date,
        external_source: Path | None = None,
    ) -> NasaRunDataset:
        return self.select_dataset(self.verify_dataset(root, external_source), start, end)

    def dataset_identity(self, dataset: object) -> dict[str, object]:
        value = self._dataset(dataset)
        return {
            "accepted_rows": sum(item.row_count for item in value.partitions),
            "bundle_id": f"sha256:{value.summary.manifest_sha256}",
            "classification": "model-derived",
            "date_from": value.partitions[0].start.isoformat(),
            "date_to": value.partitions[-1].end.isoformat(),
            "rejected_rows": sum(item.rejected_row_count for item in value.partitions),
            "result_format": self.result_format,
            "schema_id": self.schema_id,
            "source_path": str(value.summary.output),
        }

    def select_dataset(self, dataset: object, start: date, end: date) -> NasaRunDataset:
        return _selection(self._dataset(dataset).summary, start, end)

    def execution_shards(self, dataset: object, maximum_rows: int) -> tuple[object, ...]:
        value = self._dataset(dataset)
        if isinstance(maximum_rows, bool) or not isinstance(maximum_rows, int) or maximum_rows < 1:
            raise RunError("NASA POWER maximum rows per shard is invalid")
        if any(item.candidate_rows > maximum_rows for item in value.partitions):
            raise RunError("NASA POWER annual shard exceeds the maximum row limit")
        return tuple(
            NasaExecutionShard(f"nasa-power-{item.source.year:04d}", item)
            for item in value.partitions
        )

    def shard_id(self, shard: object) -> str:
        return self._shard(shard).id

    def shard_partition(self, shard: object) -> str:
        return f"{self._shard(shard).partition.source.year:04d}"

    def shard_ordinal(self, shard: object) -> int:
        self._shard(shard)
        return 1

    def shard_record(self, shard: object) -> dict[str, object]:
        value = self._shard(shard)
        partition = value.partition
        return {
            "candidate_rows": partition.candidate_rows,
            "date_from": partition.start.isoformat(),
            "date_to": partition.end.isoformat(),
            "id": value.id,
            "ordinal": 1,
            "partition": f"{partition.source.year:04d}",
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
        value = self._dataset(dataset)
        partition = self._shard(shard).partition
        selected_targets = TARGETS if targets is None else targets
        effective_heights = effective_wind_heights(selected_targets, wind_heights)
        if urban_mask is not None or (wind_terrains and "auto" in wind_terrains.values()):
            raise BundleError("wind_terrain: auto requires ERA5; specify urban or rural")
        if (
            not selected_targets
            or len(selected_targets) != len(set(selected_targets))
            or not set(selected_targets) <= set(TARGETS)
        ):
            raise RunError("target projection selection differs")
        output.mkdir(parents=True)
        source = _materialize_source(value, partition, output)
        maps = output / "maps"
        target_shards: dict[str, TargetShard] = {}
        map_paths: dict[str, Path] = {}
        from heatstressbench.app.wbgt.realistic import projection_profile

        materialized_profiles: dict[str, tuple[TargetShard, Path]] = {}
        for target in selected_targets:
            profile = projection_profile("nasa-power", target, effective_heights[target])
            existing = materialized_profiles.get(profile)
            if existing is not None:
                target_shards[target], map_paths[target] = existing
                continue
            workload = output / f"{profile}.csv"
            row_map = maps / f"{profile}.csv"
            projected = project_realistic_workload(
                source,
                workload,
                row_map,
                target,
                wind_height_m=effective_heights[target],
            )
            target_shards[target] = TargetShard(
                workload, projected.row_count, projected.input_sha256, profile
            )
            map_paths[target] = row_map
            materialized_profiles[profile] = (target_shards[target], row_map)
        validate_projection_maps(map_paths)
        if any(item.row_count != partition.row_count for item in target_shards.values()):
            raise RunError("NASA POWER target projection row count differs")
        identity = {target: item.sha256 for target, item in target_shards.items()}
        return MaterializedShard(
            partition.row_count,
            partition.rejected_row_count,
            sha256_file(map_paths[selected_targets[0]]),
            _rejection_counts(value, partition),
            sha256_bytes(canonical_json(identity)),
            target_shards,
        )

    @staticmethod
    def _dataset(dataset: object) -> NasaRunDataset:
        if not isinstance(dataset, NasaRunDataset):
            raise RunError("NASA POWER run dataset type differs")
        return dataset

    @staticmethod
    def _shard(shard: object) -> NasaExecutionShard:
        if not isinstance(shard, NasaExecutionShard):
            raise RunError("NASA POWER execution shard type differs")
        return shard


ADAPTER = NasaPowerShardedAdapter()
