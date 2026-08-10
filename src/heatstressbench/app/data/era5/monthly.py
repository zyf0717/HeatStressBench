"""Logical daily shards over completed monthly global ERA5 acquisitions."""

from __future__ import annotations

import calendar
import re
import shutil
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from heatstressbench.app.data.era5.core import EXPECTED_UNITS, NETCDF_NAMES, VARIABLES
from heatstressbench.app.data.era5.global_source import (
    VerifiedEra5Acquisition,
    verify_global_era5_acquisition,
)
from heatstressbench.app.data.era5.sharded import (
    Era5ArrayLoader,
    Era5ShardedAdapter,
    _latitude_chunk_size,
    _open_netcdf,
)
from heatstressbench.errors import BundleError, RecordError
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json,
    read_object,
    sha256_bytes,
    sha256_file,
)

SCHEMA_ID = "hsb-wbgt-era5-global-hourly-monthly-v2"
FORMAT_VERSION = 2
INSTANTANEOUS = tuple(NETCDF_NAMES[name] for name in VARIABLES["instantaneous"])
ACCUMULATED = tuple(NETCDF_NAMES[name] for name in VARIABLES["accumulated"])
CONTENT_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")


def _periods_between(start: date, end: date) -> frozenset[tuple[int, int]]:
    result = set()
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        result.add((year, month))
        month = 1 if month == 12 else month + 1
        year += 1 if month == 1 else 0
    return frozenset(result)


@dataclass(frozen=True, slots=True)
class Era5MonthlyFiles:
    month: int
    instantaneous: Path
    accumulated: Path


@dataclass(frozen=True, slots=True)
class Era5MonthlyDay:
    date: date
    files: Era5MonthlyFiles
    time_start: int
    times: tuple[datetime, ...]


@dataclass(frozen=True, slots=True)
class Era5MonthlyDataset:
    root: Path
    bundle_id: str
    manifest_sha256: str
    acquisition: VerifiedEra5Acquisition
    latitude: tuple[float, ...]
    longitude: tuple[float, ...]
    longitude_source_indices: tuple[int, ...]
    land_cells: tuple[tuple[int, int, float], ...]
    days: tuple[Era5MonthlyDay, ...]

    @property
    def schema_id(self) -> str:
        return SCHEMA_ID

    @contextmanager
    def open_day(self, day: object):
        if not isinstance(day, Era5MonthlyDay):
            raise BundleError("monthly ERA5 source day type differs")
        start = day.time_start
        stop = start + 24
        with (
            _open_netcdf(day.files.instantaneous) as instantaneous,  # type: ignore[attr-defined]
            _open_netcdf(day.files.accumulated) as accumulated,  # type: ignore[attr-defined]
        ):
            variables = tuple(
                instantaneous.variables[name]
                for name in INSTANTANEOUS  # type: ignore[attr-defined]
            ) + tuple(accumulated.variables[name] for name in ACCUMULATED)  # type: ignore[attr-defined]
            yield Era5ArrayLoader(
                _latitude_chunk_size(variables, len(self.latitude)),
                lambda latitude_start, latitude_stop: {
                    **{
                        name: instantaneous.variables[name][  # type: ignore[attr-defined]
                            start:stop, latitude_start:latitude_stop, :
                        ]
                        for name in INSTANTANEOUS
                    },
                    **{
                        name: accumulated.variables[name][  # type: ignore[attr-defined]
                            start:stop, latitude_start:latitude_stop, :
                        ]
                        for name in ACCUMULATED
                    },
                },
            )


@dataclass(frozen=True, slots=True)
class Era5MonthlyBundleSummary:
    output: Path
    bundle_id: str
    year: int
    day_count: int
    land_cell_count: int
    source_bytes: int


def _bundle_id(content_id: str) -> str:
    identity = {
        "acquisition_content_id": content_id,
        "format_version": FORMAT_VERSION,
        "schema_id": SCHEMA_ID,
    }
    return f"sha256:{sha256_bytes(canonical_json(identity))}"


