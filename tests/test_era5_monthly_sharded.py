from __future__ import annotations

import csv
import hashlib
import io
import warnings
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

import pytest

from heatstressbench.app.data.era5 import materialization as era5_materialization
from heatstressbench.app.data.era5 import monthly as era5_monthly_sharded
from heatstressbench.app.data.era5 import sharded as era5_sharded
from heatstressbench.app.data.era5.core import _fixed, coordinate_token
from heatstressbench.app.data.era5.global_source import VerifiedEra5Acquisition
from heatstressbench.app.data.era5.materialization import (
    _PROJECTION_HEADERS,
    _format_fixed_array,
    _source_batches,
    _transformed_batch,
    materialize_target_shards,
)
from heatstressbench.app.data.era5.monthly import (
    Era5MonthlyDataset,
    Era5MonthlyDay,
    Era5MonthlyFiles,
    build_monthly_era5_bundle,
    prepare_monthly_era5_bundle,
    verify_monthly_era5_dataset,
)
from heatstressbench.app.data.era5.sharded import (
    Era5ArrayLoader,
    Era5Day,
    Era5ExecutionShard,
    Era5ShardedDataset,
    _latitude_chunk_size,
    execution_shards,
)
from heatstressbench.app.data.sharded import adapter_for_manifest
from heatstressbench.errors import BundleError
from heatstressbench.framework.records import canonical_json

netCDF4 = pytest.importorskip("netCDF4")
np = pytest.importorskip("numpy")


class _ChunkedVariable:
    def __init__(self, chunks: object) -> None:
        self._chunks = chunks

    def chunking(self) -> object:
        return self._chunks


def test_latitude_batch_size_uses_common_source_chunk_alignment() -> None:
    assert (
        _latitude_chunk_size(
            (_ChunkedVariable([124, 121, 240]), _ChunkedVariable([124, 121, 240])), 721
        )
        == 121
    )
    assert (
        _latitude_chunk_size(
            (_ChunkedVariable([124, 121, 240]), _ChunkedVariable([124, 11, 240])), 721
        )
        == 11
    )
    assert (
        _latitude_chunk_size(
            (_ChunkedVariable([124, 121, 240]), _ChunkedVariable("contiguous")), 721
        )
        == 1
    )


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
                chunksizes=(24, 2, 2),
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
        VerifiedEra5Acquisition(
            source,
            2025,
            "a" * 64,
            "sha256:" + "b" * 64,
            123,
            artifacts,
            frozenset((2025, month) for month in range(1, 13)),
        ),
        instantaneous,
        accumulated,
    )


def test_manifest_only_bundle_and_adapter_dispatch(tmp_path: Path, monkeypatch) -> None:
    acquisition, _, _ = _source(tmp_path)
    monkeypatch.setattr(
        era5_monthly_sharded,
        "verify_global_era5_acquisition",
        lambda path, **_kwargs: acquisition,
    )
    output = tmp_path / "bundle"

    summary = build_monthly_era5_bundle(acquisition.root, output)

    assert summary.day_count == 365
    assert summary.land_cell_count == 4
    assert list(output.iterdir()) == [output / "manifest.json"]
    assert adapter_for_manifest(output / "manifest.json") is era5_monthly_sharded.ADAPTER
    assert (
        verify_monthly_era5_dataset(output, acquisition_root=acquisition.root).bundle_id
        == summary.bundle_id
    )

    manifest = era5_monthly_sharded.read_object(output / "manifest.json")
    manifest["source"]["content_id"] = "sha256:" + "c" * 64
    (output / "manifest.json").write_bytes(canonical_json(manifest))
    with pytest.raises(BundleError, match="source identity differs"):
        verify_monthly_era5_dataset(output, acquisition_root=acquisition.root)


