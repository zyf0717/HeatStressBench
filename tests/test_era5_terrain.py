from __future__ import annotations

import csv
from dataclasses import replace
from datetime import date

import numpy as np
import pytest
from test_era5_sharded_runs import (
    PLATFORM,
    SOURCE_IDENTITY,
    _dataset,
    _fake_process,
    _images,
    _mount,
)

from heatstressbench.app import provenance
from heatstressbench.app.data.era5 import gurs
from heatstressbench.app.data.sharded import prepare_dataset
from heatstressbench.app.run import engine, performance, terrain
from heatstressbench.app.run.engine import execution, recovery
from heatstressbench.app.targets.capabilities import resolve_target_configuration
from heatstressbench.app.wind import CONFIGURABLE_WIND_TERRAIN_TARGETS, effective_wind_terrains
from heatstressbench.errors import BundleError, RunError, TargetError
from heatstressbench.framework.records import canonical_json, read_object, sha256_file

TARGETS = tuple(sorted(CONFIGURABLE_WIND_TERRAIN_TARGETS))


@pytest.fixture(autouse=True)
def stable_environment(monkeypatch):
    monkeypatch.setattr(provenance, "resolve_source_identity", lambda: dict(SOURCE_IDENTITY))
    monkeypatch.setattr(
        recovery,
        "inspect_image",
        lambda reference: {
            "reference": reference,
            "resolved_id": reference,
            "platform": dict(PLATFORM),
        },
    )


@pytest.fixture
def terrain_grid(tmp_path, monkeypatch):
    """Run-engine fixtures use an explicit small mask, independently of installed GDAL."""
    path = tmp_path / "urban.npy"
    np.save(path, np.asarray([[True, False], [False, True]], dtype=bool), allow_pickle=False)
    artifact = gurs.TerrainGrid(
        path,
        {
            **gurs.grid_identity((0.25, 0), (0, 0.25)),
            "sha256": sha256_file(path),
            "aggregation_revision": gurs.AGGREGATION_REVISION,
            "gdal_version": "3.12.4",
            "resampling": "mode",
            "tie_break": "urban",
            "empty_cell": "rural",
            "source": {"url": gurs.URL, "md5": gurs.MD5, "size": gurs.SIZE, "sha256": "a" * 64},
        },
    )
    calls = []

    def prepare(latitude, longitude):
        calls.append((latitude, longitude))
        return artifact

    monkeypatch.setattr(terrain, "prepare_terrain_grid", prepare)
    return artifact, calls


@pytest.mark.parametrize("target", TARGETS)
def test_default_auto_is_column_backed_and_provenance_bound(target):
    automatic = resolve_target_configuration(
        target, "era5", wind_terrain_source={"sha256": "a" * 64}
    )
    changed = resolve_target_configuration(target, "era5", wind_terrain_source={"sha256": "b" * 64})
    assert automatic.value["controls"]["wind_terrain"] == {"kind": "column", "value": "urban"}
    assert automatic.value["native_controls"]["terrain"] == "auto"
    assert automatic.sha256 != changed.sha256
    assert automatic.id.endswith("-auto-v5")
    for variant in ("generated", "decomposition", "nasa-power"):
        with pytest.raises(TargetError, match="specify urban or rural"):
            resolve_target_configuration(target, variant)
        for scalar in ("urban", "rural"):
            assert resolve_target_configuration(target, variant, wind_terrain=scalar)


@pytest.mark.parametrize("value", ["auto", "urban", "rural"])
def test_terrain_validation(value):
    assert effective_wind_terrains(TARGETS, dict.fromkeys(TARGETS, value)) == dict.fromkeys(
        TARGETS, value
    )
    assert effective_wind_terrains(TARGETS) == dict.fromkeys(TARGETS, "auto")
    with pytest.raises(RunError, match="requires ERA5"):
        effective_wind_terrains(TARGETS, variant="generated")


