from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from heatstressbench.app.catalog import packaged_path
from heatstressbench.app.data import era5
from heatstressbench.errors import BundleError
from heatstressbench.framework.records import canonical_json_bytes

PROFILE = packaged_path("profiles", "era5-land-2025-pilot")


def test_profile_and_requests_are_closed_and_ordered(tmp_path: Path) -> None:
    profile = era5.load_source_profile(PROFILE)
    requests = era5.era5_requests(profile)
    assert len(requests) == 9
    assert [(item.region_id, item.group_id) for item in requests[:3]] == [
        ("singapore-coastal", "instantaneous"),
        ("singapore-coastal", "accumulated"),
        ("singapore-coastal", "land-sea-mask"),
    ]
    assert requests[2].payload["day"] == ["15"]
    assert requests[2].payload["time"] == ["00:00"]
    changed = dict(profile.record)
    changed["year"] = "2026"
    path = tmp_path / "profile.json"
    path.write_bytes(canonical_json_bytes(changed))
    with pytest.raises(BundleError, match="recorded pilot"):
        era5.load_source_profile(path)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ((1.0, 0.4), (1.0, 0.0, 1.0, 0.0, "low-ghi-zero-direct")),
        ((100.0, 40.0), (100.0, 40.0, 60.0, 0.4, "unchanged")),
        ((-0.0005, 0.0), (0.0, 0.0, 0.0, 0.0, "combined-adjustment")),
        ((100.0, 100.0005), (100.0, 100.0, 0.0, 1.0, "direct-closure-numerical-adjustment")),
    ],
)
def test_radiation_normalization(value: tuple[float, float], expected: tuple[object, ...]) -> None:
    result = era5.normalize_radiation(*value)
    assert (
        result.ghi_w_m2,
        result.direct_horizontal_w_m2,
        result.normalized_dhi_w_m2,
        result.direct_fraction,
        result.status,
    ) == expected


def test_radiation_rejects_material_violations() -> None:
    with pytest.raises(era5.RowRejection, match="negative-ghi"):
        era5.normalize_radiation(-0.002, 0)
    with pytest.raises(era5.RowRejection, match="direct-radiation-exceeds-ghi"):
        era5.normalize_radiation(100, 100.002)


def test_land_threshold_coordinate_and_relative_humidity() -> None:
    assert era5.land_mask_agreement(False, True) == "vector-only-land"
    assert era5.land_mask_agreement(True, False) == "era5-only-land"
    assert era5.coordinate_token(2.5, 102.5) == "n025000-e1025000"
    assert era5.coordinate_token(-3.25, -60.0) == "s032500-w0600000"
    assert 70 < era5.derived_relative_humidity(30, 25) < 80
    with pytest.raises(era5.RowRejection, match="dew-point-exceeds"):
        era5.derived_relative_humidity(20, 21)


def _write_netcdf(target: Path, request: dict[str, object]) -> None:
    import netCDF4
    import numpy as np

    area = request["area"]
    assert isinstance(area, list)
    variables = request["variable"]
    assert isinstance(variables, list)
    days = request["day"]
    times = request["time"]
    assert isinstance(days, list) and isinstance(times, list)
    timestamps = [
        datetime(2025, 12, int(day), int(str(hour).split(":")[0]), tzinfo=UTC)
        for day in days
        for hour in times
    ]
    latitudes = np.linspace(float(area[0]), float(area[2]), 9)
    longitudes = np.linspace(float(area[1]), float(area[3]), 9)
    with netCDF4.Dataset(target, "w") as dataset:
        dataset.createDimension("valid_time", len(timestamps))
        dataset.createDimension("latitude", 9)
        dataset.createDimension("longitude", 9)
        valid_time = dataset.createVariable("valid_time", "i8", ("valid_time",))
        valid_time.units = "seconds since 1970-01-01 00:00:00"
        valid_time.calendar = "proleptic_gregorian"
        valid_time[:] = netCDF4.date2num(timestamps, valid_time.units, valid_time.calendar)
        number = dataset.createVariable("number", "i8")
        number.units = "1"
        number.assignValue(0)
        expver_dimensions = () if variables == ["land_sea_mask"] else ("valid_time",)
        expver = dataset.createVariable("expver", str, expver_dimensions)
        if expver_dimensions:
            expver[:] = np.asarray(["0001"] * len(timestamps), dtype=object)
        else:
            expver[0] = "0001"
        latitude = dataset.createVariable("latitude", "f8", ("latitude",))
        longitude = dataset.createVariable("longitude", "f8", ("longitude",))
        latitude[:] = latitudes
        longitude[:] = longitudes
        values = {
            "2m_temperature": ("t2m", "K", 303.15),
            "2m_dewpoint_temperature": ("d2m", "K", 298.15),
            "10m_u_component_of_wind": ("u10", "m s**-1", 1.0),
            "10m_v_component_of_wind": ("v10", "m s**-1", 2.0),
            "surface_pressure": ("sp", "Pa", 101000.0),
            "surface_solar_radiation_downwards": ("ssrd", "J m**-2", 720000.0),
            "total_sky_direct_solar_radiation_at_surface": ("fdir", "J m**-2", 360000.0),
            "land_sea_mask": ("lsm", "1", 0.0),
        }
        for source_name in variables:
            name, units, fill = values[str(source_name)]
            variable = dataset.createVariable(
                name, "f8", ("valid_time", "latitude", "longitude"), fill_value=-9999.0
            )
            variable.units = units
            data = np.full((len(timestamps), 9, 9), fill)
            if source_name == "land_sea_mask":
                data[0, 0, 0] = 0.6
                data[0, 0, 1] = 0.5
            variable[:] = data