def _land_grid(
    path: Path,
) -> tuple[
    tuple[float, ...],
    tuple[float, ...],
    tuple[int, ...],
    tuple[tuple[int, int, float], ...],
]:
    try:
        import numpy as np
    except ImportError as error:
        raise BundleError("monthly ERA5 runs require the 'era5' extra") from error
    with _open_netcdf(path) as source:  # type: ignore[attr-defined]
        try:
            latitude_values = np.asarray(source.variables["latitude"][:], dtype=np.float64)  # type: ignore[attr-defined]
            longitude_values = np.asarray(source.variables["longitude"][:], dtype=np.float64)  # type: ignore[attr-defined]
            variable = source.variables["lsm"]  # type: ignore[attr-defined]
            values = np.ma.asarray(variable[0, :, :], dtype=np.float64)
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise BundleError("monthly ERA5 land mask is malformed") from error
        if (
            latitude_values.ndim != 1
            or longitude_values.ndim != 1
            or latitude_values.size < 1
            or longitude_values.size < 1
            or not np.isfinite(latitude_values).all()
            or not np.isfinite(longitude_values).all()
            or (latitude_values.size > 1 and not bool((np.diff(latitude_values) < 0).all()))
            or (longitude_values.size > 1 and not bool((np.diff(longitude_values) > 0).all()))
        ):
            raise BundleError("monthly ERA5 coordinate grid differs")
        normalized = np.where(longitude_values >= 180, longitude_values - 360, longitude_values)
        source_indices = tuple(int(index) for index in np.argsort(normalized, kind="stable"))
        longitude = tuple(float(normalized[index]) for index in source_indices)
        latitude = tuple(float(value) for value in latitude_values)
        if (
            longitude[0] < -180
            or longitude[-1] >= 180
            or (len(longitude) > 1 and not bool((np.diff(longitude) > 0).all()))
        ):
            raise BundleError("monthly ERA5 longitude grid differs")
        values = values[:, source_indices]
        if (
            variable.dimensions
            not in {
                ("valid_time", "latitude", "longitude"),
                ("time", "latitude", "longitude"),
            }
            or variable.shape != (1, len(latitude), len(longitude))
            or str(getattr(variable, "units", "")) not in EXPECTED_UNITS["lsm"]
            or np.ma.getmaskarray(values).any()
            or not np.isfinite(values).all()
            or bool(((values < 0) | (values > 1)).any())
        ):
            raise BundleError("monthly ERA5 land mask differs")
        cells = tuple(
            (lat_index, lon_index, float(values[lat_index, lon_index]))
            for lat_index in range(len(latitude))
            for lon_index in range(len(longitude))
            if values[lat_index, lon_index] > 0.5
        )
    if not cells:
        raise BundleError("monthly ERA5 land mask selects no cells")
    return latitude, longitude, source_indices, cells


def _days(acquisition: VerifiedEra5Acquisition) -> tuple[Era5MonthlyDay, ...]:
    result = []
    periods = acquisition.periods or frozenset((acquisition.year, month) for month in range(1, 13))
    for year, month in sorted(periods):
        files = Era5MonthlyFiles(
            month,
            acquisition.artifacts[f"raw/{year}/{month:02d}/instantaneous.nc"],
            acquisition.artifacts[f"raw/{year}/{month:02d}/accumulated.nc"],
        )
        for day_number in range(1, calendar.monthrange(year, month)[1] + 1):
            day_date = date(year, month, day_number)
            result.append(
                Era5MonthlyDay(
                    day_date,
                    files,
                    (day_number - 1) * 24,
                    tuple(
                        datetime(
                            year,
                            month,
                            day_number,
                            hour,
                            tzinfo=UTC,
                        )
                        for hour in range(24)
                    ),
                )
            )
    return tuple(result)


def verify_monthly_era5_dataset(
    root: Path,
    *,
    acquisition_root: Path | None = None,
    start: date | None = None,
    end: date | None = None,
) -> Era5MonthlyDataset:
    """Verify a lightweight monthly-source descriptor and its acquisition."""

    if (start is None) != (end is None) or (start is not None and end is not None and start > end):
        raise BundleError("monthly ERA5 date range is invalid")

    if root.is_symlink():
        raise BundleError(f"monthly ERA5 dataset cannot be a symlink: {root}")
    root = root.resolve()
    manifest_path = root / "manifest.json"
    try:
        manifest = read_object(manifest_path)
        manifest_bytes = manifest_path.read_bytes()
    except (OSError, RecordError) as error:
        raise BundleError(f"monthly ERA5 manifest is invalid: {root}") from error
    source = manifest.get("source")
    if (
        canonical_json(manifest) != manifest_bytes
        or set(manifest) != {"bundle_id", "classification", "format_version", "schema_id", "source"}
        or manifest.get("format_version") != FORMAT_VERSION
        or manifest.get("schema_id") != SCHEMA_ID
        or manifest.get("classification") != "model-derived"
        or not isinstance(source, dict)
        or set(source) != {"content_id", "date_from", "date_to", "kind"}
        or source.get("kind") != "era5-global-acquisition"
        or not isinstance(source.get("content_id"), str)
        or CONTENT_ID.fullmatch(str(source["content_id"])) is None
        or re.fullmatch(r"\d{4}-\d{2}", str(source.get("date_from"))) is None
        or re.fullmatch(r"\d{4}-\d{2}", str(source.get("date_to"))) is None
    ):
        raise BundleError("monthly ERA5 manifest identity differs")
    if acquisition_root is None:
        raise BundleError(f"monthly ERA5 acquisition is required: {source['content_id']}")
    acquisition = verify_global_era5_acquisition(
        acquisition_root,
        periods=(_periods_between(start, end) if start is not None and end is not None else None),
    )
    available = sorted(acquisition.periods)
    if (
        not available
        or source.get("date_from") != f"{available[0][0]:04d}-{available[0][1]:02d}"
        or source.get("date_to") != f"{available[-1][0]:04d}-{available[-1][1]:02d}"
        or acquisition.content_id != source.get("content_id")
        or manifest.get("bundle_id") != _bundle_id(acquisition.content_id)
    ):
        raise BundleError("monthly ERA5 source identity differs")
    actual_files = {path.resolve() for path in root.rglob("*") if path.is_file()}
    if actual_files != {manifest_path} or any(path.is_symlink() for path in root.rglob("*")):
        raise BundleError("monthly ERA5 dataset inventory differs")
    latitude, longitude, source_indices, land_cells = _land_grid(
        acquisition.artifacts["raw/static/land-sea-mask.nc"]
    )
    return Era5MonthlyDataset(
        root,
        str(manifest["bundle_id"]),
        sha256_file(manifest_path),
        acquisition,
        latitude,
        longitude,
        source_indices,
        land_cells,
        _days(acquisition),
    )


