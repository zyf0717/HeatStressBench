"""NASA POWER request contracts, acquisition, and source normalization."""

from __future__ import annotations

import calendar
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import BinaryIO, Protocol

from heatstressbench.errors import BundleError
from heatstressbench.framework.records import atomic_write, canonical_json_bytes, sha256_hex

SNAPSHOT_ID = "hsb-wbgt-nasa-power-hourly-v3"
SCHEMA_ID = "hsb-wbgt-nasa-power-hourly-sharded-v2"
API_ENDPOINT = "https://power.larc.nasa.gov/api/temporal/hourly/point"
PARAMETERS = (
    "T2M",
    "T2MDEW",
    "RH2M",
    "PS",
    "WS2M",
    "WS10M",
    "ALLSKY_SFC_SW_DWN",
    "ALLSKY_SFC_SW_DIFF",
)
EXPECTED_PARAMETER_METADATA = {
    "T2M": ("C", "Temperature at 2 Meters"),
    "T2MDEW": ("C", "Dew/Frost Point at 2 Meters"),
    "RH2M": ("%", "Relative Humidity at 2 Meters"),
    "PS": ("kPa", "Surface Pressure"),
    "WS2M": ("m/s", "Wind Speed at 2 Meters"),
    "WS10M": ("m/s", "Wind Speed at 10 Meters"),
    "ALLSKY_SFC_SW_DWN": ("W m-2", "All Sky Surface Shortwave Downward Irradiance"),
    "ALLSKY_SFC_SW_DIFF": ("W m-2", "All Sky Surface Shortwave Diffuse Irradiance"),
}
EXPECTED_API_NAME = "POWER Hourly API"
EXPECTED_FILL_VALUE = Decimal(-999)
EXPECTED_SOURCE_LINEAGE = ("SYN1DEG", "MERRA2", "POWER")
LOCATIONS = (
    ("singapore", "1.3521", "103.8198"),
    ("manaus", "-3.1190", "-60.0217"),
    ("darwin", "-12.4634", "130.8456"),
    ("new-delhi", "28.6139", "77.2090"),
    ("ouagadougou", "12.3714", "-1.5197"),
    ("phoenix", "33.4484", "-112.0740"),
    ("houston", "29.7604", "-95.3698"),
    ("seville", "37.3891", "-5.9845"),
    ("johannesburg", "-26.2041", "28.0473"),
    ("shanghai", "31.2304", "121.4737"),
    ("sydney", "-33.8688", "151.2093"),
    ("yakutsk", "62.0355", "129.6755"),
)
RAW_DIRECTORY = "raw"
REQUESTS_FILENAME = "requests.json"
ACQUISITION_FILENAME = "acquisition.json"
WORKLOAD_FILENAME = "workload.csv"
ROW_DIGEST_FILENAME = "row-digests.csv"
REJECTIONS_FILENAME = "rejections.csv"
MANIFEST_FILENAME = "manifest.json"
SOURCE_NOTES_FILENAME = "source-notes.json"
CHECKPOINT_DIRECTORY = ".checkpoint"
HEADER = (
    "row_id",
    "location_id",
    "window_id",
    "interval_start_utc",
    "solar_geometry_time_utc",
    "longitude_deg_east",
    "latitude_deg_north",
    "air_temperature_c",
    "dew_point_c",
    "source_relative_humidity_pct",
    "derived_relative_humidity_pct",
    "wind_speed_2m_m_s",
    "wind_speed_10m_m_s",
    "pressure_hpa",
    "ghi_w_m2",
    "dhi_w_m2",
    "direct_horizontal_w_m2",
    "normalized_dhi_w_m2",
    "direct_fraction",
)


class _HTTPResponse(Protocol):
    def __enter__(self) -> BinaryIO: ...

    def __exit__(self, *args: object) -> None: ...