def test_run_preparation_verifies_only_selected_month_once(tmp_path: Path, monkeypatch) -> None:
    acquisition, _, _ = _source(tmp_path)
    calls: list[frozenset[tuple[int, int]] | None] = []

    def verify(path: Path, *, periods=None) -> VerifiedEra5Acquisition:
        assert path == acquisition.root
        calls.append(periods)
        return acquisition

    monkeypatch.setattr(era5_monthly_sharded, "verify_global_era5_acquisition", verify)

    dataset = prepare_monthly_era5_bundle(
        acquisition.root,
        tmp_path / "bundle",
        date(2025, 1, 1),
        date(2025, 1, 1),
    )

    assert calls == [frozenset({(2025, 1)})]
    assert tuple(day.date for day in dataset.days) == (date(2025, 1, 1),)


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
    with dataset.open_day(day) as loader:
        assert loader.latitude_chunk_size == 2
        assert all(array.shape == (24, 2, 2) for array in loader(0, 2).values())

    materialized = materialize_target_shards(dataset, shards[0], tmp_path / "workloads")
    first_rows = {}
    for target, workload in materialized.targets.items():
        with workload.path.open(encoding="ascii", newline="") as stream:
            first_rows[target] = next(csv.DictReader(stream))
    assert {target: row["timestamp_utc"] for target, row in first_rows.items()} == {
        "heatstress": "2025-01-01T23:00:00Z",
        "heatstress-r": "2025-01-01T23:30:00Z",
        "heatstress-jl": "2025-01-01T23:30:00Z",
        "argonne-liljegren-c": "2025-01-01T23:30:00Z",
        "heatmetrics": "2025-01-01T23:30:00Z",
        "mdljts-wbgt": "2025-01-01T23:30:00Z",
        "meteor": "2025-01-01T23:30:00Z",
        "kong-huber-pywbgt": "2025-01-01T23:30:00Z",
        "kwodzicki-pywbgt": "2025-01-02T00:00:00Z",
        "lwbgt": "2025-01-01T23:30:00Z",
        "thermofeel": "2025-01-01T23:30:00Z",
    }
    assert first_rows["kwodzicki-pywbgt"]["source_interval_start_utc"] == "2025-01-01T23:00:00Z"
    with materialized.targets["argonne-liljegren-c"].path.open(
        encoding="ascii", newline=""
    ) as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 48
    assert rows[0]["row_id"].endswith("2025010200")
    assert rows[-1]["row_id"].endswith("2025010223")
    assert float(rows[0]["air_temperature_c"]) == pytest.approx(31.0)
    assert rows[0]["wind_speed_m_s"] == "1.414214"
    assert len({workload.path for workload in materialized.targets.values()}) == 4
    assert set(materialized.operational_timings_ns) == {
        "coverage_validation_ns",
        "csv_close_ns",
        "csv_setup_ns",
        "csv_write_ns",
        "identity_finalize_ns",
        "invariant_preparation_ns",
        "numeric_formatting_ns",
        "projection_assembly_ns",
        "source_read_ns",
        "total_ns",
        "vector_transform_ns",
        "workload_hash_chmod_ns",
    }
    assert all(value >= 0 for value in materialized.operational_timings_ns.values())
    assert (
        materialized.targets["heatstress-r"].path
        == materialized.targets["argonne-liljegren-c"].path
        == materialized.targets["kong-huber-pywbgt"].path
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
    heatstress = materialize_target_shards(
        dataset, shards[0], tmp_path / "heatstress-only", ("heatstress",)
    )
    base = materialize_target_shards(
        dataset, shards[0], tmp_path / "base-only", ("argonne-liljegren-c",)
    )
    assert set(heatstress.targets) == {"heatstress"}
    assert {path.name for path in (tmp_path / "heatstress-only").iterdir()} == {"heatstress.csv"}
    assert set(base.targets) == {"argonne-liljegren-c"}
    assert {path.name for path in (tmp_path / "base-only").iterdir()} == {"base.csv"}


def _scalar_projection_oracle(dataset: object, shard: Era5ExecutionShard) -> dict[str, bytes]:
    times = shard.day.times
    streams = {name: io.StringIO(newline="") for name in _PROJECTION_HEADERS}
    writers = {name: csv.writer(stream, lineterminator="\n") for name, stream in streams.items()}
    for name, header in _PROJECTION_HEADERS.items():
        writers[name].writerow(header)
    for cells, arrays in _source_batches(dataset, shard, times):
        transformed = _transformed_batch(arrays)
        for index in np.flatnonzero(transformed["reasons"] == 0):
            cell_offset, time_index = divmod(int(index), 24)
            latitude_index, longitude_index, _ = cells[cell_offset]
            valid_time = times[time_index]
            row_id = (
                "era5-global-"
                + coordinate_token(
                    dataset.latitude[latitude_index], dataset.longitude[longitude_index]
                )
                + f"-{valid_time:%Y%m%d%H}"
            )
            start = (valid_time - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            end = valid_time.strftime("%Y-%m-%dT%H:%M:%SZ")
            midpoint = (valid_time - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
            air = _fixed(float(transformed["air"][index]), 6)
            dew = _fixed(float(transformed["dew"][index]), 6)
            wind = _fixed(float(transformed["wind"][index]), 6)
            pressure = _fixed(float(transformed["pressure"][index]), 6)
            ghi = _fixed(float(transformed["ghi"][index]), 9)
            direct = _fixed(float(transformed["direct"][index]), 9)
            diffuse = format(Decimal(ghi) - Decimal(direct), ".9f")
            fraction = (
                "0.000000000"
                if Decimal(ghi) <= 1
                else format(
                    (Decimal(direct) / Decimal(ghi)).quantize(
                        Decimal("0.000000001"), rounding=ROUND_HALF_EVEN
                    ),
                    ".9f",
                )
            )
            longitude = _fixed(dataset.longitude[longitude_index], 4)
            latitude = _fixed(dataset.latitude[latitude_index], 4)
            base = (
                row_id,
                air,
                dew,
                wind,
                ghi,
                midpoint,
                longitude,
                latitude,
                pressure,
                fraction,
            )
            writers["heatstress"].writerow(
                (
                    row_id,
                    air,
                    dew,
                    wind,
                    ghi,
                    start,
                    longitude,
                    latitude,
                    "1010",
                    "0.8",
                )
            )
            writers["base"].writerow(base)
            writers["julia"].writerow((*base, diffuse))
            writers["kwodzicki-pywbgt"].writerow(
                (
                    row_id,
                    air,
                    dew,
                    wind,
                    ghi,
                    end,
                    longitude,
                    latitude,
                    pressure,
                    fraction,
                    start,
                )
            )
    return {name: stream.getvalue().encode("ascii") for name, stream in streams.items()}


def test_columnar_projection_matches_frozen_scalar_oracle_and_golden_hashes(
    tmp_path: Path,
) -> None:
    acquisition, instantaneous, accumulated = _source(tmp_path)
    times = tuple(datetime(2025, 1, 2, hour, tzinfo=UTC) for hour in range(24))
    day = Era5MonthlyDay(
        date(2025, 1, 2), Era5MonthlyFiles(1, instantaneous, accumulated), 24, times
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
    shard = execution_shards(dataset, 48)[0]
    expected = _scalar_projection_oracle(dataset, shard)

    result = materialize_target_shards(dataset, shard, tmp_path / "columnar")
    actual = {
        workload.path.stem: workload.path.read_bytes() for workload in set(result.targets.values())
    }

    assert actual == expected
    assert {name: hashlib.sha256(value).hexdigest() for name, value in actual.items()} == {
        "julia": "e2a543265511290d36fef063b0563d81e5c2f6f732a9c9ef190c8103381d250b",
        "heatstress": "ab5b74a18a5c81595a3d4adc5a51de3d996bf074ef3300f383f8262a6c1fc05d",
        "base": "8c2334d8adfa9dac788907846ff29eb5a9be8f5bcbd535b40ec986660a49b2ee",
        "kwodzicki-pywbgt": "bd1cdb2d901823d9d51896ffa60ad00a90ad7f0b4278cfe8a6f35d4ef82f445a",
    }
    assert all(b"\r" not in value and b'"' not in value for value in actual.values())


@pytest.mark.parametrize("digits", [4, 6, 9])
def test_vectorized_fixed_formatting_matches_scalar_half_even_oracle(digits: int) -> None:
    rng = np.random.default_rng(20260806 + digits)
    random_values = np.concatenate(
        (
            rng.uniform(-20_000, 20_000, 50_000),
            rng.uniform(-180, 180, 2_000),
            rng.uniform(0, 1_500, 2_000),
            np.asarray(
                [
                    0.0,
                    -0.0,
                    np.nextafter(0.0, 1.0),
                    np.nextafter(0.0, -1.0),
                    1_000_000_000_000.0,
                    -1_000_000_000_000.0,
                ]
            ),
        )
    )
    formatted, fallback_count = _format_fixed_array(random_values, digits)

    assert formatted.tolist() == [_fixed(float(value), digits) for value in random_values]
    assert fallback_count >= 2

    halfway = np.asarray([(integer + 0.5) / 10**digits for integer in range(-500, 501)])
    boundaries = np.concatenate(
        (
            np.nextafter(halfway, -np.inf),
            halfway,
            np.nextafter(halfway, np.inf),
        )
    )
    formatted, fallback_count = _format_fixed_array(boundaries, digits)

    assert formatted.tolist() == [_fixed(float(value), digits) for value in boundaries]
    assert fallback_count == len(boundaries)


class _MemoryDataset:
    def __init__(self, cell_count: int, *, reject_one: bool = False) -> None:
        self.latitude = (0.0,)
        self.longitude = tuple((index - cell_count // 2) / 10_000 for index in range(cell_count))
        self.land_cells = tuple((0, index, 1.0) for index in range(cell_count))
        self.times = tuple(datetime(2024, 2, 29, hour, tzinfo=UTC) for hour in range(24))
        self.day = Era5Day(date(2024, 2, 29), Path("unused.nc"), "a" * 64, self.times)
        self.reject_one = reject_one

    @contextmanager
    def open_day(self, day: object):
        assert day is self.day

        def load(latitude_start: int, latitude_stop: int) -> dict[str, object]:
            assert (latitude_start, latitude_stop) == (0, 1)
            shape = (24, 1, len(self.longitude))
            arrays = {
                "t2m": np.full(shape, 303.15),
                "d2m": np.full(shape, 298.15),
                "u10": np.full(shape, 1.0),
                "v10": np.full(shape, 1.0),
                "sp": np.full(shape, 100_000.0),
                "ssrd": np.full(shape, 1_080_000.0),
                "fdir": np.full(shape, 360_000.0),
            }
            if self.reject_one:
                arrays["t2m"][23, 0, -1] = np.nan
            return arrays

        yield Era5ArrayLoader(1, load)

    def shard(self) -> Era5ExecutionShard:
        return Era5ExecutionShard(
            "2024-02-29-0001",
            self.day,
            1,
            0,
            len(self.land_cells),
            len(self.land_cells) * 24,
        )


def _workload_identities(result: object) -> dict[str, str]:
    return {target: workload.sha256 for target, workload in result.targets.items()}


@pytest.mark.parametrize("batch_cells", [1, 23, 24, 25, 2_047, 2_048, 2_049])
def test_projection_batch_partition_preserves_all_identities(
    tmp_path: Path, monkeypatch, batch_cells: int
) -> None:
    dataset = _MemoryDataset(25, reject_one=True)
    monkeypatch.setattr(era5_materialization, "_PROJECTION_BATCH_CELLS", 2_049)
    expected = materialize_target_shards(dataset, dataset.shard(), tmp_path / "expected")
    monkeypatch.setattr(era5_materialization, "_PROJECTION_BATCH_CELLS", batch_cells)

    actual = materialize_target_shards(dataset, dataset.shard(), tmp_path / "actual")

    assert actual.row_count == 599
    assert actual.rejected_rows == 1
    assert actual.rejection_counts == {"non-finite-source-value": 1}
    assert actual.row_ids_sha256 == expected.row_ids_sha256
    assert actual.materialization_sha256 == expected.materialization_sha256
    assert _workload_identities(actual) == _workload_identities(expected)
    base = actual.targets["thermofeel"].path.read_bytes()
    assert base.count(b"row_id,") == 1
    assert base.count(b"\n") == actual.row_count + 1


def test_two_metre_projection_is_derived_once_without_changing_native_targets(
    tmp_path: Path,
) -> None:
    dataset = _MemoryDataset(1)
    result = materialize_target_shards(
        dataset,
        dataset.shard(),
        tmp_path / "mixed-heights",
        ("heatstress", "thermofeel"),
        {"heatstress": 2, "thermofeel": 10},
    )

    with result.targets["heatstress"].path.open(encoding="ascii", newline="") as stream:
        converted = next(csv.DictReader(stream))
    with result.targets["thermofeel"].path.open(encoding="ascii", newline="") as stream:
        native = next(csv.DictReader(stream))

    assert result.targets["heatstress"].path.name == "heatstress-2m.csv"
    assert result.targets["thermofeel"].path.name == "base.csv"
    assert float(converted["wind_speed_m_s"]) < float(native["wind_speed_m_s"])
    assert native["wind_speed_m_s"] == "1.414214"


def test_default_projection_batch_bound_preserves_2049_cell_boundary(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = _MemoryDataset(2_049, reject_one=True)
    monkeypatch.setattr(era5_materialization, "_PROJECTION_BATCH_CELLS", 2_049)
    single = materialize_target_shards(dataset, dataset.shard(), tmp_path / "single")
    monkeypatch.setattr(era5_materialization, "_PROJECTION_BATCH_CELLS", 2_048)

    split = materialize_target_shards(dataset, dataset.shard(), tmp_path / "split")

    assert split.row_count == 49_175
    assert split.row_ids_sha256 == single.row_ids_sha256
    assert split.materialization_sha256 == single.materialization_sha256
    assert _workload_identities(split) == _workload_identities(single)


@pytest.mark.parametrize(
    "failure",
    ["format", "arrow", "write-1", "write-2", "write-3", "write-4", "hash", "chmod"],
)
def test_materialization_failure_removes_all_partial_workloads(
    tmp_path: Path, monkeypatch, failure: str
) -> None:
    dataset = _MemoryDataset(2)
    output = tmp_path / failure
    if failure == "format":
        monkeypatch.setattr(
            era5_materialization,
            "_formatted_projection_columns",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("format failed")),
        )
    elif failure == "arrow":
        monkeypatch.setattr(
            era5_materialization,
            "_arrow_projections",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("arrow failed")),
        )
    elif failure.startswith("write-"):
        fail_at = int(failure.removeprefix("write-"))
        original_write = era5_materialization._write_arrow_csv
        calls = 0

        def failing_write(projection: object, stream: object, options: object) -> None:
            nonlocal calls
            calls += 1
            if calls == fail_at:
                raise OSError("write failed")
            original_write(projection, stream, options)

        monkeypatch.setattr(era5_materialization, "_write_arrow_csv", failing_write)
    elif failure == "hash":
        monkeypatch.setattr(
            era5_materialization,
            "sha256_file",
            lambda _path: (_ for _ in ()).throw(OSError("hash failed")),
        )
    else:
        original_chmod = Path.chmod

        def failing_chmod(path: Path, mode: int) -> None:
            if path.suffix == ".csv":
                raise OSError("chmod failed")
            original_chmod(path, mode)

        monkeypatch.setattr(Path, "chmod", failing_chmod)

    with pytest.raises(OSError):
        materialize_target_shards(dataset, dataset.shard(), output)

    assert not output.exists()


def test_source_batches_read_chunk_aligned_native_longitude_slabs() -> None:
    times = tuple(datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(24))
    day = Era5Day(date(2025, 1, 1), Path("unused.nc"), "a" * 64, times)
    calls: list[tuple[int, int]] = []

    class ChunkedDataset:
        latitude = (1.5, 0.5, -0.5, -1.5)
        longitude = (-180.0, -90.0, 0.0, 90.0)
        longitude_source_indices = (2, 3, 0, 1)
        land_cells = (
            (0, 0, 1.0),
            (0, 2, 1.0),
            (1, 1, 1.0),
            (2, 3, 1.0),
            (3, 0, 1.0),
        )

        @contextmanager
        def open_day(self, value: object):
            assert value is day

            def load(latitude_start: int, latitude_stop: int) -> dict[str, object]:
                calls.append((latitude_start, latitude_stop))
                values = np.empty((24, latitude_stop - latitude_start, 4), dtype=np.float32)
                for offset, latitude_index in enumerate(range(latitude_start, latitude_stop)):
                    values[:, offset, :] = latitude_index * 10 + np.arange(4)
                return {name: values.copy() for name in era5_sharded.VARIABLES}

            yield Era5ArrayLoader(2, load)

    dataset = ChunkedDataset()
    shard = Era5ExecutionShard("2025-01-01-0001", day, 1, 0, 5, 120)

    batches = _source_batches(dataset, shard, times)  # type: ignore[arg-type]

    assert calls == [(0, 2), (2, 4)]
    assert [len(cells) for cells, _ in batches] == [3, 2]
    assert batches[0][1]["t2m"].shape == (24, 3)
    assert batches[0][1]["t2m"][0].tolist() == [2.0, 0.0, 13.0]
    assert batches[1][1]["t2m"][0].tolist() == [21.0, 32.0]

    with pytest.raises(BundleError, match="at least 24"):
        execution_shards(dataset, 23)


def test_auto_terrain_follows_canonical_cells_after_source_longitude_rotation(tmp_path):
    times = tuple(datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(24))
    day = Era5Day(date(2025, 1, 1), tmp_path / "unused.nc", "a" * 64, times)

    class RotatedDataset:
        latitude = (0.25,)
        longitude = (-180.0, -90.0, 0.0, 90.0)
        longitude_source_indices = (2, 3, 0, 1)
        land_cells = tuple((0, index, 1.0) for index in range(4))

        @contextmanager
        def open_day(self, _day):
            def load(_start, _stop):
                values = {
                    name: np.full((24, 1, 4), value)
                    for name, value in {
                        "t2m": 300.0,
                        "d2m": 290.0,
                        "u10": 1.0,
                        "v10": 0.0,
                        "sp": 100000.0,
                        "ssrd": 1000000.0,
                        "fdir": 500000.0,
                    }.items()
                }
                values["u10"][:] = [1, 2, 3, 4]
                return values

            yield Era5ArrayLoader(1, load)

    dataset = RotatedDataset()
    shard = Era5ExecutionShard("2025-01-01-0001", day, 1, 0, 4, 96)
    result = materialize_target_shards(
        dataset,
        shard,
        tmp_path / "workloads",
        ("argonne-liljegren-c",),
        wind_terrains={"argonne-liljegren-c": "auto"},
        urban_mask=np.asarray([[True, False, False, True]], dtype=bool),
    )
    with result.targets["argonne-liljegren-c"].path.open() as stream:
        rows = list(csv.DictReader(stream))
    assert [
        (float(row["longitude_deg_east"]), float(row["wind_speed_m_s"]), row["urban"])
        for row in rows[::24]
    ] == [(-180, 3, "1"), (-90, 4, "0"), (0, 1, "0"), (90, 2, "1")]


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

    transformed = era5_materialization._transformed_batch(arrays)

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

    transformed = era5_materialization._transformed_batch(arrays)

    assert transformed["reasons"].tolist() == [0, 0, 0, 0]
    assert transformed["statuses"].tolist() == [
        "combined-adjustment",
        "negative-direct-numerical-zero",
        "direct-closure-numerical-adjustment",
        "low-ghi-zero-direct",
    ]