def test_auto_projection_alignment_rejections_and_scalar_sharing(tmp_path, terrain_grid):
    netCDF4 = pytest.importorskip("netCDF4")
    root = _dataset(tmp_path / "dataset")
    with netCDF4.Dataset(root / "days/2025-01-01.nc", "r+") as dataset:
        dataset.variables["t2m"][2, 0, 0] = np.nan
    # Recompute the fixture's immutable daily identity after inserting one rejected row.
    from heatstressbench.app.data.era5.sharded import sharded_bundle_id

    manifest = read_object(root / "manifest.json")
    manifest["days"][0]["sha256"] = sha256_file(root / manifest["days"][0]["path"])
    manifest["bundle_id"] = sharded_bundle_id(
        manifest["land_mask"]["sha256"], (("2025-01-01", manifest["days"][0]["sha256"]),)
    )
    (root / "manifest.json").write_bytes(canonical_json(manifest))
    prepared = prepare_dataset(root)
    shard = prepared.adapter.execution_shards(prepared.value, 96)[0]
    selections = {**dict.fromkeys(TARGETS, "auto"), "mdljts-wbgt": "rural"}
    targets = (*TARGETS, "thermofeel")
    mask = terrain_grid[0].load(prepared.value.latitude, prepared.value.longitude)
    result = prepared.adapter.materialize_target_shards(
        prepared.value,
        shard,
        tmp_path / "workloads",
        targets,
        wind_terrains=selections,
        urban_mask=mask,
    )
    assert result.row_count == 95
    assert result.rejected_rows == 1
    assert result.targets["mdljts-wbgt"].path == result.targets["thermofeel"].path
    assert result.targets["argonne-liljegren-c"].path != result.targets["thermofeel"].path
    for target, projection in result.targets.items():
        with projection.path.open() as stream:
            rows = list(csv.DictReader(stream))
        assert len(rows) == 95
        if selections.get(target) != "auto":
            assert "urban" not in rows[0]
            continue
        assert projection.projection_profile.endswith("-auto")
        for row in rows:
            lat_index = 0 if row["latitude_deg_north"] == "0.2500" else 1
            lon_index = 0 if row["longitude_deg_east"] == "0.0000" else 1
            assert row["urban"] == str(int(mask[lat_index, lon_index]))


@pytest.mark.parametrize(
    "bad_mask", [None, np.ones((2, 2), dtype=np.uint8), np.ones((1, 2), dtype=bool)]
)
def test_auto_requires_aligned_boolean_mask(tmp_path, bad_mask):
    prepared = prepare_dataset(_dataset(tmp_path / "dataset"))
    shard = prepared.adapter.execution_shards(prepared.value, 96)[0]
    with pytest.raises(BundleError, match="mask shape or dtype"):
        prepared.adapter.materialize_target_shards(
            prepared.value,
            shard,
            tmp_path / "workloads",
            TARGETS,
            wind_terrains=dict.fromkeys(TARGETS, "auto"),
            urban_mask=bad_mask,
        )


@pytest.mark.parametrize("workers", [1, 2])
def test_auto_run_resume_verify_and_exact_rerun(tmp_path, terrain_grid, monkeypatch, workers):
    prepared = prepare_dataset(_dataset(tmp_path / "dataset", (date(2025, 1, 1), date(2025, 1, 2))))
    root = tmp_path / "run"
    fake = _fake_process(fail_once={"heatstress-jl"})
    observed = set()

    def execute(command, timeout, name, **kwargs):
        with _mount(command, "/input/workload.csv").open() as stream:
            rows = list(csv.DictReader(stream))
        observed.update(row["urban"] for row in rows)
        return fake(command, timeout, name, **kwargs)

    monkeypatch.setattr(execution, "run_process", execute)
    images = {target: _images()[target] for target in TARGETS}
    with pytest.raises(RunError, match="failed execution units"):
        engine.start(
            prepared,
            root,
            images,
            target_order=TARGETS,
            cycles=1,
            timeout=5,
            maximum_rows_per_shard=48,
            maximum_materializers=workers,
            maximum_workers=2,
        )
    assert observed == {"0", "1"}
    assert len(terrain_grid[1]) == 1
    saved = read_object(root / "run-manifest.json")
    assert saved["execution"]["wind_terrain"] == dict.fromkeys(TARGETS, "auto")
    assert saved["execution"]["wind_terrain_raster"]["sha256"] == sha256_file(
        root / terrain.MASK_PATH
    )
    terrain_grid[0].path.unlink()  # all subsequent operations must use the run-owned mask

    def unavailable(*_args):
        pytest.fail("replay must not acquire or reaggregate GURS")

    monkeypatch.setattr(terrain, "prepare_terrain_grid", unavailable)
    assert engine.resume(root)["status"] == "succeeded"
    assert engine.verify(root, workers=workers)["status"] == "succeeded"
    restored = recovery.restore_dataset(root, saved, None)
    rerun = engine.start(
        restored,
        tmp_path / "rerun",
        {target: saved["targets"][target]["image"] for target in TARGETS},
        target_order=TARGETS,
        cycles=1,
        timeout=5,
        wind_terrains=saved["execution"]["wind_terrain"],
        expected_targets=saved["targets"],
        maximum_rows_per_shard=48,
        maximum_materializers=workers,
    )
    assert rerun["status"] == "succeeded"
    assert rerun["targets"] == saved["targets"]
    assert sha256_file(tmp_path / "rerun" / terrain.MASK_PATH) == sha256_file(
        root / terrain.MASK_PATH
    )