@dataclass(frozen=True, slots=True)
class PowerRequest:
    location_id: str
    latitude: str
    longitude: str
    window_id: str
    start: str
    end: str

    @property
    def filename(self) -> str:
        return f"{self.location_id}-{self.window_id}.json"

    @property
    def url(self) -> str:
        query = urllib.parse.urlencode(
            {
                "community": "SB",
                "end": self.end,
                "format": "JSON",
                "latitude": self.latitude,
                "longitude": self.longitude,
                "parameters": ",".join(PARAMETERS),
                "start": self.start,
                "time-standard": "UTC",
                "units": "metric",
            },
            safe=",",
        )
        return f"{API_ENDPOINT}?{query}"


@dataclass(frozen=True, slots=True)
class PowerPartition:
    year: int
    start: date
    end: date
    candidate_rows: int
    row_count: int
    rejected_row_count: int
    ranges: dict[str, tuple[int, int]]


@dataclass(frozen=True, slots=True)
class PowerBundleSummary:
    output: Path
    snapshot_id: str
    row_count: int
    rejected_row_count: int
    workload_sha256: str
    manifest_sha256: str
    partitions: tuple[PowerPartition, ...]


def requests(start: date, end: date) -> tuple[PowerRequest, ...]:
    return _requests(start, end)


def _month_windows(start: date, end: date) -> tuple[tuple[str, str, str], ...]:
    if start < date(2001, 1, 1):
        raise BundleError("NASA POWER hourly acquisition starts at 2001-01")
    if start > end:
        raise BundleError("NASA POWER acquisition start date is after its end date")
    result = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        first = start if (year, month) == (start.year, start.month) else date(year, month, 1)
        last = (
            end
            if (year, month) == (end.year, end.month)
            else date(year, month, calendar.monthrange(year, month)[1])
        )
        result.append(
            (f"{year:04d}-{month:02d}", first.strftime("%Y%m%d"), last.strftime("%Y%m%d"))
        )
        month += 1
        if month == 13:
            year += 1
            month = 1
    return tuple(result)


def _requests(start: date, end: date) -> tuple[PowerRequest, ...]:
    windows = _month_windows(start, end)
    return tuple(
        PowerRequest(location, latitude, longitude, window, window_start, window_end)
        for location, latitude, longitude in LOCATIONS
        for window, window_start, window_end in windows
    )


def request_record(specifications: tuple[PowerRequest, ...]) -> dict[str, object]:
    return {
        "api_endpoint": API_ENDPOINT,
        "community": "SB",
        "format": "JSON",
        "parameters": list(PARAMETERS),
        "requests": [
            {
                "end": item.end,
                "filename": f"{RAW_DIRECTORY}/{item.filename}",
                "latitude": item.latitude,
                "location_id": item.location_id,
                "longitude": item.longitude,
                "start": item.start,
                "url": item.url,
                "window_id": item.window_id,
            }
            for item in specifications
        ],
        "time_standard": "UTC",
        "units": "metric",
    }


def load_request_specifications(path: Path) -> tuple[PowerRequest, ...]:
    """Load and validate the canonical request plan bound to an acquisition."""

    record = _canonical_json_record(path)
    items = record.get("requests")
    if not isinstance(items, list) or not items:
        raise BundleError("NASA POWER request plan is empty or malformed")
    specifications = []
    location_coordinates = {
        location: (latitude, longitude) for location, latitude, longitude in LOCATIONS
    }
    for item in items:
        if not isinstance(item, dict):
            raise BundleError("NASA POWER request plan is malformed")
        location = item.get("location_id")
        coordinates = location_coordinates.get(str(location))
        if coordinates is None:
            raise BundleError("NASA POWER request location is unsupported")
        specification = PowerRequest(
            str(location),
            str(item.get("latitude")),
            str(item.get("longitude")),
            str(item.get("window_id")),
            str(item.get("start")),
            str(item.get("end")),
        )
        try:
            start = datetime.strptime(specification.start, "%Y%m%d").date()
            end = datetime.strptime(specification.end, "%Y%m%d").date()
        except ValueError as error:
            raise BundleError("NASA POWER request dates are malformed") from error
        if (
            (specification.latitude, specification.longitude) != coordinates
            or start > end
            or start < date(2001, 1, 1)
            or item.get("filename") != f"{RAW_DIRECTORY}/{specification.filename}"
            or item.get("url") != specification.url
        ):
            raise BundleError("NASA POWER request plan differs")
        specifications.append(specification)
    result = tuple(specifications)
    if len({item.filename for item in result}) != len(result) or record != request_record(result):
        raise BundleError("NASA POWER request plan differs")
    return result


