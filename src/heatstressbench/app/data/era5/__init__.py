"""Strict ERA5 pilot acquisition, normalization, and bundle verification."""

from __future__ import annotations

import csv
import importlib.metadata
import io
import json
import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Protocol

from heatstressbench.app.data.bundle import DatasetBundle
from heatstressbench.errors import BundleError
from heatstressbench.framework.records import canonical_json_bytes, sha256_file, sha256_hex

PROFILE_ID = "hsb-era5-land-2025-pilot-v1"
DATASET_ID = "reanalysis-era5-single-levels"
SCHEMA_ID = "hsb-wbgt-era5-land-hourly-v1"
IMPORTER_ID = "hsb-era5-land-hourly-v1"
RETRIEVAL_CLIENT = "ecmwf-datastores-client"
FORMAT_VERSION = 1
GROUPS = ("instantaneous", "accumulated", "land-sea-mask")
VARIABLES = {
    "instantaneous": (
        "2m_temperature",
        "2m_dewpoint_temperature",
        "10m_u_component_of_wind",
        "10m_v_component_of_wind",
        "surface_pressure",
    ),
    "accumulated": (
        "surface_solar_radiation_downwards",
        "total_sky_direct_solar_radiation_at_surface",
    ),
    "land-sea-mask": ("land_sea_mask",),
}
NETCDF_NAMES = {
    "2m_temperature": "t2m",
    "2m_dewpoint_temperature": "d2m",
    "10m_u_component_of_wind": "u10",
    "10m_v_component_of_wind": "v10",
    "surface_pressure": "sp",
    "surface_solar_radiation_downwards": "ssrd",
    "total_sky_direct_solar_radiation_at_surface": "fdir",
    "land_sea_mask": "lsm",
}
EXPECTED_UNITS = {
    "t2m": {"K"},
    "d2m": {"K"},
    "u10": {"m s**-1", "m s-1", "m/s"},
    "v10": {"m s**-1", "m s-1", "m/s"},
    "sp": {"Pa"},
    "ssrd": {"J m**-2", "J m-2", "J/m^2"},
    "fdir": {"J m**-2", "J m-2", "J/m^2"},
    "lsm": {"1", "(0 - 1)", "dimensionless"},
}
REGIONS = (
    ("singapore-coastal", ("2.5", "102.5", "0.5", "104.5")),
    ("new-delhi-inland", ("29.5", "76.5", "27.5", "78.5")),
    ("yakutsk-high-latitude", ("63.0", "128.5", "61.0", "130.5")),
)
DAYS = ("15", "16", "17", "18", "19", "20", "21")
TIMES = tuple(f"{hour:02d}:00" for hour in range(24))
DATA_HEADER = (
    "row_id",
    "region_id",
    "grid_cell_id",
    "interval_start_utc",
    "interval_end_utc",
    "solar_geometry_time_utc",
    "longitude_deg_east",
    "latitude_deg_north",
    "land_fraction",
    "air_temperature_c",
    "dew_point_c",
    "derived_relative_humidity_pct",
    "wind_u_10m_m_s",
    "wind_v_10m_m_s",
    "wind_speed_10m_m_s",
    "pressure_hpa",
    "ssrd_j_m2",
    "fdir_j_m2",
    "raw_ghi_w_m2",
    "raw_direct_horizontal_w_m2",
    "ghi_w_m2",
    "direct_horizontal_w_m2",
    "normalized_dhi_w_m2",
    "direct_fraction",
    "radiation_normalization_status",
)
GRID_HEADER = (
    "region_id",
    "grid_cell_id",
    "latitude_deg_north",
    "longitude_deg_east",
    "land_fraction",
    "era5_land",
)
SELECTION_HEADER = (
    "region_id",
    "grid_cell_id",
    "land_fraction",
    "selection_status",
    "selection_reason",
)
REJECTION_HEADER = (
    "row_id",
    "region_id",
    "grid_cell_id",
    "interval_end_utc",
    "reason_code",
)
ROW_DIGEST_HEADER = ("row_id", "sha256")
RADIATION_STATUSES = {
    "unchanged",
    "negative-ghi-numerical-zero",
    "negative-direct-numerical-zero",
    "direct-closure-numerical-adjustment",
    "low-ghi-zero-direct",
    "combined-adjustment",
}
REJECTION_CODES = {
    "missing-source-value",
    "non-finite-source-value",
    "dew-point-exceeds-air-temperature",
    "nonpositive-pressure",
    "invalid-wind-speed",
    "invalid-land-fraction",
    "negative-ghi",
    "negative-direct-radiation",
    "direct-radiation-exceeds-ghi",
    "invalid-relative-humidity",
}


