from __future__ import annotations

import csv
import warnings
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from heatstressbench.app.data import era5_monthly_sharded, era5_sharded
from heatstressbench.app.data.era5_global import VerifiedEra5Acquisition
from heatstressbench.app.data.era5_monthly_sharded import (
    Era5MonthlyDataset,
    Era5MonthlyDay,
    Era5MonthlyFiles,
    build_monthly_era5_bundle,
    verify_monthly_era5_dataset,
)
from heatstressbench.app.data.era5_sharded import (
    Era5Day,
    Era5ExecutionShard,
    Era5ShardedDataset,
    execution_shards,
    materialize_target_shards,
)
from heatstressbench.app.data.sharded import adapter_for_manifest
from heatstressbench.errors import BundleError
from heatstressbench.framework.records import canonical_json

netCDF4 = pytest.importorskip("netCDF4")
np = pytest.importorskip("numpy")


def _coordinates(dataset: netCDF4.Dataset) -> None:
    dataset.createDimension("latitude", 2)
    dataset.createDimension("longitude", 2)
    latitude = dataset.createVariable("latitude", "f8", ("latitude",))
    longitude = dataset.createVariable("longitude", "f8", ("longitude",))
    latitude[:] = [0.25, 0.0]
    longitude[:] = [0.0, 0.25]


def _mask(path: Path) -> None:
    with netCDF4.Dataset(path, "w") as dataset:
        _coordinates(dataset)
        dataset.createDimension("valid_time", 1)
        mask = dataset.createVariable("lsm", "f4", ("valid_time", "latitude", "longitude"))
        mask.units = "1"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            mask[:] = np.ones((1, 2, 2), dtype=np.float32)


def _monthly(path: Path, variables: dict[str, tuple[str, float]]) -> None:
    with netCDF4.Dataset(path, "w") as dataset:
        _coordinates(dataset)
        dataset.createDimension("valid_time", 48)
        for name, (units, value) in variables.items():
            variable = dataset.createVariable(
                name,
                "f4",
                ("valid_time", "latitude", "longitude"),
                chunksizes=(24, 1, 2),
            )
            variable.units = units
            values = np.full((48, 2, 2), value, dtype=np.float32)
            if name in {"t2m", "d2m"}:
                values[24:, :, :] += 1
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                variable[:] = values


def _daily(path: Path) -> None:
    variables = {
        "t2m": ("K", 304.15),
        "d2m": ("K", 299.15),
        "u10": ("m s-1", 1.0),
        "v10": ("m s-1", 1.0),
        "sp": ("Pa", 100_000.0),
        "ssrd": ("J m-2", 1_080_000.0),
        "fdir": ("J m-2", 360_000.0),
    }
    with netCDF4.Dataset(path, "w") as dataset:
        _coordinates(dataset)
        dataset.createDimension("valid_time", 24)
        for name, (units, value) in variables.items():
            variable = dataset.createVariable(
                name,
                "f4",
                ("valid_time", "latitude", "longitude"),
                chunksizes=(24, 1, 2),
            )
            variable.units = units
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                variable[:] = np.full((24, 2, 2), value, dtype=np.float32)


def test_zero_to_360_longitudes_are_rotated_to_canonical_order(tmp_path: Path) -> None:
    path = tmp_path / "rotated-mask.nc"
    with netCDF4.Dataset(path, "w") as dataset:
        dataset.createDimension("valid_time", 1)
        dataset.createDimension("latitude", 1)
        dataset.createDimension("longitude", 4)
        latitude = dataset.createVariable("latitude", "f8", ("latitude",))
        longitude = dataset.createVariable("longitude", "f8", ("longitude",))
        latitude[:] = [0]
        longitude[:] = [0, 90, 180, 270]
        mask = dataset.createVariable("lsm", "f4", ("valid_time", "latitude", "longitude"))
        mask.units = "1"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            mask[:] = np.asarray([[[0.1, 0.2, 0.6, 0.7]]], dtype=np.float32)

    _, longitudes, source_indices, cells = era5_monthly_sharded._land_grid(path)

    assert longitudes == (-180.0, -90.0, 0.0, 90.0)
    assert source_indices == (2, 3, 0, 1)
    assert cells == ((0, 0, pytest.approx(0.6)), (0, 1, pytest.approx(0.7)))