def expected_rows(specifications: tuple[PowerRequest, ...]) -> int:
    return (
        sum(
            (
                datetime.strptime(item.end, "%Y%m%d").date()
                - datetime.strptime(item.start, "%Y%m%d").date()
            ).days
            + 1
            for item in specifications
        )
        * 24
    )


def _utc_text(value: datetime | None = None) -> str:
    instant = value or datetime.now(UTC).replace(microsecond=0)
    if (
        instant.utcoffset() is None
        or instant.utcoffset().total_seconds() != 0
        or instant.microsecond
    ):
        raise BundleError("timestamp must be a whole-second UTC instant")
    return instant.strftime("%Y-%m-%dT%H:%M:%SZ")


def _open_url(url: str) -> _HTTPResponse:
    request = urllib.request.Request(url, headers={"User-Agent": "HeatStressBench/0.1"})
    return urllib.request.urlopen(request, timeout=60)


def _artifact(specification: PowerRequest, content: bytes) -> dict[str, object]:
    return {
        "bytes": len(content),
        "path": f"{RAW_DIRECTORY}/{specification.filename}",
        "sha256": sha256_hex(content),
    }


def _prepare_partial(
    output: Path, specifications: tuple[PowerRequest, ...], request_bytes: bytes
) -> tuple[Path, Path, Path]:
    partial = output.with_name(f".{output.name}.partial")
    if partial.is_symlink() or (partial.exists() and not partial.is_dir()):
        raise BundleError(f"NASA POWER partial acquisition is invalid: {partial}")
    partial.mkdir(exist_ok=True)
    raw = partial / RAW_DIRECTORY
    checkpoints = partial / CHECKPOINT_DIRECTORY
    raw.mkdir(exist_ok=True)
    checkpoints.mkdir(exist_ok=True)

    requests_path = partial / REQUESTS_FILENAME
    if requests_path.exists():
        if requests_path.is_symlink() or requests_path.read_bytes() != request_bytes:
            raise BundleError(f"NASA POWER partial acquisition request plan differs: {partial}")
    else:
        unexpected = set(partial.iterdir()) - {raw, checkpoints}
        if unexpected or any(raw.iterdir()) or any(checkpoints.iterdir()):
            raise BundleError(f"NASA POWER partial acquisition is incomplete: {partial}")
        atomic_write(requests_path, request_bytes)

    expected = {item.filename for item in specifications}
    for directory in (raw, checkpoints):
        for path in directory.iterdir():
            if path.name.startswith(".") and path.name.endswith(".tmp") and path.is_file():
                path.unlink()
            elif path.name not in expected or path.is_symlink() or not path.is_file():
                raise BundleError(f"NASA POWER partial acquisition has unexpected path: {path}")
    allowed = {REQUESTS_FILENAME, RAW_DIRECTORY, CHECKPOINT_DIRECTORY, ACQUISITION_FILENAME}
    unexpected = [path for path in partial.iterdir() if path.name not in allowed]
    if unexpected:
        raise BundleError(f"NASA POWER partial acquisition has unexpected path: {unexpected[0]}")
    return partial, raw, checkpoints