def _write_vectors(root: Path) -> dict[str, Path]:
    import shapefile

    result: dict[str, Path] = {}
    for name, geometry_type in (
        ("land", shapefile.POLYGON),
        ("minor_islands", shapefile.POLYGON),
        ("coastline", shapefile.POLYLINE),
    ):
        directory = root / name
        directory.mkdir(parents=True)
        path = directory / f"{name}.shp"
        with shapefile.Writer(str(path), shapeType=geometry_type) as writer:
            writer.field("id", "N")
            points = [[-180, -90], [180, -90], [180, 90], [-180, 90], [-180, -90]]
            if geometry_type == shapefile.POLYGON:
                writer.poly([points])
            else:
                writer.line([points])
            writer.record(1)
        path.with_suffix(".prj").write_text(
            'GEOGCS["WGS 84",DATUM["WGS_1984"],SPHEROID["WGS 84",6378137,298.257223563]],'
            'PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433]]',
            encoding="ascii",
        )
        result[name] = path
    return result


def _write_source_notes(path: Path, vectors: dict[str, Path]) -> None:
    record = {
        "format_version": 1,
        "note": "Synthetic test source notes.",
        "sources": [
            {"id": item}
            for item in (
                "era5",
                "natural-earth-land",
                "natural-earth-minor-islands",
                "natural-earth-coastline",
            )
        ],
        "vector_files": {
            name: era5._shapefile_inventory(vector) for name, vector in vectors.items()
        },
    }
    path.write_bytes(canonical_json_bytes(record))


def test_atomic_acquisition_build_and_offline_verification(tmp_path: Path) -> None:
    pytest.importorskip("ecmwf.datastores")
    pytest.importorskip("netCDF4")
    pytest.importorskip("numpy")
    pytest.importorskip("shapefile")
    pytest.importorskip("shapely")

    class Result:
        request_id = "owned-test-job"

    def retrieve(_dataset: str, request: dict[str, object], target: Path) -> Result:
        _write_netcdf(target, request)
        return Result()

    instants = iter(
        [
            datetime(2026, 8, 3, 0, 0, tzinfo=UTC),
            datetime(2026, 8, 3, 0, 1, tzinfo=UTC),
        ]
    )
    acquisition = tmp_path / "acquisition"
    result = era5.acquire_era5(
        PROFILE,
        acquisition,
        retriever=retrieve,
        clock=lambda: next(instants),
        sleeper=lambda _: None,
    )
    assert result.request_count == 9
    acquisition_record = json.loads((acquisition / "acquisition.json").read_text())
    assert acquisition_record["retrieval_client"]["name"] == "ecmwf-datastores-client"
    acquisition_record["retrieval_client"]["version"] = "unavailable-at-build-time"
    (acquisition / "acquisition.json").write_bytes(canonical_json_bytes(acquisition_record))
    vectors = _write_vectors(tmp_path / "vectors")
    rights = tmp_path / "source-notes.json"
    _write_source_notes(rights, vectors)
    bundle = tmp_path / "bundle"
    summary = era5.build_era5_bundle(
        acquisition,
        PROFILE,
        rights,
        vectors["land"],
        vectors["minor_islands"],
        vectors["coastline"],
        bundle,
        creation_revision="owned-test-revision",
    )
    assert summary.accepted_rows == 3 * 168
    assert summary.rejected_rows == 0
    verified = era5.verify_era5_bundle(bundle)
    assert verified.bundle_id == summary.bundle_id


def test_failed_acquisition_is_not_promoted(tmp_path: Path) -> None:
    output = tmp_path / "acquisition"

    def fail(_dataset: str, _request: dict[str, object], _target: Path) -> object:
        raise ValueError("permanent failure containing no credential")

    with pytest.raises(BundleError, match="request failed"):
        era5.acquire_era5(PROFILE, output, retriever=fail)
    assert not output.exists()