class _Retriever(Protocol):
    def __call__(self, dataset: str, request: dict[str, object], target: Path) -> object: ...


@dataclass(frozen=True, slots=True)
class Era5Profile:
    path: Path
    record: dict[str, object]
    sha256: str


@dataclass(frozen=True, slots=True)
class Era5Request:
    region_id: str
    group_id: str
    filename: str
    payload: dict[str, object]
    sha256: str


@dataclass(frozen=True, slots=True)
class Era5AcquisitionSummary:
    output: Path
    profile_id: str
    request_count: int
    acquisition_sha256: str


@dataclass(frozen=True, slots=True)
class Era5BundleSummary:
    output: Path
    bundle_id: str
    accepted_rows: int
    rejected_rows: int
    data_sha256: str
    manifest_sha256: str


@dataclass(frozen=True, slots=True)
class RadiationResult:
    ghi_w_m2: float
    direct_horizontal_w_m2: float
    normalized_dhi_w_m2: float
    direct_fraction: float
    status: str


class RowRejection(ValueError):
    def __init__(self, reason_code: str) -> None:
        if reason_code not in REJECTION_CODES:
            raise AssertionError(f"unknown ERA5 rejection code: {reason_code}")
        super().__init__(reason_code)
        self.reason_code = reason_code


def _expected_profile() -> dict[str, object]:
    return {
        "dataset": DATASET_ID,
        "days": list(DAYS),
        "format_version": 1,
        "grid": ["0.25", "0.25"],
        "land_selection": {
            "operator": ">",
            "threshold": "0.5",
            "variable": "land_sea_mask",
        },
        "month": "12",
        "product_type": "reanalysis",
        "profile_id": PROFILE_ID,
        "radiation": {
            "accumulation_seconds": 3600,
            "low_ghi_threshold_w_m2": "1",
            "numerical_zero_tolerance_w_m2": "0.001",
        },
        "regions": [{"area": list(area), "id": name} for name, area in REGIONS],
        "times": list(TIMES),
        "variables": {
            "accumulated": list(VARIABLES["accumulated"]),
            "instantaneous": list(VARIABLES["instantaneous"]),
            "invariant": ["land_sea_mask"],
        },
        "year": "2025",
    }


def load_source_profile(path: Path) -> Era5Profile:
    """Load the recorded pilot profile while allowing manifest extensions."""

    try:
        content = path.read_bytes()
        record = json.loads(content)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError(f"ERA5 source profile is malformed: {path}") from error
    canonical_content = canonical_json_bytes(record) if isinstance(record, dict) else b""
    if not isinstance(record, dict) or content.replace(b"\r\n", b"\n") != canonical_content:
        raise BundleError("ERA5 source profile must be canonical ASCII JSON")
    expected = _expected_profile()
    if any(record.get(key) != value for key, value in expected.items()):
        raise BundleError("ERA5 source profile differs from the recorded pilot")
    return Era5Profile(path.resolve(), record, sha256_hex(canonical_content))


def _request_bytes(payload: dict[str, object]) -> bytes:
    return (
        json.dumps(payload, allow_nan=False, separators=(",", ":"), sort_keys=True).encode("ascii")
        + b"\n"
    )


def era5_requests(profile: Era5Profile) -> tuple[Era5Request, ...]:
    """Create nine deterministic requests using the current CDS request schema."""

    result: list[Era5Request] = []
    for region_id, area in REGIONS:
        for group in GROUPS:
            variables = VARIABLES[group]
            payload: dict[str, object] = {
                "area": [float(value) for value in area],
                "data_format": "netcdf",
                "day": [DAYS[0]] if group == "land-sea-mask" else list(DAYS),
                "download_format": "unarchived",
                "month": ["12"],
                "product_type": ["reanalysis"],
                "time": [TIMES[0]] if group == "land-sea-mask" else list(TIMES),
                "variable": list(variables),
                "year": ["2025"],
            }
            filename = f"{region_id}-{group}.nc"
            result.append(
                Era5Request(
                    region_id,
                    group,
                    filename,
                    payload,
                    sha256_hex(_request_bytes(payload)),
                )
            )
    return tuple(result)