def _download(specification: PowerRequest, opener: object) -> bytes:
    for attempt, delay in enumerate((0, 1, 2, 4), start=1):
        if delay:
            time.sleep(delay)
        try:
            with opener(specification.url) as response:  # type: ignore[operator]
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code not in {429, 500, 503} or attempt == 4:
                raise BundleError(
                    f"NASA POWER request failed: {specification.location_id}/"
                    f"{specification.window_id}: HTTP {error.code}"
                ) from error
        except (OSError, TimeoutError) as error:
            if attempt == 4:
                raise BundleError(
                    f"NASA POWER request failed: {specification.location_id}/"
                    f"{specification.window_id}"
                ) from error
    raise AssertionError("NASA POWER retry loop exhausted")


def _acquire_artifact(
    specification: PowerRequest, raw: Path, checkpoints: Path, opener: object
) -> dict[str, object]:
    path = raw / specification.filename
    checkpoint = checkpoints / specification.filename
    if path.exists() and checkpoint.exists():
        content = path.read_bytes()
        artifact = _artifact(specification, content)
        if checkpoint.read_bytes() == canonical_json_bytes(artifact):
            return artifact
        path.unlink()
        checkpoint.unlink()
    elif path.exists():
        path.unlink()
    elif checkpoint.exists():
        checkpoint.unlink()

    content = _download(specification, opener)
    artifact = _artifact(specification, content)
    atomic_write(path, content)
    atomic_write(checkpoint, canonical_json_bytes(artifact))
    return artifact


def _remove_checkpoints(checkpoints: Path, specifications: tuple[PowerRequest, ...]) -> None:
    for specification in specifications:
        (checkpoints / specification.filename).unlink(missing_ok=True)
    checkpoints.rmdir()


def _partial_is_complete(
    partial: Path,
    raw: Path,
    specifications: tuple[PowerRequest, ...],
    request_bytes: bytes,
) -> bool:
    path = partial / ACQUISITION_FILENAME
    if not path.exists():
        return False
    if path.is_symlink() or not path.is_file():
        raise BundleError(f"NASA POWER partial acquisition manifest is invalid: {path}")
    record = _canonical_json_record(path)
    accessed_at = record.get("accessed_at_utc")
    artifacts = []
    for specification in specifications:
        response = raw / specification.filename
        if response.is_symlink() or not response.is_file():
            raise BundleError(f"NASA POWER partial acquisition response is missing: {response}")
        artifacts.append(_artifact(specification, response.read_bytes()))
    expected = {
        "accessed_at_utc": accessed_at,
        "artifacts": artifacts,
        "format_version": 1,
        "request_count": len(specifications),
        "requests_sha256": sha256_hex(request_bytes),
    }
    if not _is_whole_second_utc(accessed_at) or record != expected:
        raise BundleError(f"NASA POWER partial acquisition manifest differs: {path}")
    return True


