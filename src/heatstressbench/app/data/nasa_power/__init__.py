"""Frozen NASA POWER acquisition, normalization, and bundle verification."""

from __future__ import annotations

import json
import math
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import BinaryIO, Protocol

from heatstressbench.errors import BundleError
from heatstressbench.framework.records import canonical_json_bytes, sha256_hex
from heatstressbench.framework.records import write_exclusive as _write_exclusive

SNAPSHOT_ID = "hsb-wbgt-nasa-power-2025-v1"
SCHEMA_ID = "hsb-wbgt-realistic-input-v1"
API_ENDPOINT = "https://power.larc.nasa.gov/api/temporal/hourly/point"
PARAMETERS = (
    "T2M",
    "T2MDEW",
    "RH2M",
    "PS",
    "WS10M",
    "ALLSKY_SFC_SW_DWN",
    "ALLSKY_SFC_SW_DIFF",
)
EXPECTED_PARAMETER_METADATA = {
    "T2M": ("C", "Temperature at 2 Meters"),
    "T2MDEW": ("C", "Dew/Frost Point at 2 Meters"),
    "RH2M": ("%", "Relative Humidity at 2 Meters"),
    "PS": ("kPa", "Surface Pressure"),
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
WINDOWS = (
    ("march", "20250315", "20250328"),
    ("june", "20250615", "20250628"),
    ("september", "20250915", "20250928"),
    ("december", "20251215", "20251228"),
)
EXPECTED_REQUESTS = len(LOCATIONS) * len(WINDOWS)
EXPECTED_ROWS_PER_REQUEST = 14 * 24
EXPECTED_ROWS = EXPECTED_REQUESTS * EXPECTED_ROWS_PER_REQUEST
RAW_DIRECTORY = "raw"
REQUESTS_FILENAME = "requests.json"
ACQUISITION_FILENAME = "acquisition.json"
WORKLOAD_FILENAME = "workload.csv"
ROW_DIGEST_FILENAME = "row-digests.csv"
REJECTIONS_FILENAME = "rejections.csv"
MANIFEST_FILENAME = "manifest.json"
SOURCE_NOTES_FILENAME = "source-notes.json"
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
class PowerBundleSummary:
    output: Path
    snapshot_id: str
    row_count: int
    rejected_row_count: int
    workload_sha256: str
    manifest_sha256: str


def requests() -> tuple[PowerRequest, ...]:
    return tuple(
        PowerRequest(location, latitude, longitude, window, start, end)
        for location, latitude, longitude in LOCATIONS
        for window, start, end in WINDOWS
    )


def request_record() -> dict[str, object]:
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
            for item in requests()
        ],
        "time_standard": "UTC",
        "units": "metric",
    }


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


def acquire_nasa_power(
    output: Path,
    *,
    accessed_at: datetime | None = None,
    opener: object = _open_url,
) -> Path:
    """Acquire the frozen requests into one exclusive transient directory."""

    output = output.expanduser()
    if output.exists() or output.is_symlink():
        raise BundleError(f"output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    raw = temporary / RAW_DIRECTORY
    raw.mkdir()
    artifacts: list[dict[str, object]] = []
    try:
        for specification in requests():
            content: bytes | None = None
            for attempt, delay in enumerate((0, 1, 2, 4), start=1):
                if delay:
                    time.sleep(delay)
                try:
                    with opener(specification.url) as response:  # type: ignore[operator]
                        content = response.read()
                    break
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
            assert content is not None
            path = raw / specification.filename
            _write_exclusive(path, content)
            artifacts.append(
                {
                    "bytes": len(content),
                    "path": f"{RAW_DIRECTORY}/{specification.filename}",
                    "sha256": sha256_hex(content),
                }
            )
        request_bytes = canonical_json_bytes(request_record())
        acquisition = canonical_json_bytes(
            {
                "accessed_at_utc": _utc_text(accessed_at),
                "artifacts": artifacts,
                "format_version": 1,
                "request_count": EXPECTED_REQUESTS,
                "requests_sha256": sha256_hex(request_bytes),
            }
        )
        _write_exclusive(temporary / REQUESTS_FILENAME, request_bytes)
        _write_exclusive(temporary / ACQUISITION_FILENAME, acquisition)
        temporary.replace(output)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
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
    path: Path, specification: PowerRequest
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
        raise BundleError(f"NASA POWER source lineage differs: {path}")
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
    expected_times = {
        (first + timedelta(hours=hour)).strftime("%Y%m%d%H")
        for hour in range(EXPECTED_ROWS_PER_REQUEST)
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
        values = {
            parameter: _decimal(series[parameter][key], field=f"{parameter}/{key}")
            for parameter in PARAMETERS
        }
        air = values["T2M"]
        dew = values["T2MDEW"]
        source_rh = values["RH2M"]
        pressure = values["PS"] * Decimal(10)
        wind = values["WS10M"]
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
        elif pressure <= 0 or wind < 0 or ghi < 0 or dhi < 0:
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
            _fixed(wind, 6),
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




def build_nasa_power_bundle(
    source: Path,
    source_notes: Path | None,
    output: Path,
    *,
    created_at: datetime | None = None,
) -> PowerBundleSummary:
    """Normalize one complete acquisition into an exclusive exploratory bundle."""

    from heatstressbench.app.data.nasa_power.bundle import build_nasa_power_bundle as build

    return build(source, source_notes, output, created_at=created_at)


def verify_nasa_power_bundle(bundle: Path) -> PowerBundleSummary:
    """Verify the normalized bundle, its source records, and raw response digests."""

    from heatstressbench.app.data.nasa_power.bundle import verify_nasa_power_bundle as verify

    return verify(bundle)