def request_record(profile: Era5Profile) -> dict[str, object]:
    return {
        "dataset": DATASET_ID,
        "format_version": 1,
        "profile_id": PROFILE_ID,
        "profile_sha256": profile.sha256,
        "requests": [
            {
                "filename": f"raw/{item.filename}",
                "group_id": item.group_id,
                "payload": item.payload,
                "region_id": item.region_id,
                "request_sha256": item.sha256,
            }
            for item in era5_requests(profile)
        ],
    }


def acquire_era5(
    profile_path: Path,
    output: Path,
    *,
    retriever: _Retriever | None = None,
    clock: Callable[[], datetime] | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> Era5AcquisitionSummary:
    """Atomically acquire all nine pilot responses with bounded retries."""

    from heatstressbench.app.data.era5.acquisition import acquire_era5 as acquire

    return acquire(
        profile_path,
        output,
        retriever=retriever,
        clock=clock,
        sleeper=sleeper,
    )


def verify_acquisition(root: Path, profile: Era5Profile) -> tuple[dict[str, object], bytes]:
    from heatstressbench.app.data.era5.acquisition import verify_acquisition as verify

    return verify(root, profile)


def _optional_netcdf() -> tuple[object, object]:
    try:
        import netCDF4
        import numpy
    except ImportError as error:
        raise BundleError(
            "ERA5 bundle construction requires the 'era5' optional dependency"
        ) from error
    return netCDF4, numpy


def _expected_coordinates(area: tuple[str, ...]) -> tuple[tuple[float, ...], tuple[float, ...]]:
    north, west, south, east = (Decimal(value) for value in area)
    step = Decimal("0.25")
    latitudes = tuple(float(north - step * index) for index in range(9))
    longitudes = tuple(float(west + step * index) for index in range(9))
    if Decimal(str(latitudes[-1])) != south or Decimal(str(longitudes[-1])) != east:
        raise AssertionError("recorded ERA5 grid bounds are inconsistent")
    return latitudes, longitudes


def _expected_times(group: str) -> tuple[datetime, ...]:
    result = tuple(
        datetime(2025, 12, int(day), hour, tzinfo=UTC) for day in DAYS for hour in range(24)
    )
    return result[:1] if group == "land-sea-mask" else result


def _time_text(value: object) -> str:
    try:
        return (
            f"{int(value.year):04d}-{int(value.month):02d}-{int(value.day):02d}T"
            f"{int(value.hour):02d}:{int(value.minute):02d}:{int(value.second):02d}Z"
        )
    except (AttributeError, TypeError, ValueError) as error:
        raise BundleError("ERA5 NetCDF time coordinate is malformed") from error


def _netcdf_metadata(variable: object) -> dict[str, object]:
    attributes = set(variable.ncattrs())  # type: ignore[attr-defined]
    fill = getattr(variable, "_FillValue", None)
    missing = getattr(variable, "missing_value", None)
    return {
        "dimensions": list(variable.dimensions),  # type: ignore[attr-defined]
        "fill_value": None if fill is None else str(fill),
        "missing_value": None if missing is None else str(missing),
        "units": str(getattr(variable, "units", "")),
        "attributes": sorted(str(item) for item in attributes),
    }


def _read_netcdf(
    path: Path, region_id: str, area: tuple[str, ...], group: str
) -> dict[str, object]:
    netcdf4, np = _optional_netcdf()
    expected_names = tuple(NETCDF_NAMES[item] for item in VARIABLES[group])
    with netcdf4.Dataset(path, mode="r") as dataset:  # type: ignore[attr-defined]
        variables = set(dataset.variables)
        time_name = (
            "valid_time" if "valid_time" in variables else "time" if "time" in variables else None
        )
        if time_name is None:
            raise BundleError(f"ERA5 NetCDF time coordinate differs: {path}")
        expected_set = {time_name, "latitude", "longitude", "number", "expver", *expected_names}
        if variables != expected_set:
            raise BundleError(f"ERA5 NetCDF variable inventory differs: {path}")
        if set(dataset.dimensions) != {time_name, "latitude", "longitude"}:
            raise BundleError(f"ERA5 NetCDF dimensions differ: {path}")
        latitude = np.asarray(dataset.variables["latitude"][:], dtype=float)
        longitude = np.asarray(dataset.variables["longitude"][:], dtype=float)
        expected_latitude, expected_longitude = _expected_coordinates(area)
        if latitude.shape != (9,) or longitude.shape != (9,):
            raise BundleError(f"ERA5 NetCDF grid shape differs: {path}")
        if not np.array_equal(latitude, np.asarray(expected_latitude)) or not np.array_equal(
            longitude, np.asarray(expected_longitude)
        ):
            raise BundleError(f"ERA5 NetCDF coordinates differ: {region_id}/{group}")
        time_variable = dataset.variables[time_name]
        units = getattr(time_variable, "units", None)
        calendar = str(getattr(time_variable, "calendar", "standard"))
        if not isinstance(units, str) or calendar not in {
            "standard",
            "gregorian",
            "proleptic_gregorian",
        }:
            raise BundleError(f"ERA5 NetCDF time metadata differs: {path}")
        converted = netcdf4.num2date(  # type: ignore[attr-defined]
            time_variable[:], units=units, calendar=calendar, only_use_cftime_datetimes=True
        )
        observed_times = tuple(_time_text(value) for value in converted)
        expected_times = tuple(
            value.strftime("%Y-%m-%dT%H:%M:%SZ") for value in _expected_times(group)
        )
        if observed_times != expected_times or len(set(observed_times)) != len(observed_times):
            raise BundleError(f"ERA5 NetCDF time coverage differs: {region_id}/{group}")
        number = dataset.variables["number"]
        expver = dataset.variables["expver"]
        expected_expver_dimensions = () if group == "land-sea-mask" else (time_name,)
        number_value = int(number[:])
        expver_values = (
            [str(expver[:])] if not expver.dimensions else [str(value) for value in expver[:]]
        )
        if (
            tuple(number.dimensions) != ()
            or str(getattr(number, "units", "")) != "1"
            or number_value != 0
            or tuple(expver.dimensions) != expected_expver_dimensions
            or len(expver_values) != len(expected_times)
            or set(expver_values) != {"0001"}
        ):
            raise BundleError(f"ERA5 NetCDF number/expver auxiliaries differ: {path}")
        values: dict[str, object] = {}
        metadata: dict[str, object] = {}
        for name in expected_names:
            variable = dataset.variables[name]
            if tuple(variable.dimensions) != (time_name, "latitude", "longitude"):
                raise BundleError(f"ERA5 NetCDF variable dimensions differ: {name}")
            unit = str(getattr(variable, "units", ""))
            if unit not in EXPECTED_UNITS[name]:
                raise BundleError(f"ERA5 NetCDF units differ: {name}={unit}")
            array = np.ma.asarray(variable[:], dtype=float)
            if array.shape != (len(expected_times), 9, 9):
                raise BundleError(f"ERA5 NetCDF variable shape differs: {name}")
            compressed = array.compressed()
            if compressed.size and not bool(np.isfinite(compressed).all()):
                raise BundleError(f"ERA5 NetCDF contains non-finite unmasked values: {name}")
            values[name] = array
            metadata[name] = _netcdf_metadata(variable)
        if group == "land-sea-mask":
            land = values["lsm"]
            compressed = land.compressed()  # type: ignore[union-attr]
            if compressed.size != 81 or bool(((compressed < 0) | (compressed > 1)).any()):
                raise BundleError(f"ERA5 land-sea mask differs: {region_id}")
        return {
            "auxiliaries": {
                "expver": {"dimensions": list(expver.dimensions), "value": "0001"},
                "number": {"dimensions": [], "units": "1", "value": 0},
            },
            "calendar": calendar,
            "coordinate_order": [time_name, "latitude", "longitude"],
            "latitude": tuple(float(value) for value in latitude),
            "longitude": tuple(float(value) for value in longitude),
            "metadata": metadata,
            "time": observed_times,
            "time_name": time_name,
            "values": values,
        }


def coordinate_token(latitude: float, longitude: float) -> str:
    """Encode coordinates as signed ten-thousandth-degree integer tokens."""

    lat = Decimal(str(latitude)) * 10000
    lon = Decimal(str(longitude)) * 10000
    if lat != lat.to_integral_value() or lon != lon.to_integral_value():
        raise BundleError("ERA5 coordinate is not representable at 0.0001 degree")
    lat_int = int(lat)
    lon_int = int(lon)
    return f"{'n' if lat_int >= 0 else 's'}{abs(lat_int):06d}-{'e' if lon_int >= 0 else 'w'}{abs(lon_int):07d}"


def derived_relative_humidity(air_temperature_c: float, dew_point_c: float) -> float:
    if not math.isfinite(air_temperature_c) or not math.isfinite(dew_point_c):
        raise RowRejection("non-finite-source-value")
    if dew_point_c > air_temperature_c:
        raise RowRejection("dew-point-exceeds-air-temperature")
    numerator = math.exp(17.67 * dew_point_c / (dew_point_c + 243.5))
    denominator = math.exp(17.67 * air_temperature_c / (air_temperature_c + 243.5))
    result = 100 * numerator / denominator
    if not math.isfinite(result) or result < -1e-9 or result > 100 + 1e-9:
        raise RowRejection("invalid-relative-humidity")
    return min(max(result, 0.0), 100.0)


def normalize_radiation(
    raw_ghi_w_m2: float,
    raw_direct_w_m2: float,
    *,
    tolerance_w_m2: float = 0.001,
    low_ghi_w_m2: float = 1.0,
) -> RadiationResult:
    if not math.isfinite(raw_ghi_w_m2) or not math.isfinite(raw_direct_w_m2):
        raise RowRejection("non-finite-source-value")
    if raw_ghi_w_m2 < -tolerance_w_m2:
        raise RowRejection("negative-ghi")
    if raw_direct_w_m2 < -tolerance_w_m2:
        raise RowRejection("negative-direct-radiation")
    flags: list[str] = []
    ghi = raw_ghi_w_m2
    direct = raw_direct_w_m2
    if ghi < 0:
        ghi = 0.0
        flags.append("negative-ghi-numerical-zero")
    if direct < 0:
        direct = 0.0
        flags.append("negative-direct-numerical-zero")
    if direct - ghi > tolerance_w_m2:
        raise RowRejection("direct-radiation-exceeds-ghi")
    if direct > ghi:
        direct = ghi
        flags.append("direct-closure-numerical-adjustment")
    if ghi <= low_ghi_w_m2:
        direct = 0.0
        diffuse = ghi
        fraction = 0.0
        flags.append("low-ghi-zero-direct")
    else:
        diffuse = ghi - direct
        fraction = direct / ghi
    status = "unchanged" if not flags else flags[0] if len(flags) == 1 else "combined-adjustment"
    return RadiationResult(ghi, direct, diffuse, fraction, status)


def _value(array: object, index: tuple[int, int, int]) -> float:
    try:
        item = array[index]  # type: ignore[index]
        if bool(getattr(item, "mask", False)):
            raise RowRejection("missing-source-value")
        value = float(item)
    except RowRejection:
        raise
    except (IndexError, TypeError, ValueError) as error:
        raise RowRejection("missing-source-value") from error
    if not math.isfinite(value):
        raise RowRejection("non-finite-source-value")
    return value


def _fixed(value: float, digits: int) -> str:
    if not math.isfinite(value):
        raise BundleError("cannot serialize non-finite ERA5 value")
    quantum = Decimal(1).scaleb(-digits)
    result = Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_EVEN)
    if result == 0:
        result = abs(result)
    return format(result, f".{digits}f")