def verify_selected_monthly_era5_dataset(
    root: Path, acquisition_root: Path, start: date, end: date
) -> Era5MonthlyDataset:
    """Verify only source payloads that can affect the selected date range."""

    return verify_monthly_era5_dataset(
        root, acquisition_root=acquisition_root, start=start, end=end
    )


def _summary(dataset: Era5MonthlyDataset) -> Era5MonthlyBundleSummary:
    return Era5MonthlyBundleSummary(
        dataset.root,
        dataset.bundle_id,
        dataset.acquisition.year,
        len(dataset.days),
        len(dataset.land_cells),
        dataset.acquisition.total_bytes,
    )


def _write_monthly_era5_bundle(
    acquisition: VerifiedEra5Acquisition, output: Path
) -> Era5MonthlyDataset:
    if output.exists() or output.is_symlink():
        raise BundleError(f"monthly ERA5 output already exists: {output}")
    periods = sorted(acquisition.periods)
    if not periods:
        raise BundleError("monthly ERA5 acquisition contains no calendar months")
    manifest = {
        "bundle_id": _bundle_id(acquisition.content_id),
        "classification": "model-derived",
        "format_version": FORMAT_VERSION,
        "schema_id": SCHEMA_ID,
        "source": {
            "content_id": acquisition.content_id,
            "kind": "era5-global-acquisition",
            "date_from": f"{periods[0][0]:04d}-{periods[0][1]:02d}",
            "date_to": f"{periods[-1][0]:04d}-{periods[-1][1]:02d}",
        },
    }
    output = output.absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.mkdir()
    try:
        manifest_path = output / "manifest.json"
        atomic_write(manifest_path, canonical_json(manifest))
        latitude, longitude, source_indices, land_cells = _land_grid(
            acquisition.artifacts["raw/static/land-sea-mask.nc"]
        )
        return Era5MonthlyDataset(
            output,
            str(manifest["bundle_id"]),
            sha256_file(manifest_path),
            acquisition,
            latitude,
            longitude,
            source_indices,
            land_cells,
            _days(acquisition),
        )
    except BaseException:
        shutil.rmtree(output, ignore_errors=True)
        raise


def build_monthly_era5_bundle(source: Path, output: Path) -> Era5MonthlyBundleSummary:
    """Create a manifest-only run dataset over one completed acquisition."""

    return _summary(_write_monthly_era5_bundle(verify_global_era5_acquisition(source), output))


def prepare_monthly_era5_bundle(
    source: Path, output: Path, start: date | None, end: date | None
) -> Era5MonthlyDataset:
    """Build a run descriptor while retaining its verified source dataset."""

    if (start is None) != (end is None) or (start is not None and end is not None and start > end):
        raise BundleError("monthly ERA5 date range is invalid")
    acquisition = verify_global_era5_acquisition(
        source,
        periods=(_periods_between(start, end) if start is not None and end is not None else None),
    )
    if (
        start is not None
        and end is not None
        and any((day.year, day.month) not in acquisition.periods for day in (start, end))
    ):
        raise BundleError("monthly ERA5 date range is unavailable or incomplete")
    dataset = _write_monthly_era5_bundle(acquisition, output)
    return (
        ADAPTER.select_dataset(dataset, start, end)
        if start is not None and end is not None
        else dataset
    )


def verify_monthly_era5_bundle(root: Path, acquisition_root: Path) -> Era5MonthlyBundleSummary:
    """Verify and summarize one manifest-only monthly run dataset."""

    return _summary(verify_monthly_era5_dataset(root, acquisition_root=acquisition_root))


ADAPTER = Era5ShardedAdapter(
    SCHEMA_ID, verify_monthly_era5_dataset, verify_selected_monthly_era5_dataset
)
