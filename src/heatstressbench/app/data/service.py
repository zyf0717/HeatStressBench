"""Manifest-selected data-provider operations."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from heatstressbench.app.data.bundle import verify_dataset_bundle
from heatstressbench.app.data.decomposition import (
    generate_decomposition_bundle,
    verify_decomposition_bundle,
)
from heatstressbench.app.data.era5 import acquire_era5, build_era5_bundle, verify_era5_bundle
from heatstressbench.app.data.generator_n import generate_bundle, verify_bundle
from heatstressbench.app.data.local_csv import build_local_csv_bundle
from heatstressbench.app.data.nasa_power import (
    acquire_nasa_power,
    build_nasa_power_bundle,
    verify_nasa_power_bundle,
)
from heatstressbench.app.registry import Registry
from heatstressbench.errors import RecordError
from heatstressbench.framework.records import read_object


@dataclass(frozen=True, slots=True)
class BuildInputs:
    profile: Path
    source: Path | None = None
    mapping: Path | None = None
    source_notes: Path | None = None
    rows: int | None = None


@dataclass(frozen=True, slots=True)
class DataHandler:
    build: Callable[[Path, BuildInputs], object]
    verify: Callable[[Path], object]
    acquire: Callable[[Path, Path], object] | None = None


def _source(inputs: BuildInputs, provider: str) -> Path:
    if inputs.source is None:
        raise RecordError(f"{provider} build requires --source")
    return inputs.source


def _generated(output: Path, inputs: BuildInputs) -> object:
    return generate_bundle(output) if inputs.rows is None else generate_bundle(output, inputs.rows)


def _local(output: Path, inputs: BuildInputs) -> object:
    if inputs.mapping is None:
        raise RecordError("local-csv build requires --mapping")
    return build_local_csv_bundle(_source(inputs, "local-csv"), inputs.mapping, output)


def _nasa(output: Path, inputs: BuildInputs) -> object:
    return build_nasa_power_bundle(_source(inputs, "NASA POWER"), inputs.source_notes, output)


def _era5(output: Path, inputs: BuildInputs) -> object:
    return build_era5_bundle(_source(inputs, "ERA5"), inputs.profile, output)


def _global(output: Path, inputs: BuildInputs) -> object:
    from heatstressbench.app.data.era5.monthly import build_monthly_era5_bundle

    return build_monthly_era5_bundle(_source(inputs, "global ERA5"), output)


def _acquire_global(profile: Path, output: Path) -> object:
    from heatstressbench.app.data.era5.global_source import acquire_global_era5

    year = read_object(profile).get("year")
    if not isinstance(year, int) or isinstance(year, bool):
        raise RecordError("global ERA5 profile year is invalid")
    return acquire_global_era5(year, output)


def _verify_global(bundle: Path) -> object:
    from heatstressbench.app.data.era5.monthly import verify_monthly_era5_bundle

    return verify_monthly_era5_bundle(bundle)


HANDLERS: Mapping[str, DataHandler] = {
    "decomposition": DataHandler(
        lambda output, _inputs: generate_decomposition_bundle(output),
        verify_decomposition_bundle,
    ),
    "era5": DataHandler(
        _era5,
        verify_era5_bundle,
        lambda profile, output: acquire_era5(profile, output),
    ),
    "era5-global": DataHandler(_global, _verify_global, _acquire_global),
    "generated": DataHandler(_generated, verify_bundle),
    "local-csv": DataHandler(_local, verify_dataset_bundle),
    "nasa-power": DataHandler(
        _nasa,
        verify_nasa_power_bundle,
        lambda _profile, output: acquire_nasa_power(output),
    ),
}
_REGISTRY = Registry("data", HANDLERS)


def handler(handler_id: str) -> DataHandler:
    return _REGISTRY.resolve(handler_id)