def _csv_bytes(header: tuple[str, ...], rows: list[tuple[str, ...]]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    try:
        return stream.getvalue().encode("ascii")
    except UnicodeEncodeError as error:
        raise BundleError("ERA5 canonical CSV must be ASCII") from error


def _source_revision() -> str:
    override = os.environ.get("HSB_SOURCE_REVISION")
    if override:
        return override
    return (
        f"heatstressbench-{importlib.metadata.version('heatstressbench')}:"
        f"era5.py:{sha256_file(Path(__file__))}"
    )


def _artifact(path: Path, role: str) -> dict[str, str]:
    return {"path": path.name, "role": role, "sha256": sha256_file(path)}


def build_era5_bundle(
    source: Path,
    profile_path: Path,
    output: Path,
    *,
    creation_revision: str | None = None,
) -> Era5BundleSummary:
    """Build one deterministic, atomic, offline-verifiable ERA5 dataset bundle."""

    from heatstressbench.app.data.era5.bundle import build_era5_bundle as build

    return build(
        source,
        profile_path,
        output,
        creation_revision=creation_revision,
    )


def verify_era5_bundle(root: Path) -> DatasetBundle:
    """Verify generic format identity and all ERA5-domain invariants offline."""

    from heatstressbench.app.data.era5.bundle import verify_era5_bundle as verify

    return verify(root)
