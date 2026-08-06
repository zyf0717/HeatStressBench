"""Verified daily-NetCDF views for memory-bounded global ERA5 campaigns."""

from __future__ import annotations

import hashlib
import math
import re
import shutil
import threading
from collections import Counter
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from time import perf_counter_ns
from typing import Protocol

from heatstressbench.app.data.era5 import (
    EXPECTED_UNITS,
    _fixed,
    coordinate_token,
)
from heatstressbench.app.data.sharded import MaterializedShard, TargetShard
from heatstressbench.app.wbgt.realistic import BASE_HEADER, JULIA_HEADER, PYWBGT_HEADER
from heatstressbench.errors import BundleError, RecordError
from heatstressbench.framework.records import (
    canonical_json,
    read_object,
    safe_relative,
    sha256_bytes,
    sha256_file,
)

SCHEMA_ID = "hsb-wbgt-era5-global-hourly-sharded-v1"
FORMAT_VERSION = 2
VARIABLES = ("t2m", "d2m", "u10", "v10", "sp", "ssrd", "fdir")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_NETCDF_READ_LOCK = threading.Lock()
_PROJECTION_TARGETS = {
    "heatstress": "legacy",
    "heatstress-r": "modern",
    "heatstress-jl": "julia",
    "liljegren-c": "modern",
    "thermofeel": "modern",
    "pywbgt": "pywbgt",
}
_PROJECTION_HEADERS = {
    "legacy": BASE_HEADER,
    "modern": BASE_HEADER,
    "julia": JULIA_HEADER,
    "pywbgt": PYWBGT_HEADER,
}
_REJECTION_REASONS = (
    "",
    "missing-source-value",
    "non-finite-source-value",
    "dew-point-exceeds-air-temperature",
    "invalid-relative-humidity",
    "invalid-wind-speed",
    "nonpositive-pressure",
    "negative-ghi",
    "negative-direct-radiation",
    "direct-radiation-exceeds-ghi",
)
_PROJECTION_BATCH_CELLS = 2_048
_BINARY64_EXACT_INTEGER_LIMIT = 2**52


@dataclass(frozen=True, slots=True)
class Era5ArrayLoader:
    latitude_chunk_size: int
    load: Callable[[int, int], dict[str, object]]

    def __call__(self, latitude_start: int, latitude_stop: int) -> dict[str, object]:
        return self.load(latitude_start, latitude_stop)


def _latitude_chunk_size(variables: tuple[object, ...], latitude_count: int) -> int:
    """Return the largest latitude block aligned with every source variable."""

    sizes = []
    for variable in variables:
        chunks = variable.chunking()  # type: ignore[attr-defined]
        if chunks == "contiguous":
            sizes.append(1)
        elif (
            isinstance(chunks, (list, tuple))
            and len(chunks) == 3
            and isinstance(chunks[1], int)
            and not isinstance(chunks[1], bool)
            and 0 < chunks[1] <= latitude_count
        ):
            sizes.append(chunks[1])
        else:
            return 1
    return math.gcd(*sizes) if sizes else 1


class Era5CampaignDataset(Protocol):
    root: Path
    bundle_id: str
    manifest_sha256: str
    latitude: tuple[float, ...]
    longitude: tuple[float, ...]
    land_cells: tuple[tuple[int, int, float], ...]
    days: tuple[object, ...]

    @property
    def schema_id(self) -> str: ...

    def open_day(self, day: object) -> AbstractContextManager[Era5ArrayLoader]: ...


@dataclass(frozen=True, slots=True)
class Era5Day:
    date: date
    path: Path
    sha256: str
    times: tuple[datetime, ...]


@dataclass(frozen=True, slots=True)
class Era5ShardedDataset:
    root: Path
    bundle_id: str
    manifest_sha256: str
    land_mask_path: Path
    latitude: tuple[float, ...]
    longitude: tuple[float, ...]
    land_cells: tuple[tuple[int, int, float], ...]
    days: tuple[Era5Day, ...]

    @property
    def schema_id(self) -> str:
        return SCHEMA_ID

    @contextmanager
    def open_day(self, day: object):
        if not isinstance(day, Era5Day):
            raise BundleError("daily ERA5 source day type differs")
        with _open_netcdf(day.path) as source:  # type: ignore[attr-defined]
            variables = tuple(source.variables[name] for name in VARIABLES)  # type: ignore[attr-defined]
            yield Era5ArrayLoader(
                _latitude_chunk_size(variables, len(self.latitude)),
                lambda latitude_start, latitude_stop: {
                    name: source.variables[name][:, latitude_start:latitude_stop, :]  # type: ignore[attr-defined]
                    for name in VARIABLES
                },
            )


@dataclass(frozen=True, slots=True)
class Era5ExecutionShard:
    id: str
    day: object
    ordinal: int
    cell_start: int
    cell_stop: int
    candidate_rows: int


def is_sharded_era5_manifest(path: Path) -> bool:
    """Return whether a readable manifest declares the sharded ERA5 schema."""

    try:
        return read_object(path).get("schema_id") == SCHEMA_ID
    except RecordError:
        return False


