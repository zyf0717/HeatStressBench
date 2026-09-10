"""Immutable user-intent and resolved configuration models."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

from heatstressbench.app.contracts import RunPurpose
from heatstressbench.app.diagnostics import Diagnostic


@dataclass(frozen=True, slots=True)
class DatasetConfig:
    provider: str
    preset: str | None
    path: Path | None
    mapping: Path | None
    date_from: date | None = None
    date_to: date | None = None
    accepted_rows: int | None = None
    rejected_rows: int = 0
    ignored_headers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TargetConfig:
    id: str
    display_name: str
    requested_version: str
    resolved_version: str
    supports: tuple[str, ...]
    enabled: bool
    wind_height_m: int
    wind_terrain: str | None
    version_support: str = "tested"
    catalogue_sha256: str = ""
    catalogue_entry_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class SchedulerConfig:
    workers: int
    materializers: int


@dataclass(frozen=True, slots=True)
class PerformanceConfig:
    rounds: int
    warmup_cycles: int
    cycles: int
    cpu: int | None


@dataclass(frozen=True, slots=True)
class ParquetConfig:
    float_type: str
    float_encoding: str


@dataclass(frozen=True, slots=True)
class ResolvedConfig:
    schema_version: str
    metric: str
    operation: str
    dataset: DatasetConfig
    targets: tuple[TargetConfig, ...]
    purpose: RunPurpose
    output_root: Path
    cycles: int
    timeout: int | None
    scheduler: SchedulerConfig
    parquet: ParquetConfig
    pairwise: bool
    performance: PerformanceConfig | None
    warnings: tuple[Diagnostic, ...] = ()

    @property
    def enabled_targets(self) -> tuple[TargetConfig, ...]:
        return tuple(target for target in self.targets if target.enabled)
