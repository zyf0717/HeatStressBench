"""Strict ERA5 pilot acquisition, normalization, and bundle verification."""

from __future__ import annotations

import csv
import hashlib
import importlib.metadata
import io
import json
import math
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path
from typing import Protocol

from heatstressbench.app.data.bundle import DatasetBundle, verify_dataset_bundle
from heatstressbench.errors import BundleError, VerificationError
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
    "vector_land_class",
    "land_mask_agreement",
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
    "vector_land",
    "land_mask_agreement",
)
SELECTION_HEADER = (
    "region_id",
    "grid_cell_id",
    "land_fraction",
    "selection_status",
    "selection_reason",
)
COASTLINE_HEADER = (
    "region_id",
    "grid_cell_id",
    "vector_land_class",
    "land_mask_agreement",
    "land_geometry_source",
    "minor_islands_geometry_source",
    "coastline_geometry_source",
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
VECTOR_LAND_CLASSES = {"land", "water"}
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
        "vector_qc": {
            "natural_earth_scale": "1:10m",
            "primary_filter": False,
        },
        "year": "2025",
    }


def load_source_profile(path: Path) -> Era5Profile:
    """Load the recorded pilot profile as closed canonical JSON."""

    try:
        content = path.read_bytes()
        record = json.loads(content)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError(f"ERA5 source profile is malformed: {path}") from error
    if not isinstance(record, dict) or content != canonical_json_bytes(record):
        raise BundleError("ERA5 source profile must be canonical ASCII JSON")
    if record != _expected_profile():
        raise BundleError("ERA5 source profile differs from the recorded pilot")
    return Era5Profile(path.resolve(), record, sha256_hex(content))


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


def _utc_text(value: datetime | None = None) -> str:
    instant = value or datetime.now(UTC).replace(microsecond=0)
    if instant.tzinfo is None or instant.utcoffset() != timedelta(0) or instant.microsecond:
        raise BundleError("ERA5 timestamp must be a whole-second UTC instant")
    return instant.strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_retriever() -> _Retriever:
    try:
        from ecmwf.datastores import Client
    except ImportError as error:
        raise BundleError("ERA5 acquisition requires the 'era5' optional dependency") from error
    client = Client(maximum_tries=1, progress=False)

    def retrieve(dataset: str, request: dict[str, object], target: Path) -> object:
        remote = client.submit(dataset, request)
        remote.download(str(target))
        return remote

    return retrieve


def _transient(error: BaseException) -> bool:
    status = getattr(error, "status_code", None) or getattr(error, "code", None)
    return isinstance(error, (ConnectionError, TimeoutError, OSError)) or status in {
        429,
        500,
        502,
        503,
        504,
    }


def _job_identifier(result: object) -> str | None:
    for attribute in ("request_id", "job_id", "id"):
        value = getattr(result, attribute, None)
        if (
            isinstance(value, str)
            and value
            and not any(token in value.lower() for token in ("key", "token"))
        ):
            return value
    return None