def _source(tmp_path: Path) -> tuple[VerifiedEra5Acquisition, Path, Path]:
    source = tmp_path / "source"
    source.mkdir()
    mask = source / "mask.nc"
    instantaneous = source / "instantaneous.nc"
    accumulated = source / "accumulated.nc"
    _mask(mask)
    _monthly(
        instantaneous,
        {
            "t2m": ("K", 303.15),
            "d2m": ("K", 298.15),
            "u10": ("m s-1", 1.0),
            "v10": ("m s-1", 1.0),
            "sp": ("Pa", 100_000.0),
        },
    )
    _monthly(
        accumulated,
        {
            "ssrd": ("J m-2", 1_080_000.0),
            "fdir": ("J m-2", 360_000.0),
        },
    )
    artifacts = {"raw/static/land-sea-mask.nc": mask}
    for month in range(1, 13):
        artifacts[f"raw/2025/{month:02d}/instantaneous.nc"] = instantaneous
        artifacts[f"raw/2025/{month:02d}/accumulated.nc"] = accumulated
    return (
        VerifiedEra5Acquisition(source, 2025, "a" * 64, 123, artifacts),
        instantaneous,
        accumulated,
    )


def test_manifest_only_bundle_and_adapter_dispatch(tmp_path: Path, monkeypatch) -> None:
    acquisition, _, _ = _source(tmp_path)
    monkeypatch.setattr(
        era5_monthly_sharded,
        "verify_global_era5_acquisition",
        lambda path: acquisition,
    )
    output = tmp_path / "bundle"

    summary = build_monthly_era5_bundle(acquisition.root, output)

    assert summary.day_count == 365
    assert summary.land_cell_count == 4
    assert list(output.iterdir()) == [output / "manifest.json"]
    assert adapter_for_manifest(output / "manifest.json") is era5_monthly_sharded.ADAPTER
    assert verify_monthly_era5_dataset(output).bundle_id == summary.bundle_id

    manifest = era5_monthly_sharded.read_object(output / "manifest.json")
    manifest["source"]["acquisition_sha256"] = "b" * 64
    (output / "manifest.json").write_bytes(canonical_json(manifest))
    with pytest.raises(BundleError, match="source identity differs"):
        verify_monthly_era5_dataset(output)