def _artifact(root: Path, value: object, role: str, *, dated: bool = False) -> tuple[Path, str]:
    expected = {"path", "role", "sha256"}
    if not isinstance(value, dict) or set(value) != ({*expected, "date"} if dated else expected):
        raise BundleError(f"sharded ERA5 {role} artifact declaration differs")
    relative = value.get("path")
    digest = value.get("sha256")
    if value.get("role") != role or not isinstance(relative, str) or not isinstance(digest, str):
        raise BundleError(f"sharded ERA5 {role} artifact identity differs")
    if SHA256.fullmatch(digest) is None:
        raise BundleError(f"sharded ERA5 {role} artifact digest differs")
    try:
        relative_path = safe_relative(relative)
        declared = root / relative_path
        resolved = declared.resolve(strict=True)
    except (OSError, RecordError) as error:
        raise BundleError(f"sharded ERA5 {role} artifact path is unsafe") from error
    parents = [
        root.joinpath(*relative_path.parts[:index])
        for index in range(1, len(relative_path.parts) + 1)
    ]
    if (
        any(path.is_symlink() for path in parents)
        or not resolved.is_relative_to(root)
        or not resolved.is_file()
    ):
        raise BundleError(f"sharded ERA5 {role} artifact path is unsafe")
    if sha256_file(resolved) != digest:
        raise BundleError(f"sharded ERA5 {role} artifact differs: {relative}")
    return resolved, digest


def _time_text(value: object) -> str:
    try:
        return (
            f"{int(value.year):04d}-{int(value.month):02d}-{int(value.day):02d}T"
            f"{int(value.hour):02d}:{int(value.minute):02d}:{int(value.second):02d}Z"
        )
    except (AttributeError, TypeError, ValueError) as error:
        raise BundleError("sharded ERA5 time coordinate is malformed") from error


def _coordinates(dataset: object) -> tuple[tuple[float, ...], tuple[float, ...]]:
    try:
        import numpy as np

        latitude = np.asarray(dataset.variables["latitude"][:], dtype=np.float64)  # type: ignore[attr-defined]
        longitude = np.asarray(dataset.variables["longitude"][:], dtype=np.float64)  # type: ignore[attr-defined]
    except (ImportError, KeyError, TypeError, ValueError) as error:
        raise BundleError("sharded ERA5 coordinates are unavailable") from error
    if (
        latitude.ndim != 1
        or longitude.ndim != 1
        or latitude.size < 1
        or longitude.size < 1
        or not np.isfinite(latitude).all()
        or not np.isfinite(longitude).all()
        or (latitude.size > 1 and not bool((np.diff(latitude) < 0).all()))
        or (longitude.size > 1 and not bool((np.diff(longitude) > 0).all()))
        or bool((longitude < -180).any())
        or bool((longitude >= 180).any())
    ):
        raise BundleError("sharded ERA5 coordinate grid differs")
    return tuple(float(item) for item in latitude), tuple(float(item) for item in longitude)


def _open_netcdf(path: Path) -> object:
    try:
        import netCDF4
    except ImportError as error:
        raise BundleError("sharded ERA5 campaigns require the 'era5' extra") from error
    try:
        return netCDF4.Dataset(path, "r")
    except OSError as error:
        raise BundleError(f"sharded ERA5 NetCDF is unreadable: {path}") from error


def _verify_mask(
    path: Path,
) -> tuple[tuple[float, ...], tuple[float, ...], tuple[tuple[int, int, float], ...]]:
    try:
        import numpy as np
    except ImportError as error:
        raise BundleError("sharded ERA5 campaigns require the 'era5' extra") from error
    with _open_netcdf(path) as dataset:  # type: ignore[attr-defined]
        latitude, longitude = _coordinates(dataset)
        try:
            variable = dataset.variables["lsm"]  # type: ignore[attr-defined]
            values = np.ma.asarray(variable[:, :], dtype=np.float64)
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise BundleError("sharded ERA5 land mask is malformed") from error
        if (
            variable.dimensions != ("latitude", "longitude")
            or variable.shape != (len(latitude), len(longitude))
            or str(getattr(variable, "units", "")) not in EXPECTED_UNITS["lsm"]
            or np.ma.getmaskarray(values).any()
            or not np.isfinite(values).all()
            or bool(((values < 0) | (values > 1)).any())
        ):
            raise BundleError("sharded ERA5 land mask differs")
        cells = tuple(
            (lat_index, lon_index, float(values[lat_index, lon_index]))
            for lat_index in range(len(latitude))
            for lon_index in range(len(longitude))
            if values[lat_index, lon_index] > 0.5
        )
    if not cells:
        raise BundleError("sharded ERA5 land mask selects no cells")
    return latitude, longitude, cells


