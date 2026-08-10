"""Manifest-selected data-provider operations."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from heatstressbench.app.data.bundle import verify_dataset_bundle
from heatstressbench.app.data.decomposition import (
    generate_decomposition_bundle,
    verify_decomposition_bundle,
)
from heatstressbench.app.data.era5 import acquire_era5, build_era5_bundle, verify_era5_bundle
from heatstressbench.app.data.generator_n import generate_bundle, verify_bundle
from heatstressbench.app.data.nasa_power import (
    acquire_nasa_power,
    build_nasa_power_bundle,
    verify_nasa_power_bundle,
)
from heatstressbench.app.datasets.csv import build_csv_bundle
from heatstressbench.app.registry import Registry
from heatstressbench.errors import RecordError
from heatstressbench.framework.records import read_object


@dataclass(frozen=True, slots=True)
class BuildInputs:
    preset: Path
    source: Path | None = None
    mapping: Path | None = None
    source_notes: Path | None = None
    rows: int | None = None


@dataclass(frozen=True, slots=True)
class DataProvider:
    build: Callable[[Path, BuildInputs], object]
    verify: Callable[[Path, Path, Path | None], object]
    acquire: Callable[[Path, Path], object] | None = None
    prepare: Callable[[Path, BuildInputs, date | None, date | None], object | None] | None = None


def _source(inputs: BuildInputs, provider: str) -> Path:
    if inputs.source is None:
        raise RecordError(f"{provider} build requires --source")
    return inputs.source


def _generated(output: Path, inputs: BuildInputs) -> object:
    preset = read_object(inputs.preset)
    if preset.get("id") == "decomposition-sweep":
        if inputs.rows is not None:
            raise RecordError("decomposition preset does not accept --rows")
        return generate_decomposition_bundle(output)
    return generate_bundle(output) if inputs.rows is None else generate_bundle(output, inputs.rows)


def _verify_generated(bundle: Path, preset: Path, source: Path | None = None) -> object:
    if read_object(preset).get("id") == "decomposition-sweep":
        return verify_decomposition_bundle(bundle)
    return verify_bundle(bundle)


def _local(output: Path, inputs: BuildInputs) -> object:
    return build_csv_bundle(_source(inputs, "CSV"), inputs.mapping, output)


def _nasa(output: Path, inputs: BuildInputs) -> object:
    return build_nasa_power_bundle(_source(inputs, "NASA POWER"), inputs.source_notes, output)


def _era5(output: Path, inputs: BuildInputs) -> object:
    if read_object(inputs.preset).get("id") == "era5-global-2025":
        from heatstressbench.app.data.era5.monthly import build_monthly_era5_bundle

        return build_monthly_era5_bundle(_source(inputs, "global ERA5"), output)
    return build_era5_bundle(_source(inputs, "ERA5"), inputs.preset, output)


def _prepare_era5(
    output: Path, inputs: BuildInputs, start: date | None, end: date | None
) -> object | None:
    if read_object(inputs.preset).get("id") == "era5-global-2025":
        from heatstressbench.app.data.era5.monthly import prepare_monthly_era5_bundle

        return prepare_monthly_era5_bundle(_source(inputs, "global ERA5"), output, start, end)
    _era5(output, inputs)
    return None


def _acquire_era5(preset: Path, output: Path) -> object:
    definition = read_object(preset)
    if definition.get("id") == "era5-global-2025":
        from heatstressbench.app.data.era5.global_source import acquire_global_era5

        year = definition.get("year")
        if not isinstance(year, int) or isinstance(year, bool):
            raise RecordError("global ERA5 preset year is invalid")
        return acquire_global_era5(year, output)
    return acquire_era5(preset, output)


def _verify_era5(bundle: Path, preset: Path, source: Path | None = None) -> object:
    if read_object(preset).get("id") == "era5-global-2025":
        from heatstressbench.app.data.era5.monthly import verify_monthly_era5_bundle

        if source is None:
            raise RecordError("global ERA5 descriptor verification requires --source")
        return verify_monthly_era5_bundle(bundle, source)
    return verify_era5_bundle(bundle)


PROVIDERS: Mapping[str, DataProvider] = {
    "csv": DataProvider(
        _local, lambda bundle, _preset, _source=None: verify_dataset_bundle(bundle)
    ),
    "era5": DataProvider(_era5, _verify_era5, _acquire_era5, _prepare_era5),
    "generated": DataProvider(_generated, _verify_generated),
    "nasa-power": DataProvider(
        _nasa,
        lambda bundle, _preset, _source=None: verify_nasa_power_bundle(bundle),
        lambda _profile, output: acquire_nasa_power(output),
    ),
}
_REGISTRY = Registry("data provider", PROVIDERS)


def provider(provider_id: str) -> DataProvider:
    return _REGISTRY.resolve(provider_id)
