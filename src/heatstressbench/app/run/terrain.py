"""Run-owned automatic wind terrain shared by preparation, replay, and verification."""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path

from heatstressbench.app.data.era5.gurs import TerrainGrid, prepare_terrain_grid
from heatstressbench.app.data.sharded import PreparedDataset
from heatstressbench.app.wind import effective_wind_terrains
from heatstressbench.errors import BundleError, RecordError, RunError
from heatstressbench.framework.records import read_object, sha256_file

MASK_PATH = "terrain/urban.npy"


def resolve(prepared: PreparedDataset, selections: dict[str, str]) -> PreparedDataset:
    if "auto" not in selections.values():
        return replace(prepared, terrain=None)
    if prepared.adapter.configuration_variant != "era5":
        raise RunError("wind_terrain: auto requires ERA5; specify urban or rural")
    dataset = prepared.value
    if prepared.terrain is not None:
        prepared.terrain.load(dataset.latitude, dataset.longitude)
        return prepared
    return replace(prepared, terrain=prepare_terrain_grid(dataset.latitude, dataset.longitude))


def persist(root: Path, prepared: PreparedDataset) -> PreparedDataset:
    if prepared.terrain is None:
        return prepared
    destination = root / MASK_PATH
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(prepared.terrain.path, destination)
    destination.chmod(0o444)
    return replace(prepared, terrain=TerrainGrid(destination, prepared.terrain.metadata))


def record(prepared: PreparedDataset) -> dict[str, object] | None:
    return (
        {"path": MASK_PATH, **prepared.terrain.metadata} if prepared.terrain is not None else None
    )


def mask(prepared: PreparedDataset) -> object | None:
    return (
        prepared.terrain.load(prepared.value.latitude, prepared.value.longitude)
        if prepared.terrain is not None
        else None
    )


def restore(root: Path, run: dict[str, object], prepared: PreparedDataset) -> PreparedDataset:
    execution = run.get("execution")
    if not isinstance(execution, dict) or not isinstance(execution.get("wind_terrain"), dict):
        raise RunError("run wind terrain definition differs")
    selections = effective_wind_terrains(
        tuple(execution.get("target_order", ())),
        execution["wind_terrain"],
        variant=prepared.adapter.configuration_variant,
    )
    saved = execution.get("wind_terrain_raster")
    if "auto" not in selections.values():
        if saved is not None:
            raise RunError("unexpected wind terrain raster")
        return replace(prepared, terrain=None)
    if not isinstance(saved, dict) or saved.get("path") != MASK_PATH:
        raise RunError("run wind terrain raster is missing or malformed")
    artifact = TerrainGrid(root / MASK_PATH, {k: v for k, v in saved.items() if k != "path"})
    try:
        artifact.load(prepared.value.latitude, prepared.value.longitude)
        targets = run["targets"]
        for target, selection in selections.items():
            if selection != "auto":
                continue
            config_path = root / "targets" / f"{target}.json"
            config = read_object(config_path)
            if (
                config.get("wind_terrain_source") != saved
                or config.get("controls", {}).get("wind_terrain")
                != {"kind": "column", "value": "urban"}
                or sha256_file(config_path) != targets[target]["configuration"]["sha256"]
            ):
                raise RunError("run wind terrain configuration identity differs")
    except (BundleError, RecordError, OSError, KeyError, TypeError, AttributeError) as error:
        raise RunError(f"run wind terrain raster verification failed: {error}") from error
    return replace(prepared, terrain=artifact)