def _verify_day(
    path: Path,
    expected_date: date,
    latitude: tuple[float, ...],
    longitude: tuple[float, ...],
) -> tuple[datetime, ...]:
    try:
        import netCDF4
        import numpy as np
    except ImportError as error:
        raise BundleError("sharded ERA5 campaigns require the 'era5' extra") from error
    with _open_netcdf(path) as dataset:  # type: ignore[attr-defined]
        observed_latitude, observed_longitude = _coordinates(dataset)
        if observed_latitude != latitude or observed_longitude != longitude:
            raise BundleError(f"sharded ERA5 day grid differs: {expected_date}")
        try:
            time_variable = dataset.variables["valid_time"]  # type: ignore[attr-defined]
            converted = netCDF4.num2date(
                time_variable[:],
                units=time_variable.units,
                calendar=getattr(time_variable, "calendar", "standard"),
                only_use_cftime_datetimes=True,
            )
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise BundleError(f"sharded ERA5 day time metadata differs: {expected_date}") from error
        expected = tuple(f"{expected_date.isoformat()}T{hour:02d}:00:00Z" for hour in range(24))
        if tuple(_time_text(value) for value in converted) != expected:
            raise BundleError(f"sharded ERA5 day time coverage differs: {expected_date}")
        shape = (24, len(latitude), len(longitude))
        for name in VARIABLES:
            try:
                variable = dataset.variables[name]  # type: ignore[attr-defined]
            except KeyError as error:
                raise BundleError(f"sharded ERA5 variable is unavailable: {name}") from error
            if (
                variable.dimensions != ("valid_time", "latitude", "longitude")
                or variable.shape != shape
                or str(getattr(variable, "units", "")) not in EXPECTED_UNITS[name]
            ):
                raise BundleError(f"sharded ERA5 variable metadata differs: {name}")
            samples = np.ma.asarray(
                [variable[0, 0, 0], variable[-1, -1, -1]], dtype=np.float64
            ).compressed()
            if samples.size and not np.isfinite(samples).all():
                raise BundleError(f"sharded ERA5 variable sample differs: {name}")
    return tuple(
        datetime(expected_date.year, expected_date.month, expected_date.day, hour, tzinfo=UTC)
        for hour in range(24)
    )


def verify_sharded_era5_dataset(root: Path) -> Era5ShardedDataset:
    """Verify one immutable daily-NetCDF ERA5 campaign source."""

    if root.is_symlink():
        raise BundleError(f"sharded ERA5 dataset cannot be a symlink: {root}")
    root = root.resolve()
    manifest_path = root / "manifest.json"
    try:
        manifest = read_object(manifest_path)
        manifest_bytes = manifest_path.read_bytes()
    except (OSError, RecordError) as error:
        raise BundleError(f"sharded ERA5 manifest is invalid: {root}") from error
    if canonical_json(manifest) != manifest_bytes:
        raise BundleError("sharded ERA5 manifest is not canonical JSON")
    if (
        set(manifest)
        != {"bundle_id", "classification", "days", "format_version", "land_mask", "schema_id"}
        or manifest.get("format_version") != FORMAT_VERSION
        or manifest.get("schema_id") != SCHEMA_ID
        or manifest.get("classification") != "model-derived"
        or not isinstance(manifest.get("bundle_id"), str)
        or not str(manifest["bundle_id"]).startswith("sha256:")
        or SHA256.fullmatch(str(manifest["bundle_id"])[7:]) is None
    ):
        raise BundleError("sharded ERA5 manifest identity differs")
    mask_path, _ = _artifact(root, manifest.get("land_mask"), "land-mask")
    latitude, longitude, land_cells = _verify_mask(mask_path)
    records = manifest.get("days")
    if not isinstance(records, list) or not records:
        raise BundleError("sharded ERA5 day declarations differ")
    days: list[Era5Day] = []
    previous: date | None = None
    declared_files = {manifest_path, mask_path}
    for record in records:
        if not isinstance(record, dict) or set(record) != {"date", "path", "role", "sha256"}:
            raise BundleError("sharded ERA5 day declaration differs")
        try:
            day_date = date.fromisoformat(str(record["date"]))
        except ValueError as error:
            raise BundleError("sharded ERA5 day date differs") from error
        if previous is not None and day_date <= previous:
            raise BundleError("sharded ERA5 days are duplicated or reordered")
        path, digest = _artifact(root, record, "day", dated=True)
        times = _verify_day(path, day_date, latitude, longitude)
        days.append(Era5Day(day_date, path, digest, times))
        declared_files.add(path)
        previous = day_date
    actual_files = {path.resolve() for path in root.rglob("*") if path.is_file()}
    if actual_files != declared_files or any(path.is_symlink() for path in root.rglob("*")):
        raise BundleError("sharded ERA5 dataset inventory differs")
    land_mask = manifest["land_mask"]
    assert isinstance(land_mask, dict)
    expected_bundle_id = sharded_bundle_id(
        str(land_mask["sha256"]),
        tuple((day.date.isoformat(), day.sha256) for day in days),
    )
    if manifest["bundle_id"] != expected_bundle_id:
        raise BundleError("sharded ERA5 bundle ID differs")
    return Era5ShardedDataset(
        root,
        str(manifest["bundle_id"]),
        sha256_file(manifest_path),
        mask_path,
        latitude,
        longitude,
        land_cells,
        tuple(days),
    )