def acquire_era5(
    profile_path: Path,
    output: Path,
    *,
    retriever: _Retriever | None = None,
    clock: Callable[[], datetime] | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> Era5AcquisitionSummary:
    """Atomically acquire all nine pilot responses with bounded retries."""

    profile = load_source_profile(profile_path)
    output = output.expanduser().resolve()
    if output.exists() or output.is_symlink():
        raise BundleError(f"ERA5 acquisition output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    raw = temporary / "raw"
    raw.mkdir()
    now = clock or (lambda: datetime.now(UTC).replace(microsecond=0))
    retrieve = retriever or _default_retriever()
    started = _utc_text(now())
    artifacts: list[dict[str, object]] = []
    try:
        requests_payload = request_record(profile)
        requests_bytes = _request_bytes(requests_payload)
        (temporary / "requests.json").write_bytes(requests_bytes)
        for specification in era5_requests(profile):
            target = raw / specification.filename
            result: object | None = None
            retries = 0
            for attempt, delay in enumerate((0, 1, 2, 4), start=1):
                if delay:
                    sleeper(delay)
                try:
                    result = retrieve(DATASET_ID, specification.payload, target)
                    break
                except Exception as error:
                    if attempt == 4 or not _transient(error):
                        raise BundleError(
                            f"ERA5 request failed: {specification.region_id}/{specification.group_id}"
                        ) from error
                    retries += 1
            if not target.is_file() or target.is_symlink() or target.stat().st_size == 0:
                raise BundleError(
                    f"ERA5 request returned no regular file: {specification.region_id}/"
                    f"{specification.group_id}"
                )
            artifacts.append(
                {
                    "bytes": target.stat().st_size,
                    "filename": f"raw/{specification.filename}",
                    "group_id": specification.group_id,
                    "job_id": _job_identifier(result),
                    "region_id": specification.region_id,
                    "request_sha256": specification.sha256,
                    "retry_count": retries,
                    "sha256": sha256_file(target),
                    "status": "complete",
                }
            )
        acquisition = {
            "artifacts": artifacts,
            "completed_at_utc": _utc_text(now()),
            "dataset": DATASET_ID,
            "format_version": 1,
            "profile_id": PROFILE_ID,
            "profile_sha256": profile.sha256,
            "request_count": len(artifacts),
            "requests_sha256": sha256_hex(requests_bytes),
            "retrieval_client": {
                "name": RETRIEVAL_CLIENT,
                "version": importlib.metadata.version(RETRIEVAL_CLIENT),
            },
            "source": {
                "citation": "ERA5 hourly data on single levels from 1940 to present",
                "doi": "10.24381/cds.adbb2d47",
            },
            "started_at_utc": started,
        }
        acquisition_bytes = canonical_json_bytes(acquisition)
        (temporary / "acquisition.json").write_bytes(acquisition_bytes)
        temporary.replace(output)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return Era5AcquisitionSummary(
        output,
        PROFILE_ID,
        len(artifacts),
        sha256_hex(acquisition_bytes),
    )


def _load_canonical_record(path: Path, description: str) -> tuple[dict[str, object], bytes]:
    try:
        content = path.read_bytes()
        record = json.loads(content)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError(f"{description} is malformed: {path}") from error
    if not isinstance(record, dict) or content != canonical_json_bytes(record):
        raise BundleError(f"{description} is not canonical JSON: {path}")
    return record, content


def _load_request_record(path: Path) -> tuple[dict[str, object], bytes]:
    try:
        content = path.read_bytes()
        record = json.loads(content)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError(f"ERA5 request record is malformed: {path}") from error
    if not isinstance(record, dict) or content != _request_bytes(record):
        raise BundleError(f"ERA5 request record is not canonical JSON: {path}")
    return record, content


def verify_acquisition(root: Path, profile: Era5Profile) -> tuple[dict[str, object], bytes]:
    root = root.resolve()
    requests_data, requests_bytes = _load_request_record(root / "requests.json")
    acquisition, acquisition_bytes = _load_canonical_record(
        root / "acquisition.json", "ERA5 acquisition record"
    )
    expected_requests = request_record(profile)
    recorded_profile_sha256 = requests_data.get("profile_sha256")
    requests_without_profile = dict(requests_data)
    expected_without_profile = dict(expected_requests)
    requests_without_profile.pop("profile_sha256", None)
    expected_without_profile.pop("profile_sha256", None)
    if (
        not isinstance(recorded_profile_sha256, str)
        or len(recorded_profile_sha256) != 64
        or requests_without_profile != expected_without_profile
    ):
        raise BundleError("ERA5 acquisition requests differ from the source profile")
    required = {
        "artifacts",
        "completed_at_utc",
        "dataset",
        "format_version",
        "profile_id",
        "profile_sha256",
        "request_count",
        "requests_sha256",
        "retrieval_client",
        "source",
        "started_at_utc",
    }
    if set(acquisition) != required or any(
        (
            acquisition.get("format_version") != 1,
            acquisition.get("dataset") != DATASET_ID,
            acquisition.get("profile_id") != PROFILE_ID,
            acquisition.get("profile_sha256") != recorded_profile_sha256,
            acquisition.get("request_count") != 9,
            acquisition.get("requests_sha256") != sha256_hex(requests_bytes),
        )
    ):
        raise BundleError("ERA5 acquisition identity differs")
    retrieval_client = acquisition.get("retrieval_client")
    if (
        not isinstance(retrieval_client, dict)
        or set(retrieval_client) != {"name", "version"}
        or retrieval_client.get("name") != RETRIEVAL_CLIENT
        or not isinstance(retrieval_client.get("version"), str)
        or not retrieval_client["version"]
    ):
        raise BundleError("ERA5 retrieval client identity differs")
    artifacts = acquisition.get("artifacts")
    expected = era5_requests(profile)
    if not isinstance(artifacts, list) or len(artifacts) != len(expected):
        raise BundleError("ERA5 acquisition artifact count differs")
    declared: set[Path] = set()
    for record, request in zip(artifacts, expected, strict=True):
        if not isinstance(record, dict):
            raise BundleError("ERA5 acquisition artifact record is malformed")
        path = (root / str(record.get("filename"))).resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise BundleError("ERA5 acquisition path escapes its root") from error
        if (
            record.get("filename") != f"raw/{request.filename}"
            or record.get("region_id") != request.region_id
            or record.get("group_id") != request.group_id
            or record.get("request_sha256") != request.sha256
            or record.get("status") != "complete"
            or not isinstance(record.get("retry_count"), int)
            or not path.is_file()
            or path.is_symlink()
            or record.get("bytes") != path.stat().st_size
            or record.get("sha256") != sha256_file(path)
        ):
            raise BundleError(f"ERA5 raw artifact differs: {request.filename}")
        declared.add(path)
    actual = {path.resolve() for path in (root / "raw").iterdir() if path.is_file()}
    if actual != declared:
        raise BundleError("ERA5 raw artifact inventory differs")
    return acquisition, acquisition_bytes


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


def land_mask_agreement(era5_land: bool, vector_land: bool) -> str:
    if era5_land and vector_land:
        return "both-land"
    if era5_land:
        return "era5-only-land"
    if vector_land:
        return "vector-only-land"
    return "both-water"


def _shapefile_inventory(path: Path) -> list[dict[str, object]]:
    inventory: list[dict[str, object]] = []
    for suffix in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
        item = path.with_suffix(suffix)
        if item.is_file():
            inventory.append(
                {
                    "bytes": item.stat().st_size,
                    "name": item.name,
                    "sha256": sha256_file(item),
                }
            )
    if {
        item["name"] for item in inventory if str(item["name"]).endswith((".shp", ".shx", ".dbf"))
    } != {path.with_suffix(suffix).name for suffix in (".shp", ".shx", ".dbf")}:
        raise BundleError(f"Natural Earth shapefile sidecars are incomplete: {path}")
    return inventory


def _vector_classifier(land_path: Path, minor_path: Path) -> Callable[[float, float], bool]:
    try:
        import shapefile
        from shapely.geometry import Point, shape
        from shapely.ops import unary_union
        from shapely.prepared import prep
    except ImportError as error:
        raise BundleError("Natural Earth QC requires the 'era5' optional dependency") from error

    def polygons(path: Path) -> list[object]:
        try:
            reader = shapefile.Reader(str(path))
            records = [shape(item.__geo_interface__) for item in reader.shapes()]
            reader.close()
        except Exception as error:
            raise BundleError(f"Natural Earth shapefile is malformed: {path}") from error
        if not records:
            raise BundleError(f"Natural Earth shapefile is empty: {path}")
        return records

    combined = prep(unary_union([*polygons(land_path), *polygons(minor_path)]))
    return lambda latitude, longitude: bool(combined.covers(Point(longitude, latitude)))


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


def _rights_record(path: Path) -> tuple[dict[str, object], bytes]:
    record, content = _load_canonical_record(path, "ERA5 rights record")
    if record.get("format_version") != 1:
        raise BundleError("ERA5 source notes format differs")
    return record, content


def _artifact(path: Path, role: str) -> dict[str, str]:
    return {"path": path.name, "role": role, "sha256": sha256_file(path)}


def build_era5_bundle(
    source: Path,
    profile_path: Path,
    rights_path: Path,
    land_shapefile: Path,
    minor_islands_shapefile: Path,
    coastline_shapefile: Path,
    output: Path,
    *,
    creation_revision: str | None = None,
) -> Era5BundleSummary:
    """Build one deterministic, atomic, offline-verifiable ERA5 dataset bundle."""

    profile = load_source_profile(profile_path)
    acquisition, acquisition_bytes = verify_acquisition(source, profile)
    rights, rights_bytes = _rights_record(rights_path)
    vector_paths = {
        "land": land_shapefile.resolve(),
        "minor_islands": minor_islands_shapefile.resolve(),
        "coastline": coastline_shapefile.resolve(),
    }
    vector_inventory = {name: _shapefile_inventory(path) for name, path in vector_paths.items()}
    recorded_vectors = rights.get("vector_files")
    if recorded_vectors is not None and recorded_vectors != vector_inventory:
        raise BundleError("Natural Earth file identities differ from source notes")
    classify_vector = _vector_classifier(vector_paths["land"], vector_paths["minor_islands"])
    output = output.resolve()
    if output.exists() or output.is_symlink():
        raise BundleError(f"ERA5 bundle output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    observed: dict[str, object] = {}
    datasets: dict[str, dict[str, dict[str, object]]] = {}
    try:
        for region_id, area in REGIONS:
            groups: dict[str, dict[str, object]] = {}
            for group in GROUPS:
                path = source / "raw" / f"{region_id}-{group}.nc"
                groups[group] = _read_netcdf(path, region_id, area, group)
            if any(
                groups[group]["latitude"] != groups[GROUPS[0]]["latitude"]
                or groups[group]["longitude"] != groups[GROUPS[0]]["longitude"]
                for group in GROUPS[1:]
            ):
                raise BundleError(f"ERA5 coordinate arrays differ across groups: {region_id}")
            datasets[region_id] = groups
            observed[region_id] = {
                group: {
                    "auxiliaries": groups[group]["auxiliaries"],
                    "calendar": groups[group]["calendar"],
                    "coordinate_order": groups[group]["coordinate_order"],
                    "time_name": groups[group]["time_name"],
                    "variables": groups[group]["metadata"],
                }
                for group in GROUPS
            }

        grid_rows: list[tuple[str, ...]] = []
        selection_rows: list[tuple[str, ...]] = []
        coastline_rows: list[tuple[str, ...]] = []
        data_rows: list[tuple[str, ...]] = []
        rejection_rows: list[tuple[str, ...]] = []
        included_by_region: dict[str, int] = {}
        excluded_by_region: dict[str, int] = {}
        normalization_counts = {status: 0 for status in sorted(RADIATION_STATUSES)}
        rejection_counts = {reason: 0 for reason in sorted(REJECTION_CODES)}
        for region_id, _area in REGIONS:
            groups = datasets[region_id]
            latitude = groups["instantaneous"]["latitude"]
            longitude = groups["instantaneous"]["longitude"]
            lsm = groups["land-sea-mask"]["values"]["lsm"]  # type: ignore[index]
            included = 0
            excluded = 0
            for lat_index, lat in enumerate(latitude):  # type: ignore[union-attr]
                for lon_index, lon in enumerate(longitude):  # type: ignore[union-attr]
                    land_fraction = _value(lsm, (0, lat_index, lon_index))
                    if not 0 <= land_fraction <= 1:
                        raise BundleError(f"ERA5 land fraction differs: {region_id}")
                    era5_land = land_fraction > 0.5
                    vector_land = classify_vector(float(lat), float(lon))
                    agreement = land_mask_agreement(era5_land, vector_land)
                    token = coordinate_token(float(lat), float(lon))
                    grid_cell_id = f"{region_id}-{token}"
                    fraction_text = _fixed(land_fraction, 6)
                    grid_rows.append(
                        (
                            region_id,
                            grid_cell_id,
                            _fixed(float(lat), 4),
                            _fixed(float(lon), 4),
                            fraction_text,
                            "true" if era5_land else "false",
                            "true" if vector_land else "false",
                            agreement,
                        )
                    )
                    selection_rows.append(
                        (
                            region_id,
                            grid_cell_id,
                            fraction_text,
                            "included" if era5_land else "excluded",
                            "era5-land-mask-gt-0.5" if era5_land else "era5-land-mask-le-0.5",
                        )
                    )
                    coastline_rows.append(
                        (
                            region_id,
                            grid_cell_id,
                            "land" if vector_land else "water",
                            agreement,
                            "natural-earth-10m-land",
                            "natural-earth-10m-minor-islands",
                            "natural-earth-10m-coastline",
                        )
                    )
                    if not era5_land:
                        excluded += 1
                        continue
                    included += 1
                    instantaneous = groups["instantaneous"]["values"]
                    accumulated = groups["accumulated"]["values"]
                    for time_index, end_text in enumerate(groups["instantaneous"]["time"]):  # type: ignore[union-attr]
                        end = datetime.strptime(str(end_text), "%Y-%m-%dT%H:%M:%SZ").replace(
                            tzinfo=UTC
                        )
                        row_id = f"era5-{region_id}-{token}-{end:%Y%m%d%H}"
                        try:
                            t2m = _value(instantaneous["t2m"], (time_index, lat_index, lon_index))  # type: ignore[index]
                            d2m = _value(instantaneous["d2m"], (time_index, lat_index, lon_index))  # type: ignore[index]
                            u10 = _value(instantaneous["u10"], (time_index, lat_index, lon_index))  # type: ignore[index]
                            v10 = _value(instantaneous["v10"], (time_index, lat_index, lon_index))  # type: ignore[index]
                            sp = _value(instantaneous["sp"], (time_index, lat_index, lon_index))  # type: ignore[index]
                            ssrd = _value(accumulated["ssrd"], (time_index, lat_index, lon_index))  # type: ignore[index]
                            fdir = _value(accumulated["fdir"], (time_index, lat_index, lon_index))  # type: ignore[index]
                            air = t2m - 273.15
                            dew = d2m - 273.15
                            rh = derived_relative_humidity(air, dew)
                            wind = math.hypot(u10, v10)
                            if not math.isfinite(wind) or wind < 0:
                                raise RowRejection("invalid-wind-speed")
                            pressure = sp / 100
                            if not math.isfinite(pressure) or pressure <= 0:
                                raise RowRejection("nonpositive-pressure")
                            radiation = normalize_radiation(ssrd / 3600, fdir / 3600)
                        except RowRejection as error:
                            rejection_counts[error.reason_code] += 1
                            rejection_rows.append(
                                (row_id, region_id, grid_cell_id, str(end_text), error.reason_code)
                            )
                            continue
                        normalization_counts[radiation.status] += 1
                        ghi_text = _fixed(radiation.ghi_w_m2, 9)
                        direct_text = _fixed(radiation.direct_horizontal_w_m2, 9)
                        diffuse_text = format(Decimal(ghi_text) - Decimal(direct_text), ".9f")
                        fraction_text_radiation = (
                            "0.000000000"
                            if Decimal(ghi_text) <= 1
                            else format(
                                (Decimal(direct_text) / Decimal(ghi_text)).quantize(
                                    Decimal("0.000000001"), rounding=ROUND_HALF_EVEN
                                ),
                                ".9f",
                            )
                        )
                        data_rows.append(
                            (
                                row_id,
                                region_id,
                                grid_cell_id,
                                (end - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                (end - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                _fixed(float(lon), 4),
                                _fixed(float(lat), 4),
                                fraction_text,
                                "land" if vector_land else "water",
                                agreement,
                                _fixed(air, 6),
                                _fixed(dew, 6),
                                _fixed(rh, 6),
                                _fixed(u10, 6),
                                _fixed(v10, 6),
                                _fixed(wind, 6),
                                _fixed(pressure, 6),
                                _fixed(ssrd, 6),
                                _fixed(fdir, 6),
                                _fixed(ssrd / 3600, 9),
                                _fixed(fdir / 3600, 9),
                                ghi_text,
                                direct_text,
                                diffuse_text,
                                fraction_text_radiation,
                                radiation.status,
                            )
                        )
            included_by_region[region_id] = included
            excluded_by_region[region_id] = excluded
        data_rows.sort(key=lambda row: row[0])
        rejection_rows.sort(key=lambda row: row[0])
        grid_rows.sort(key=lambda row: (row[0], row[1]))
        selection_rows.sort(key=lambda row: (row[0], row[1]))
        coastline_rows.sort(key=lambda row: (row[0], row[1]))
        if not data_rows:
            raise BundleError("ERA5 pilot produced no accepted rows")

        artifact_paths: dict[str, Path] = {}
        for role, filename, header, rows in (
            ("data", "data.csv", DATA_HEADER, data_rows),
            ("grid", "grid.csv", GRID_HEADER, grid_rows),
            ("selection", "selection.csv", SELECTION_HEADER, selection_rows),
            ("coastline-qc", "coastline-qc.csv", COASTLINE_HEADER, coastline_rows),
        ):
            path = temporary / filename
            path.write_bytes(_csv_bytes(header, rows))
            artifact_paths[role] = path
        data_lines = (temporary / "data.csv").read_bytes().splitlines(keepends=True)[1:]
        digest_rows = [
            (row[0], hashlib.sha256(line).hexdigest())
            for row, line in zip(data_rows, data_lines, strict=True)
        ]
        row_digest_path = temporary / "row-digests.csv"
        row_digest_path.write_bytes(_csv_bytes(ROW_DIGEST_HEADER, digest_rows))
        artifact_paths["row-digests"] = row_digest_path
        if rejection_rows:
            rejection_path = temporary / "rejections.csv"
            rejection_path.write_bytes(_csv_bytes(REJECTION_HEADER, rejection_rows))
            artifact_paths["rejections"] = rejection_path

        revision = creation_revision or _source_revision()
        transformation = {
            "counts": {
                "accepted_rows": len(data_rows),
                "candidate_grid_cells": 243,
                "candidate_hourly_rows": 40824,
                "excluded_grid_cells": sum(excluded_by_region.values()),
                "included_grid_cells": sum(included_by_region.values()),
                "rejected_rows": len(rejection_rows),
            },
            "creation_tool_source_revision": revision,
            "decimal_serialization": "fixed-half-even-no-negative-zero-lf-v1",
            "format_version": 1,
            "importer_id": IMPORTER_ID,
            "land_selection": "land_sea_mask > 0.5",
            "netcdf_observed": observed,
            "normalization_counts": normalization_counts,
            "policies": {
                "coordinate_token": "signed-ten-thousandth-degree-v1",
                "radiation": "era5-hourly-energy-closure-v1",
                "relative_humidity": "magnus-17.67-243.5-v1",
                "row_order": "lexicographic-row-id-v1",
                "time": "validity-end-preceding-hour-midpoint-v1",
                "vector_qc": "natural-earth-covers-point-secondary-only-v1",
                "wind": "hypot-u10-v10-v1",
            },
            "rejection_counts": rejection_counts,
            "regions": {
                region: {
                    "excluded_grid_cells": excluded_by_region[region],
                    "included_grid_cells": included_by_region[region],
                }
                for region, _area in REGIONS
            },
            "source_to_canonical": {
                source_name: NETCDF_NAMES[source_name]
                for group in GROUPS
                for source_name in VARIABLES[group]
            },
            "units": {
                "air_temperature_c": "degC",
                "pressure_hpa": "hPa",
                "radiation": "W m-2 hourly mean",
                "source_radiation": "J m-2 accumulated over preceding hour",
                "wind": "m s-1",
            },
            "vector_inventory": vector_inventory,
        }
        transformation_path = temporary / "transformation.json"
        transformation_path.write_bytes(canonical_json_bytes(transformation))
        artifact_paths["transformation"] = transformation_path
        provenance = {
            "acquisition_manifest_sha256": sha256_hex(acquisition_bytes),
            "accessed_at_utc": acquisition["completed_at_utc"],
            "classification": "model-derived",
            "dataset": DATASET_ID,
            "doi": "10.24381/cds.adbb2d47",
            "format_version": 1,
            "natural_earth": {
                "primary_filter": False,
                "vector_inventory": vector_inventory,
            },
            "profile_id": PROFILE_ID,
            "profile_sha256": profile.sha256,
            "raw_artifacts": acquisition["artifacts"],
            "retrieval_client": acquisition["retrieval_client"],
            "rights_sha256": sha256_hex(rights_bytes),
        }
        provenance_path = temporary / "provenance.json"
        provenance_path.write_bytes(canonical_json_bytes(provenance))
        artifact_paths["provenance"] = provenance_path
        identity = {
            "acquisition_sha256": sha256_hex(acquisition_bytes),
            "profile_sha256": profile.sha256,
            "raw_artifacts": [record["sha256"] for record in acquisition["artifacts"]],  # type: ignore[index]
            "rights_sha256": sha256_hex(rights_bytes),
            "source_revision": revision,
            "transformation_sha256": sha256_file(transformation_path),
            "vector_inventory": vector_inventory,
        }
        bundle_id = f"sha256:{sha256_hex(canonical_json_bytes(identity))}"
        artifacts = [_artifact(path, role) for role, path in sorted(artifact_paths.items())]
        manifest = {
            "artifacts": artifacts,
            "bundle_id": bundle_id,
            "classification": "model-derived",
            "counts": {"accepted_rows": len(data_rows), "rejected_rows": len(rejection_rows)},
            "format_version": 1,
            "immutable_inputs": identity,
            "schema_id": SCHEMA_ID,
            "source": {
                "dataset": DATASET_ID,
                "profile_id": PROFILE_ID,
                "profile_sha256": profile.sha256,
            },
            "transformation": {"id": IMPORTER_ID, "sha256": sha256_file(transformation_path)},
        }
        manifest_path = temporary / "manifest.json"
        manifest_path.write_bytes(canonical_json_bytes(manifest))
        verify_era5_bundle(temporary)
        temporary.replace(output)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return Era5BundleSummary(
        output,
        bundle_id,
        len(data_rows),
        len(rejection_rows),
        sha256_file(output / "data.csv"),
        sha256_file(output / "manifest.json"),
    )


def _read_csv(path: Path, header: tuple[str, ...]) -> tuple[list[dict[str, str]], list[bytes]]:
    content = path.read_bytes()
    if b"\r" in content or not content.endswith(b"\n"):
        raise VerificationError(f"ERA5 CSV is not canonical LF text: {path.name}")
    try:
        with io.StringIO(content.decode("ascii"), newline="") as stream:
            reader = csv.DictReader(stream)
            if tuple(reader.fieldnames or ()) != header:
                raise VerificationError(f"ERA5 CSV header differs: {path.name}")
            rows = list(reader)
    except (UnicodeDecodeError, csv.Error) as error:
        raise VerificationError(f"ERA5 CSV is malformed: {path.name}") from error
    return rows, content.splitlines(keepends=True)[1:]


def _decimal_text(value: str, field: str) -> Decimal:
    try:
        result = Decimal(value)
    except InvalidOperation as error:
        raise VerificationError(f"ERA5 {field} is not decimal") from error
    if not result.is_finite():
        raise VerificationError(f"ERA5 {field} is not finite")
    return result


def verify_era5_bundle(root: Path) -> DatasetBundle:
    """Verify generic format identity and all ERA5-domain invariants offline."""

    bundle = verify_dataset_bundle(root)
    if bundle.schema_id != SCHEMA_ID or bundle.classification != "model-derived":
        raise VerificationError("ERA5 dataset bundle identity differs")
    required = {
        "data",
        "grid",
        "selection",
        "coastline-qc",
        "row-digests",
        "provenance",
        "transformation",
    }
    allowed = {*required, "rejections"}
    if not required <= set(bundle.artifacts) or not set(bundle.artifacts) <= allowed:
        raise VerificationError("ERA5 dataset artifact roles differ")
    grid, _ = _read_csv(bundle.artifacts["grid"], GRID_HEADER)
    selection, _ = _read_csv(bundle.artifacts["selection"], SELECTION_HEADER)
    coastline, _ = _read_csv(bundle.artifacts["coastline-qc"], COASTLINE_HEADER)
    data, data_lines = _read_csv(bundle.artifacts["data"], DATA_HEADER)
    digests, _ = _read_csv(bundle.artifacts["row-digests"], ROW_DIGEST_HEADER)
    rejections: list[dict[str, str]] = []
    if "rejections" in bundle.artifacts:
        rejections, _ = _read_csv(bundle.artifacts["rejections"], REJECTION_HEADER)
    if len(grid) != 243 or len(selection) != 243 or len(coastline) != 243:
        raise VerificationError("ERA5 grid ledger coverage differs")
    grid_ids = [row["grid_cell_id"] for row in grid]
    grid_by_id = {row["grid_cell_id"]: row for row in grid}
    grid_order = [(row["region_id"], row["grid_cell_id"]) for row in grid]
    if len(set(grid_ids)) != 243 or grid_order != sorted(grid_order):
        raise VerificationError("ERA5 grid identities are duplicated or reordered")
    selection_by_id = {row["grid_cell_id"]: row for row in selection}
    coastline_by_id = {row["grid_cell_id"]: row for row in coastline}
    if set(selection_by_id) != set(grid_ids) or set(coastline_by_id) != set(grid_ids):
        raise VerificationError("ERA5 selection coverage differs")
    included: set[str] = set()
    for row in grid:
        fraction = _decimal_text(row["land_fraction"], "land fraction")
        expected_land = fraction > Decimal("0.5")
        if not Decimal(0) <= fraction <= Decimal(1):
            raise VerificationError("ERA5 land fraction is outside [0,1]")
        if row["era5_land"] != ("true" if expected_land else "false"):
            raise VerificationError("ERA5 land mask classification differs")
        if row["land_mask_agreement"] not in {
            "both-land",
            "era5-only-land",
            "vector-only-land",
            "both-water",
        }:
            raise VerificationError("ERA5 vector QC class differs")
        vector_class = "land" if row["vector_land"] == "true" else "water"
        coastline_row = coastline_by_id[row["grid_cell_id"]]
        if (
            row["vector_land"] not in {"true", "false"}
            or coastline_row["vector_land_class"] != vector_class
            or coastline_row["land_mask_agreement"] != row["land_mask_agreement"]
        ):
            raise VerificationError("ERA5 vector QC ledger differs")
        selected = selection_by_id[row["grid_cell_id"]]
        expected_status = "included" if expected_land else "excluded"
        expected_reason = "era5-land-mask-gt-0.5" if expected_land else "era5-land-mask-le-0.5"
        if (
            selected["selection_status"] != expected_status
            or selected["selection_reason"] != expected_reason
        ):
            raise VerificationError("ERA5 selection rule differs")
        if expected_land:
            included.add(row["grid_cell_id"])
    row_ids = [row["row_id"] for row in data]
    if row_ids != sorted(row_ids) or len(set(row_ids)) != len(row_ids):
        raise VerificationError("ERA5 data row order or identity differs")
    if len(data) != bundle.accepted_rows or len(rejections) != bundle.rejected_rows:
        raise VerificationError("ERA5 accepted/rejected counts differ")
    expected_digests = [
        (row["row_id"], hashlib.sha256(line).hexdigest())
        for row, line in zip(data, data_lines, strict=True)
    ]
    if [(row["row_id"], row["sha256"]) for row in digests] != expected_digests:
        raise VerificationError("ERA5 row digests differ")
    source_keys: set[tuple[str, str, str]] = set()
    accepted_by_grid: dict[str, int] = {item: 0 for item in included}
    rejected_by_grid: dict[str, int] = {item: 0 for item in included}
    for row in data:
        if row["grid_cell_id"] not in included:
            raise VerificationError("ERA5 accepted row belongs to an excluded grid cell")
        grid_row = grid_by_id[row["grid_cell_id"]]
        expected_vector_class = "land" if grid_row["vector_land"] == "true" else "water"
        if (
            row["vector_land_class"] != expected_vector_class
            or row["land_mask_agreement"] != grid_row["land_mask_agreement"]
        ):
            raise VerificationError("ERA5 accepted row vector QC differs")
        try:
            start = datetime.strptime(row["interval_start_utc"], "%Y-%m-%dT%H:%M:%SZ")
            end = datetime.strptime(row["interval_end_utc"], "%Y-%m-%dT%H:%M:%SZ")
            midpoint = datetime.strptime(row["solar_geometry_time_utc"], "%Y-%m-%dT%H:%M:%SZ")
        except ValueError as error:
            raise VerificationError("ERA5 accepted row time is malformed") from error
        if end - start != timedelta(hours=1) or midpoint - start != timedelta(minutes=30):
            raise VerificationError("ERA5 accepted row time relationship differs")
        key = (row["region_id"], row["grid_cell_id"], row["interval_end_utc"])
        if key in source_keys:
            raise VerificationError("ERA5 region/grid/time identity is duplicated")
        source_keys.add(key)
        values = {
            field: _decimal_text(row[field], field)
            for field in DATA_HEADER[6:26]
            if field not in {"vector_land_class", "land_mask_agreement"}
        }
        if values["dew_point_c"] > values["air_temperature_c"] or values["pressure_hpa"] <= 0:
            raise VerificationError("ERA5 physical domain differs")
        if not Decimal(0) <= values["derived_relative_humidity_pct"] <= Decimal(100):
            raise VerificationError("ERA5 relative humidity domain differs")
        if values["ghi_w_m2"] < 0 or values["direct_horizontal_w_m2"] < 0:
            raise VerificationError("ERA5 normalized radiation is negative")
        if values["normalized_dhi_w_m2"] != values["ghi_w_m2"] - values["direct_horizontal_w_m2"]:
            raise VerificationError("ERA5 radiation closure differs")
        expected_fraction = (
            Decimal(0)
            if values["ghi_w_m2"] <= 1
            else values["direct_horizontal_w_m2"] / values["ghi_w_m2"]
        )
        if abs(values["direct_fraction"] - expected_fraction) > Decimal("0.000000002"):
            raise VerificationError("ERA5 direct fraction differs")
        if row["radiation_normalization_status"] not in RADIATION_STATUSES:
            raise VerificationError("ERA5 radiation normalization status differs")
        accepted_by_grid[row["grid_cell_id"]] += 1
    for row in rejections:
        if row["grid_cell_id"] not in included or row["reason_code"] not in REJECTION_CODES:
            raise VerificationError("ERA5 rejection ledger differs")
        rejected_by_grid[row["grid_cell_id"]] += 1
    if any(accepted_by_grid[item] + rejected_by_grid[item] != 168 for item in included):
        raise VerificationError("ERA5 selected land-hour coverage differs")
    transformation, transformation_bytes = _load_canonical_record(
        bundle.artifacts["transformation"], "ERA5 transformation record"
    )
    provenance, _ = _load_canonical_record(bundle.artifacts["provenance"], "ERA5 provenance record")
    manifest, _ = _load_canonical_record(bundle.root / "manifest.json", "ERA5 manifest")
    counts = transformation.get("counts")
    if (
        not isinstance(counts, dict)
        or counts.get("accepted_rows") != len(data)
        or counts.get("rejected_rows") != len(rejections)
        or counts.get("candidate_grid_cells") != 243
        or counts.get("candidate_hourly_rows") != 40824
        or manifest.get("transformation", {}).get("sha256") != sha256_hex(transformation_bytes)  # type: ignore[union-attr]
        or provenance.get("profile_id") != PROFILE_ID
        or provenance.get("classification") != "model-derived"
    ):
        raise VerificationError("ERA5 manifest/transformation/provenance consistency differs")
    return bundle