@pytest.mark.parametrize("damage", ["missing", "content", "metadata", "configuration"])
def test_run_terrain_tampering_is_rejected(tmp_path, terrain_grid, monkeypatch, damage):
    prepared = prepare_dataset(_dataset(tmp_path / "dataset"))
    root = tmp_path / "run"
    monkeypatch.setattr(execution, "run_process", _fake_process())
    engine.start(
        prepared,
        root,
        {"argonne-liljegren-c": _images()["argonne-liljegren-c"]},
        target_order=("argonne-liljegren-c",),
        cycles=1,
        timeout=5,
    )
    manifest = read_object(root / "run-manifest.json")
    path = root / terrain.MASK_PATH
    if damage == "missing":
        path.chmod(0o644)  # Windows cannot unlink a read-only artifact.
        path.unlink()
    elif damage == "content":
        path.chmod(0o644)
        path.write_bytes(b"changed")
    elif damage == "metadata":
        manifest["execution"]["wind_terrain_raster"]["tie_break"] = "rural"
    else:
        path = root / "targets/argonne-liljegren-c.json"
        path.chmod(0o644)
        config = read_object(path)
        config["wind_terrain_source"]["tie_break"] = "rural"
        path.write_bytes(canonical_json(config))
    with pytest.raises(RunError, match="wind terrain"):
        recovery.restore_dataset(root, manifest, None)


def test_performance_replays_mask_and_projection_identity(tmp_path, terrain_grid):
    prepared = prepare_dataset(_dataset(tmp_path / "dataset"))
    root = tmp_path / "performance"
    images = {target: _images()[target] for target in TARGETS}
    manifest = performance.prepare(
        prepared,
        root,
        images,
        target_order=TARGETS,
        rounds=1,
        warmup_cycles=0,
        cycles=1,
        cpu=None,
        timeout=5,
        maximum_rows_per_shard=1_055_544,
        input_bytes=None,
        dataset_availability="bundled",
    )
    terrain_grid[0].path.unlink()
    records = performance._resolved_workloads(root, manifest, tmp_path / "replayed", prepared)
    assert len(terrain_grid[1]) == 1
    assert all(value["profile"].endswith("-auto") for value in records.values())
    restored = recovery.restore_dataset(root, manifest, None)
    rerun = performance.prepare(
        restored,
        tmp_path / "rerun",
        images,
        target_order=TARGETS,
        rounds=1,
        warmup_cycles=0,
        cycles=1,
        cpu=None,
        timeout=5,
        maximum_rows_per_shard=1_055_544,
        input_bytes=None,
        dataset_availability="bundled",
        expected_targets=manifest["targets"],
        expected_workloads=manifest["execution"]["workloads"],
    )
    assert rerun["execution"]["workloads"] == manifest["execution"]["workloads"]


def test_manual_overrides_do_not_acquire_or_project_raster(tmp_path, monkeypatch):
    prepared = prepare_dataset(_dataset(tmp_path / "dataset"))

    def unavailable(*_args):
        pytest.fail("manual terrain must not acquire GURS")

    monkeypatch.setattr(terrain, "prepare_terrain_grid", unavailable)
    assert terrain.resolve(prepared, dict.fromkeys(TARGETS, "urban")).terrain is None
    assert (
        terrain.resolve(
            replace(prepared, terrain=object()), dict.fromkeys(TARGETS, "rural")
        ).terrain
        is None
    )