def sharded_bundle_id(land_mask_sha256: str, days: tuple[tuple[str, str], ...]) -> str:
    """Return the content identity for one ordered daily-NetCDF dataset."""

    if (
        SHA256.fullmatch(land_mask_sha256) is None
        or not days
        or any(not day or SHA256.fullmatch(digest) is None for day, digest in days)
    ):
        raise BundleError("sharded ERA5 bundle inputs differ")
    identity = {
        "days": [{"date": day, "sha256": digest} for day, digest in days],
        "format_version": FORMAT_VERSION,
        "land_mask_sha256": land_mask_sha256,
        "schema_id": SCHEMA_ID,
    }
    return f"sha256:{sha256_bytes(canonical_json(identity))}"


def execution_shards(
    dataset: Era5CampaignDataset, maximum_rows: int
) -> tuple[Era5ExecutionShard, ...]:
    """Create deterministic day/cell shards within the configured row bound."""

    if not isinstance(maximum_rows, int) or isinstance(maximum_rows, bool) or maximum_rows < 24:
        raise BundleError("ERA5 maximum rows per shard must be at least 24")
    cells_per_shard = maximum_rows // 24
    shards = []
    for day in dataset.days:
        day_date = getattr(day, "date", None)
        if not isinstance(day_date, date) or isinstance(day_date, datetime):
            raise BundleError("ERA5 logical day identity differs")
        for ordinal, start in enumerate(range(0, len(dataset.land_cells), cells_per_shard), 1):
            stop = min(start + cells_per_shard, len(dataset.land_cells))
            shards.append(
                Era5ExecutionShard(
                    f"{day_date.isoformat()}-{ordinal:04d}",
                    day,
                    ordinal,
                    start,
                    stop,
                    (stop - start) * 24,
                )
            )
    return tuple(shards)


def _source_batches(
    dataset: Era5CampaignDataset,
    shard: Era5ExecutionShard,
    valid_times: tuple[datetime, ...],
) -> list[tuple[tuple[tuple[int, int, float], ...], dict[str, object]]]:
    """Copy the bounded source slices while holding the NetCDF lock only for I/O."""

    try:
        import numpy as np
    except ImportError as error:
        raise BundleError("sharded ERA5 campaigns require the 'era5' extra") from error
    selected = dataset.land_cells[shard.cell_start : shard.cell_stop]
    source_longitudes = getattr(dataset, "longitude_source_indices", None)
    if source_longitudes is None:
        source_longitudes = tuple(range(len(dataset.longitude)))
    if (
        not isinstance(source_longitudes, tuple)
        or len(source_longitudes) != len(dataset.longitude)
        or sorted(source_longitudes) != list(range(len(dataset.longitude)))
    ):
        raise BundleError("ERA5 source longitude mapping differs")
    copied = []
    try:
        with _NETCDF_READ_LOCK, dataset.open_day(shard.day) as load_arrays:
            chunk_size = load_arrays.latitude_chunk_size
            if (
                not isinstance(chunk_size, int)
                or isinstance(chunk_size, bool)
                or chunk_size < 1
                or chunk_size > len(dataset.latitude)
            ):
                raise BundleError("ERA5 source latitude chunk differs")
            position = 0
            while position < len(selected):
                latitude_start = selected[position][0] // chunk_size * chunk_size
                latitude_stop = min(latitude_start + chunk_size, len(dataset.latitude))
                end = position + 1
                while end < len(selected) and selected[end][0] < latitude_stop:
                    end += 1
                cells = selected[position:end]
                arrays = load_arrays(latitude_start, latitude_stop)
                if set(arrays) != set(VARIABLES) or any(
                    getattr(arrays[name], "shape", None)
                    != (
                        len(valid_times),
                        latitude_stop - latitude_start,
                        len(dataset.longitude),
                    )
                    for name in VARIABLES
                ):
                    raise BundleError(f"ERA5 shard source slice shape differs: {shard.id}")
                latitude_indices = np.asarray(
                    [cell[0] - latitude_start for cell in cells], dtype=np.intp
                )
                longitude_indices = np.asarray(
                    [source_longitudes[cell[1]] for cell in cells], dtype=np.intp
                )
                copied.append(
                    (
                        cells,
                        {
                            name: np.ma.asarray(
                                np.ma.asarray(arrays[name])[:, latitude_indices, longitude_indices],
                                dtype=np.float64,
                            ).copy()
                            for name in VARIABLES
                        },
                    )
                )
                position = end
    except BundleError:
        raise
    except (IndexError, KeyError, OSError, TypeError, ValueError) as error:
        raise BundleError(f"ERA5 shard source slice is unavailable: {shard.id}") from error
    return copied