def test_monthly_files_are_exposed_as_daily_bounded_shards(tmp_path: Path) -> None:
    acquisition, instantaneous, accumulated = _source(tmp_path)
    files = Era5MonthlyFiles(1, instantaneous, accumulated)
    day = Era5MonthlyDay(
        date(2025, 1, 2),
        files,
        24,
        tuple(datetime(2025, 1, 2, hour, tzinfo=UTC) for hour in range(24)),
    )
    dataset = Era5MonthlyDataset(
        tmp_path,
        "sha256:" + "a" * 64,
        "b" * 64,
        acquisition,
        (0.25, 0.0),
        (0.0, 0.25),
        (0, 1),
        ((0, 0, 1.0), (0, 1, 1.0), (1, 0, 1.0), (1, 1, 1.0)),
        (day,),
    )
    shards = execution_shards(dataset, 48)
    assert [shard.candidate_rows for shard in shards] == [48, 48]

    materialized = materialize_target_shards(dataset, shards[0], tmp_path / "workloads")
    with materialized.targets["thermofeel"].path.open(encoding="ascii", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 48
    assert rows[0]["row_id"].endswith("2025010200")
    assert rows[-1]["row_id"].endswith("2025010223")
    assert float(rows[0]["air_temperature_c"]) == pytest.approx(31.0)
    assert len({workload.path for workload in materialized.targets.values()}) == 4
    assert (
        materialized.targets["heatstress-r"].path
        == materialized.targets["liljegren-c"].path
        == materialized.targets["thermofeel"].path
    )
    assert rows[0] == {
        "row_id": "era5-global-n002500-e0000000-2025010200",
        "air_temperature_c": "30.999994",
        "dew_point_c": "25.999994",
        "wind_speed_m_s": "1.414214",
        "solar_radiation_w_m2": "300.000000000",
        "timestamp_utc": "2025-01-01T23:30:00Z",
        "longitude_deg_east": "0.0000",
        "latitude_deg_north": "0.2500",
        "pressure_hpa": "1000.000000",
        "direct_fraction": "0.333333333",
    }

    with pytest.raises(BundleError, match="at least 24"):
        execution_shards(dataset, 23)


def test_monthly_and_daily_readers_materialize_identical_rows(tmp_path: Path) -> None:
    acquisition, instantaneous, accumulated = _source(tmp_path)
    mask = acquisition.artifacts["raw/static/land-sea-mask.nc"]
    day_date = date(2025, 1, 2)
    times = tuple(datetime(2025, 1, 2, hour, tzinfo=UTC) for hour in range(24))
    cells = ((0, 0, 1.0), (0, 1, 1.0), (1, 0, 1.0), (1, 1, 1.0))
    monthly_day = Era5MonthlyDay(
        day_date,
        Era5MonthlyFiles(1, instantaneous, accumulated),
        24,
        times,
    )
    monthly = Era5MonthlyDataset(
        tmp_path,
        "sha256:" + "a" * 64,
        "b" * 64,
        acquisition,
        (0.25, 0.0),
        (0.0, 0.25),
        (0, 1),
        cells,
        (monthly_day,),
    )
    daily_path = tmp_path / "daily.nc"
    _daily(daily_path)
    daily = Era5ShardedDataset(
        tmp_path,
        "sha256:" + "c" * 64,
        "d" * 64,
        mask,
        (0.25, 0.0),
        (0.0, 0.25),
        cells,
        (Era5Day(day_date, daily_path, "e" * 64, times),),
    )

    monthly_result = materialize_target_shards(
        monthly, execution_shards(monthly, 48)[0], tmp_path / "monthly"
    )
    daily_result = materialize_target_shards(
        daily, execution_shards(daily, 48)[0], tmp_path / "daily"
    )

    assert {
        target: workload.path.read_bytes() for target, workload in monthly_result.targets.items()
    } == {target: workload.path.read_bytes() for target, workload in daily_result.targets.items()}
    assert monthly_result.row_ids_sha256 == daily_result.row_ids_sha256
    assert monthly_result.materialization_sha256 == daily_result.materialization_sha256


def test_monthly_materializer_rejects_incomplete_daily_slice(tmp_path: Path) -> None:
    acquisition, instantaneous, accumulated = _source(tmp_path)
    day = Era5MonthlyDay(
        date(2025, 1, 3),
        Era5MonthlyFiles(1, instantaneous, accumulated),
        48,
        tuple(datetime(2025, 1, 3, hour, tzinfo=UTC) for hour in range(24)),
    )
    dataset = Era5MonthlyDataset(
        tmp_path,
        "sha256:" + "a" * 64,
        "b" * 64,
        acquisition,
        (0.25, 0.0),
        (0.0, 0.25),
        (0, 1),
        ((0, 0, 1.0),),
        (day,),
    )
    shard = Era5ExecutionShard("2025-01-03-0001", day, 1, 0, 1, 24)

    with pytest.raises(BundleError, match="source slice shape differs"):
        materialize_target_shards(dataset, shard, tmp_path / "incomplete")


def test_vectorized_transform_preserves_rejection_precedence() -> None:
    shape = (1, 9)
    arrays = {
        "t2m": np.ma.asarray(np.full(shape, 303.15)),
        "d2m": np.ma.asarray(np.full(shape, 298.15)),
        "u10": np.ma.asarray(np.ones(shape)),
        "v10": np.ma.asarray(np.ones(shape)),
        "sp": np.ma.asarray(np.full(shape, 100_000.0)),
        "ssrd": np.ma.asarray(np.full(shape, 1_080_000.0)),
        "fdir": np.ma.asarray(np.full(shape, 360_000.0)),
    }
    arrays["t2m"].mask = np.zeros(shape, dtype=bool)
    arrays["t2m"].mask[0, 0] = True
    arrays["d2m"][0, 0] = np.nan
    arrays["t2m"][0, 1] = np.nan
    arrays["d2m"][0, 2] = 304.15
    arrays["t2m"][0, 3] = 29.65
    arrays["d2m"][0, 3] = 29.65
    arrays["u10"][0, 4] = np.finfo(np.float64).max
    arrays["v10"][0, 4] = np.finfo(np.float64).max
    arrays["sp"][0, 5] = 0
    arrays["ssrd"][0, 6] = -3600
    arrays["fdir"][0, 7] = -3600
    arrays["ssrd"][0, 8] = 3600
    arrays["fdir"][0, 8] = 7200

    transformed = era5_sharded._transformed_batch(arrays)

    assert [era5_sharded._REJECTION_REASONS[int(code)] for code in transformed["reasons"]] == [
        "missing-source-value",
        "non-finite-source-value",
        "dew-point-exceeds-air-temperature",
        "invalid-relative-humidity",
        "invalid-wind-speed",
        "nonpositive-pressure",
        "negative-ghi",
        "negative-direct-radiation",
        "direct-radiation-exceeds-ghi",
    ]


def test_vectorized_radiation_adjustment_statuses_match_scalar_semantics() -> None:
    arrays = {
        "t2m": np.ma.asarray(np.full((1, 4), 303.15)),
        "d2m": np.ma.asarray(np.full((1, 4), 298.15)),
        "u10": np.ma.asarray(np.ones((1, 4))),
        "v10": np.ma.asarray(np.ones((1, 4))),
        "sp": np.ma.asarray(np.full((1, 4), 100_000.0)),
        "ssrd": np.ma.asarray([[-1.8, 7200.0, 7200.0, 3600.0]]),
        "fdir": np.ma.asarray([[0.0, -1.8, 7201.8, 1800.0]]),
    }

    transformed = era5_sharded._transformed_batch(arrays)

    assert transformed["reasons"].tolist() == [0, 0, 0, 0]
    assert transformed["statuses"].tolist() == [
        "combined-adjustment",
        "negative-direct-numerical-zero",
        "direct-closure-numerical-adjustment",
        "low-ghi-zero-direct",
    ]