def acquire_nasa_power(
    output: Path,
    *,
    start: date,
    end: date,
    accessed_at: datetime | None = None,
    opener: object = _open_url,
) -> Path:
    """Acquire frozen requests, resuming an identical partial acquisition."""

    output = output.expanduser()
    if output.exists() or output.is_symlink():
        raise BundleError(f"output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    specifications = _requests(start, end)
    request_bytes = canonical_json_bytes(request_record(specifications))
    partial, raw, checkpoints = _prepare_partial(output, specifications, request_bytes)
    if _partial_is_complete(partial, raw, specifications, request_bytes):
        _remove_checkpoints(checkpoints, specifications)
        partial.replace(output)
        return output
    artifacts = [
        _acquire_artifact(specification, raw, checkpoints, opener)
        for specification in specifications
    ]
    acquisition = canonical_json_bytes(
        {
            "accessed_at_utc": _utc_text(accessed_at),
            "artifacts": artifacts,
            "format_version": 1,
            "request_count": len(specifications),
            "requests_sha256": sha256_hex(request_bytes),
        }
    )
    atomic_write(partial / ACQUISITION_FILENAME, acquisition)
    _remove_checkpoints(checkpoints, specifications)
    partial.replace(output)
    return output


def _decimal(value: object, *, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise BundleError(f"NASA POWER {field} is not decimal") from error
    if not result.is_finite():
        raise BundleError(f"NASA POWER {field} is not finite")
    return result


def _fixed(value: Decimal, digits: int) -> str:
    quantum = Decimal(1).scaleb(-digits)
    return format(value.quantize(quantum), f".{digits}f")


def _derived_rh(air: Decimal, dew: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = 50
        air_float = float(air)
        dew_float = float(dew)
        numerator = math.exp(17.67 * dew_float / (dew_float + 243.5))
        denominator = math.exp(17.67 * air_float / (air_float + 243.5))
        return Decimal(str(100 * numerator / denominator))


def _normalized_radiation_partition(
    ghi: Decimal, raw_dhi: Decimal
) -> tuple[Decimal, Decimal, Decimal]:
    if ghi <= Decimal(1):
        return Decimal(0), ghi, Decimal(0)
    direct_horizontal = max(ghi - raw_dhi, Decimal(0))
    normalized_dhi = ghi - direct_horizontal
    direct_fraction = min(max(direct_horizontal / ghi, Decimal(0)), Decimal(1))
    return direct_horizontal, normalized_dhi, direct_fraction


def _load_response(
    path: Path,
    specification: PowerRequest,
    *,
    selected_start: date | None = None,
    selected_end: date | None = None,
) -> tuple[dict[str, object], list[bytes], list[bytes]]:
    content = path.read_bytes()
    try:
        payload = json.loads(content, parse_float=Decimal)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError(f"NASA POWER response is malformed: {path}") from error
    if not isinstance(payload, dict):
        raise BundleError(f"NASA POWER response is not an object: {path}")
    header = payload.get("header")
    properties = payload.get("properties")
    parameters = payload.get("parameters")
    if not isinstance(header, dict) or not isinstance(properties, dict):
        raise BundleError(f"NASA POWER response structure differs: {path}")
    series = properties.get("parameter")
    if not isinstance(series, dict) or not isinstance(parameters, dict):
        raise BundleError(f"NASA POWER parameter structure differs: {path}")
    fill = _decimal(header.get("fill_value"), field="fill value")
    api = header.get("api")
    if (
        not isinstance(api, dict)
        or set(api) != {"name", "version"}
        or api.get("name") != EXPECTED_API_NAME
        or not isinstance(api.get("version"), str)
        or not api["version"]
    ):
        raise BundleError(f"NASA POWER API identity differs: {path}")
    if (
        header.get("time_standard") != "UTC"
        or fill != EXPECTED_FILL_VALUE
        or str(header.get("start")) != specification.start
        or str(header.get("end")) != specification.end
    ):
        raise BundleError(f"NASA POWER response time metadata differs: {path}")
    sources = header.get("sources")
    if (
        not isinstance(sources, list)
        or len(sources) != len(EXPECTED_SOURCE_LINEAGE)
        or sorted(sources) != sorted(EXPECTED_SOURCE_LINEAGE)
    ):
        raise BundleError(f"NASA POWER source lineage metadata differs: {path}")
    if set(series) != set(PARAMETERS) or set(parameters) != set(PARAMETERS):
        raise BundleError(f"NASA POWER parameter set differs: {path}")
    for parameter, (units, longname) in EXPECTED_PARAMETER_METADATA.items():
        record = parameters.get(parameter)
        if (
            not isinstance(record, dict)
            or record.get("units") != units
            or record.get("longname") != longname
        ):
            raise BundleError(f"NASA POWER {parameter} metadata differs: {path}")
    first = datetime.strptime(specification.start, "%Y%m%d")
    last = datetime.strptime(specification.end, "%Y%m%d")
    expected_rows = ((last - first).days + 1) * 24
    expected_times = {
        (first + timedelta(hours=hour)).strftime("%Y%m%d%H") for hour in range(expected_rows)
    }
    for parameter in PARAMETERS:
        values = series.get(parameter)
        if not isinstance(values, dict):
            raise BundleError(f"NASA POWER {parameter} series differs: {path}")
        if set(values) != expected_times:
            raise BundleError(f"NASA POWER {parameter} coverage differs: {path}")
    lines: list[bytes] = []
    rejections: list[bytes] = []
    longitude = Decimal(specification.longitude)
    latitude = Decimal(specification.latitude)
    for key in sorted(expected_times):
        row_date = datetime.strptime(key[:8], "%Y%m%d").date()
        if (
            selected_start is not None
            and selected_end is not None
            and not (selected_start <= row_date <= selected_end)
        ):
            continue
        values = {
            parameter: _decimal(series[parameter][key], field=f"{parameter}/{key}")
            for parameter in PARAMETERS
        }
        air = values["T2M"]
        dew = values["T2MDEW"]
        source_rh = values["RH2M"]
        pressure = values["PS"] * Decimal(10)
        wind_2m = values["WS2M"]
        wind_10m = values["WS10M"]
        ghi = values["ALLSKY_SFC_SW_DWN"]
        dhi = values["ALLSKY_SFC_SW_DIFF"]
        row_id = f"power-{specification.location_id}-{key}"
        reason = None
        if any(value == fill for value in values.values()):
            reason = "fill-value"
        elif dew > air:
            reason = "dew-point-above-air"
        elif not Decimal(0) <= source_rh <= Decimal(100):
            reason = "relative-humidity-domain"
        elif pressure <= 0 or wind_2m < 0 or wind_10m < 0 or ghi < 0 or dhi < 0:
            reason = "physical-domain"
        if reason is not None:
            rejections.append(
                (
                    ",".join(
                        (
                            row_id,
                            reason,
                            _fixed(air, 6),
                            _fixed(dew, 6),
                            _fixed(source_rh, 6),
                        )
                    )
                    + "\n"
                ).encode("ascii")
            )
            continue
        direct, normalized_dhi, direct_fraction = _normalized_radiation_partition(ghi, dhi)
        start = datetime.strptime(key, "%Y%m%d%H").replace(tzinfo=UTC)
        midpoint = start + timedelta(minutes=30)
        fields = (
            row_id,
            specification.location_id,
            specification.window_id,
            start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            midpoint.strftime("%Y-%m-%dT%H:%M:%SZ"),
            _fixed(longitude, 6),
            _fixed(latitude, 6),
            _fixed(air, 6),
            _fixed(dew, 6),
            _fixed(source_rh, 6),
            _fixed(_derived_rh(air, dew), 6),
            _fixed(wind_2m, 6),
            _fixed(wind_10m, 6),
            _fixed(pressure, 6),
            _fixed(ghi, 6),
            _fixed(dhi, 6),
            _fixed(direct, 6),
            _fixed(normalized_dhi, 6),
            _fixed(direct_fraction, 9),
        )
        lines.append((",".join(fields) + "\n").encode("ascii"))
    return (
        {
            "api_name": api["name"],
            "api_version": api["version"],
            "fill_value": str(fill),
            "parameters": parameters,
            "sources": sources,
            "time_standard": header["time_standard"],
        },
        lines,
        rejections,
    )


def _canonical_json_record(path: Path) -> dict[str, object]:
    content = path.read_bytes()
    try:
        payload = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError(f"record is malformed: {path}") from error
    if not isinstance(payload, dict) or canonical_json_bytes(payload) != content:
        raise BundleError(f"record is not canonical JSON: {path}")
    return payload


def _is_whole_second_utc(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").tzinfo is None
    except ValueError:
        return False