def _assign_reason(reasons: object, condition: object, code: int, np: object) -> None:
    reasons[(reasons == 0) & condition] = code  # type: ignore[index,operator]


def _transformed_batch(arrays: dict[str, object]) -> dict[str, object]:
    """Vectorize scientific transformations and ordered row rejection."""

    import numpy as np

    flattened: dict[str, object] = {}
    masks: dict[str, object] = {}
    for name in VARIABLES:
        array = np.ma.asarray(arrays[name], dtype=np.float64).T.reshape(-1)
        masks[name] = np.ma.getmaskarray(array)
        flattened[name] = np.asarray(array.filled(np.nan), dtype=np.float64)
    size = len(flattened["t2m"])
    reasons = np.zeros(size, dtype=np.uint8)
    for name in VARIABLES:
        missing = masks[name]
        values = flattened[name]
        _assign_reason(reasons, missing, 1, np)
        _assign_reason(reasons, (~missing) & ~np.isfinite(values), 2, np)

    air = flattened["t2m"] - 273.15
    dew = flattened["d2m"] - 273.15
    _assign_reason(reasons, dew > air, 3, np)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        humidity = 100 * np.exp(17.67 * dew / (dew + 243.5)) / np.exp(17.67 * air / (air + 243.5))
    _assign_reason(
        reasons,
        ~np.isfinite(humidity) | (humidity < -1e-9) | (humidity > 100 + 1e-9),
        4,
        np,
    )
    humidity = np.clip(humidity, 0, 100)

    with np.errstate(over="ignore", invalid="ignore"):
        wind = np.hypot(flattened["u10"], flattened["v10"])
    _assign_reason(reasons, ~np.isfinite(wind) | (wind < 0), 5, np)
    pressure = flattened["sp"] / 100
    _assign_reason(reasons, ~np.isfinite(pressure) | (pressure <= 0), 6, np)

    raw_ghi = flattened["ssrd"] / 3600
    raw_direct = flattened["fdir"] / 3600
    _assign_reason(reasons, raw_ghi < -0.001, 7, np)
    _assign_reason(reasons, raw_direct < -0.001, 8, np)
    ghi = raw_ghi.copy()
    direct = raw_direct.copy()
    statuses = np.full(size, "unchanged", dtype="<U39")
    flags = np.zeros(size, dtype=np.uint8)

    def adjustment(condition: object, status: str) -> None:
        first = condition & (flags == 0)
        repeated = condition & (flags > 0)
        statuses[first] = status
        statuses[repeated] = "combined-adjustment"
        flags[condition] += 1

    negative_ghi = ghi < 0
    ghi[negative_ghi] = 0
    adjustment(negative_ghi, "negative-ghi-numerical-zero")
    negative_direct = direct < 0
    direct[negative_direct] = 0
    adjustment(negative_direct, "negative-direct-numerical-zero")
    _assign_reason(reasons, direct - ghi > 0.001, 9, np)
    closure = direct > ghi
    direct[closure] = ghi[closure]
    adjustment(closure, "direct-closure-numerical-adjustment")
    low_ghi = ghi <= 1
    direct[low_ghi] = 0
    adjustment(low_ghi, "low-ghi-zero-direct")

    return {
        **flattened,
        "air": air,
        "dew": dew,
        "humidity": humidity,
        "wind": wind,
        "pressure": pressure,
        "raw_ghi": raw_ghi,
        "raw_direct": raw_direct,
        "ghi": ghi,
        "direct": direct,
        "reasons": reasons,
        "statuses": statuses,
    }


def _format_fixed_array(
    values: object,
    digits: int,
    *,
    fallback: Callable[[int, float], str] | None = None,
) -> tuple[object, int]:
    """Format finite binary64 values with exact scalar half-even fallback."""

    import numpy as np

    array = np.asarray(values, dtype=np.float64)
    if array.ndim != 1 or not np.all(np.isfinite(array)):
        raise BundleError("cannot serialize non-finite ERA5 value")
    scale = float(10**digits)
    with np.errstate(over="ignore", invalid="ignore"):
        scaled = np.abs(array) * scale
        fraction = scaled - np.floor(scaled)
        rounding_bound = 4 * np.abs(np.spacing(scaled))
    fast = np.isfinite(scaled) & (scaled < _BINARY64_EXACT_INTEGER_LIMIT)
    ambiguous = (~fast) | (np.abs(fraction - 0.5) <= rounding_bound)
    formatted = np.strings.mod(f"%.{digits}f", array)
    negative_zero = "-0." + "0" * digits
    formatted[formatted == negative_zero] = negative_zero[1:]
    scalar = fallback or (lambda _index, value: _fixed(value, digits))
    for index in np.flatnonzero(ambiguous):
        formatted[index] = scalar(int(index), float(array[index]))
    return formatted, int(np.count_nonzero(ambiguous))


def _projection_invariants(
    dataset: Era5CampaignDataset,
    shard: Era5ExecutionShard,
    valid_times: tuple[datetime, ...],
) -> dict[str, object]:
    """Precompute coordinate and time strings shared by every projection batch."""

    import numpy as np

    cells = dataset.land_cells[shard.cell_start : shard.cell_stop]
    longitude, _ = _format_fixed_array(
        np.asarray([dataset.longitude[cell[1]] for cell in cells]), 4
    )
    latitude, _ = _format_fixed_array(np.asarray([dataset.latitude[cell[0]] for cell in cells]), 4)
    return {
        "cells": cells,
        "end": np.asarray([value.strftime("%Y-%m-%dT%H:%M:%SZ") for value in valid_times]),
        "latitude": latitude,
        "longitude": longitude,
        "midpoint": np.asarray(
            [
                (value - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
                for value in valid_times
            ]
        ),
        "row_suffix": np.asarray([value.strftime("%Y%m%d%H") for value in valid_times]),
        "start": np.asarray(
            [(value - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ") for value in valid_times]
        ),
        "token": np.asarray(
            [
                coordinate_token(dataset.latitude[cell[0]], dataset.longitude[cell[1]])
                for cell in cells
            ]
        ),
    }


def _formatted_projection_columns(
    transformed: dict[str, object],
    accepted_indices: object,
    invariants: dict[str, object],
    cell_slice: slice,
) -> dict[str, object]:
    """Build exact string columns for one accepted, cell-major projection batch."""

    import numpy as np

    indices = np.asarray(accepted_indices, dtype=np.intp)
    cell_indices = indices // 24
    time_indices = indices % 24
    token = np.asarray(invariants["token"])[cell_slice][cell_indices]
    row_id = np.strings.add(np.strings.add("era5-global-", token), "-")
    row_id = np.strings.add(row_id, np.asarray(invariants["row_suffix"])[time_indices])

    columns: dict[str, object] = {
        "row_id": row_id,
        "start": np.asarray(invariants["start"])[time_indices],
        "midpoint": np.asarray(invariants["midpoint"])[time_indices],
        "end": np.asarray(invariants["end"])[time_indices],
        "longitude": np.asarray(invariants["longitude"])[cell_slice][cell_indices],
        "latitude": np.asarray(invariants["latitude"])[cell_slice][cell_indices],
    }
    for name, digits in (
        ("air", 6),
        ("dew", 6),
        ("wind", 6),
        ("pressure", 6),
        ("ghi", 9),
        ("direct", 9),
    ):
        columns[name], _ = _format_fixed_array(np.asarray(transformed[name])[indices], digits)

    ghi_text = np.asarray(columns["ghi"])
    direct_text = np.asarray(columns["direct"])
    rounded_ghi = ghi_text.astype(np.float64)
    rounded_direct = direct_text.astype(np.float64)
    columns["diffuse"], _ = _format_fixed_array(
        rounded_ghi - rounded_direct,
        9,
        fallback=lambda index, _value: format(
            Decimal(ghi_text[index]) - Decimal(direct_text[index]), ".9f"
        ),
    )
    fraction = np.full(len(indices), "0.000000000")
    positive = np.flatnonzero(rounded_ghi > 1)
    if len(positive):
        positive_ghi = ghi_text[positive]
        positive_direct = direct_text[positive]
        formatted, _ = _format_fixed_array(
            positive_direct.astype(np.float64) / positive_ghi.astype(np.float64),
            9,
            fallback=lambda index, _value: format(
                (Decimal(positive_direct[index]) / Decimal(positive_ghi[index])).quantize(
                    Decimal("0.000000001"), rounding=ROUND_HALF_EVEN
                ),
                ".9f",
            ),
        )
        fraction[positive] = formatted
    columns["fraction"] = fraction
    return columns


def _arrow_projections(columns: dict[str, object]) -> dict[str, object]:
    """Create four projection tables from one set of shared Arrow string arrays."""

    import numpy as np
    import pyarrow as pa

    shared = {
        name: pa.array(np.asarray(value), type=pa.string())
        for name, value in columns.items()
        if name != "direct"
    }
    row_count = len(shared["row_id"])
    legacy_pressure = pa.array(np.full(row_count, "1010"), type=pa.string())
    legacy_fraction = pa.array(np.full(row_count, "0.8"), type=pa.string())

    def table(names: tuple[str, ...], arrays: tuple[object, ...]) -> object:
        return pa.Table.from_arrays(arrays, names=names)

    base_names = BASE_HEADER
    modern_arrays = (
        shared["row_id"],
        shared["air"],
        shared["dew"],
        shared["wind"],
        shared["ghi"],
        shared["midpoint"],
        shared["longitude"],
        shared["latitude"],
        shared["pressure"],
        shared["fraction"],
    )
    return {
        "legacy": table(
            base_names,
            (
                *modern_arrays[:5],
                shared["start"],
                *modern_arrays[6:8],
                legacy_pressure,
                legacy_fraction,
            ),
        ),
        "modern": table(base_names, modern_arrays),
        "julia": table(JULIA_HEADER, (*modern_arrays, shared["diffuse"])),
        "pywbgt": table(
            PYWBGT_HEADER,
            (
                *modern_arrays[:5],
                shared["end"],
                *modern_arrays[6:],
                shared["start"],
            ),
        ),
    }


def _write_arrow_csv(projection: object, stream: object, write_options: object) -> None:
    import pyarrow.csv as pa_csv

    pa_csv.write_csv(projection, stream, write_options=write_options)


def materialize_target_shards(
    dataset: Era5CampaignDataset, shard: Era5ExecutionShard, output: Path
) -> MaterializedShard:
    """Vectorize one ERA5 shard directly into its container-ready CSV projections."""

    total_started = perf_counter_ns()
    timings = {
        "coverage_validation_ns": 0,
        "csv_close_ns": 0,
        "csv_setup_ns": 0,
        "csv_write_ns": 0,
        "identity_finalize_ns": 0,
        "invariant_preparation_ns": 0,
        "numeric_formatting_ns": 0,
        "projection_assembly_ns": 0,
        "source_read_ns": 0,
        "vector_transform_ns": 0,
        "workload_hash_chmod_ns": 0,
    }
    valid_times = getattr(shard.day, "times", None)
    if (
        not isinstance(valid_times, tuple)
        or len(valid_times) != 24
        or any(not isinstance(value, datetime) for value in valid_times)
    ):
        raise BundleError(f"ERA5 shard time view differs: {shard.id}")
    try:
        import numpy as np
        import pyarrow.csv as pa_csv
    except ImportError as error:
        raise BundleError("sharded ERA5 campaigns require the 'era5' extra") from error
    phase_started = perf_counter_ns()
    batches = _source_batches(dataset, shard, valid_times)
    timings["source_read_ns"] = perf_counter_ns() - phase_started
    phase_started = perf_counter_ns()
    invariants = _projection_invariants(dataset, shard, valid_times)
    timings["invariant_preparation_ns"] = perf_counter_ns() - phase_started
    paths = {name: output / f"{name}.csv" for name in _PROJECTION_HEADERS}
    row_digest = hashlib.sha256()
    rejected = Counter[str]()
    accepted = 0
    stack = ExitStack()
    stack_closed = False
    try:
        phase_started = perf_counter_ns()
        output.mkdir(parents=True)
        output.chmod(0o777)
        streams = {name: stack.enter_context(path.open("xb")) for name, path in paths.items()}
        for name, header in _PROJECTION_HEADERS.items():
            streams[name].write((",".join(header) + "\n").encode("ascii"))
        write_options = pa_csv.WriteOptions(include_header=False, quoting_style="none")
        timings["csv_setup_ns"] = perf_counter_ns() - phase_started
        try:
            cell_cursor = 0
            for cells, arrays in batches:
                if tuple(invariants["cells"][cell_cursor : cell_cursor + len(cells)]) != cells:  # type: ignore[index]
                    raise BundleError(f"ERA5 shard cell ordering differs: {shard.id}")
                for start in range(0, len(cells), _PROJECTION_BATCH_CELLS):
                    stop = min(start + _PROJECTION_BATCH_CELLS, len(cells))
                    batch_arrays = {name: value[:, start:stop] for name, value in arrays.items()}  # type: ignore[index]
                    phase_started = perf_counter_ns()
                    transformed = _transformed_batch(batch_arrays)
                    timings["vector_transform_ns"] += perf_counter_ns() - phase_started
                    reasons = transformed["reasons"]
                    for code, count in zip(
                        *np.unique(reasons[reasons != 0], return_counts=True), strict=True
                    ):
                        rejected[_REJECTION_REASONS[int(code)]] += int(count)
                    accepted_indices = np.flatnonzero(reasons == 0)
                    phase_started = perf_counter_ns()
                    columns = _formatted_projection_columns(
                        transformed,
                        accepted_indices,
                        invariants,
                        slice(cell_cursor + start, cell_cursor + stop),
                    )
                    timings["numeric_formatting_ns"] += perf_counter_ns() - phase_started
                    row_ids = np.asarray(columns["row_id"])
                    if len(row_ids):
                        row_digest.update(("\n".join(row_ids.tolist()) + "\n").encode("ascii"))
                    accepted += len(row_ids)
                    phase_started = perf_counter_ns()
                    projections = _arrow_projections(columns)
                    timings["projection_assembly_ns"] += perf_counter_ns() - phase_started
                    phase_started = perf_counter_ns()
                    for name, projection in projections.items():
                        _write_arrow_csv(projection, streams[name], write_options)
                    timings["csv_write_ns"] += perf_counter_ns() - phase_started
                cell_cursor += len(cells)
            if cell_cursor != len(invariants["cells"]):  # type: ignore[arg-type]
                raise BundleError(f"ERA5 shard cell coverage differs: {shard.id}")
        finally:
            phase_started = perf_counter_ns()
            stack.close()
            stack_closed = True
            timings["csv_close_ns"] = perf_counter_ns() - phase_started
    except BaseException:
        if not stack_closed:
            phase_started = perf_counter_ns()
            stack.close()
            timings["csv_close_ns"] = perf_counter_ns() - phase_started
        shutil.rmtree(output, ignore_errors=True)
        raise
    try:
        phase_started = perf_counter_ns()
        rejected_rows = sum(rejected.values())
        if accepted < 1 or accepted + rejected_rows != shard.candidate_rows:
            raise BundleError(f"ERA5 shard normalization coverage differs: {shard.id}")
        timings["coverage_validation_ns"] = perf_counter_ns() - phase_started
        phase_started = perf_counter_ns()
        projections = {
            name: TargetShard(path, accepted, sha256_file(path)) for name, path in paths.items()
        }
        for path in paths.values():
            path.chmod(0o444)
        timings["workload_hash_chmod_ns"] = perf_counter_ns() - phase_started
        phase_started = perf_counter_ns()
        rejection_counts = dict(sorted(rejected.items()))
        row_ids_sha256 = row_digest.hexdigest()
        materialization_sha256 = sha256_bytes(
            canonical_json(
                {
                    "accepted_rows": accepted,
                    "rejected_rows": rejected_rows,
                    "rejection_counts": rejection_counts,
                    "row_ids_sha256": row_ids_sha256,
                    "workloads": {
                        name: value.sha256 for name, value in sorted(projections.items())
                    },
                }
            )
        )
        timings["identity_finalize_ns"] = perf_counter_ns() - phase_started
    except BaseException:
        shutil.rmtree(output, ignore_errors=True)
        raise
    timings["total_ns"] = perf_counter_ns() - total_started
    return MaterializedShard(
        accepted,
        rejected_rows,
        row_ids_sha256,
        rejection_counts,
        materialization_sha256,
        {target: projections[projection] for target, projection in _PROJECTION_TARGETS.items()},
        timings,
    )


class Era5ShardedAdapter:
    """Common ERA5 implementation of the generic sharded campaign contract."""

    configuration_variant = "era5"
    process_safe_materialization = True

    def __init__(self, schema_id: str, verifier: Callable[[Path], Era5CampaignDataset]) -> None:
        self.schema_id = schema_id
        self._verifier = verifier

    def verify_dataset(self, root: Path) -> Era5CampaignDataset:
        dataset = self._verifier(root)
        return self._dataset(dataset)

    def dataset_identity(self, dataset: object) -> dict[str, object]:
        value = self._dataset(dataset)
        return {
            "bundle_id": value.bundle_id,
            "manifest_sha256": value.manifest_sha256,
            "schema_id": self.schema_id,
            "source_path": str(value.root),
        }

    def select_dataset(self, dataset: object, start: date, end: date) -> Era5CampaignDataset:
        value = self._dataset(dataset)
        selected = tuple(
            day for day in value.days if start <= getattr(day, "date", date.min) <= end
        )
        expected_days = (end - start).days + 1
        if (
            len(selected) != expected_days
            or getattr(selected[0], "date", None) != start
            or getattr(selected[-1], "date", None) != end
        ):
            raise BundleError("ERA5 campaign date range is unavailable or incomplete")
        return replace(value, days=selected)  # type: ignore[arg-type,return-value]

    def execution_shards(self, dataset: object, maximum_rows: int) -> tuple[object, ...]:
        return execution_shards(self._dataset(dataset), maximum_rows)

    def shard_id(self, shard: object) -> str:
        return self._shard(shard).id

    def shard_partition(self, shard: object) -> str:
        day_date = getattr(self._shard(shard).day, "date", None)
        if not isinstance(day_date, date):
            raise BundleError("ERA5 logical day identity differs")
        return day_date.isoformat()

    def shard_ordinal(self, shard: object) -> int:
        return self._shard(shard).ordinal

    def shard_record(self, shard: object) -> dict[str, object]:
        value = self._shard(shard)
        day_date = getattr(value.day, "date", None)
        if not isinstance(day_date, date):
            raise BundleError("ERA5 logical day identity differs")
        return {
            "candidate_rows": value.candidate_rows,
            "cell_start": value.cell_start,
            "cell_stop": value.cell_stop,
            "date": day_date.isoformat(),
            "id": value.id,
            "ordinal": value.ordinal,
        }

    def materialize_target_shards(
        self, dataset: object, shard: object, output: Path
    ) -> MaterializedShard:
        return materialize_target_shards(self._dataset(dataset), self._shard(shard), output)

    @staticmethod
    def _shard(shard: object) -> Era5ExecutionShard:
        if not isinstance(shard, Era5ExecutionShard):
            raise BundleError("sharded ERA5 execution shard type differs")
        return shard

    def _dataset(self, dataset: object) -> Era5CampaignDataset:
        if getattr(dataset, "schema_id", None) != self.schema_id:
            raise BundleError("ERA5 campaign dataset type differs")
        return dataset  # type: ignore[return-value]


ADAPTER = Era5ShardedAdapter(SCHEMA_ID, verify_sharded_era5_dataset)
