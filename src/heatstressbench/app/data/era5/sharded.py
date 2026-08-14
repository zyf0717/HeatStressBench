"""Verified daily-NetCDF views for memory-bounded global ERA5 runs."""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Protocol

from heatstressbench.app.data.era5.core import (
    EXPECTED_UNITS,
)
from heatstressbench.app.data.sharded import MaterializedShard
from heatstressbench.app.targets.registry import profiles as target_profiles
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
    profile.id: "modern" if profile.projection == "base" else profile.projection
    for profile in target_profiles()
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


class Era5RunDataset(Protocol):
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
        raise BundleError("sharded ERA5 runs require the 'era5' extra") from error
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
        raise BundleError("sharded ERA5 runs require the 'era5' extra") from error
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
        raise BundleError("sharded ERA5 runs require the 'era5' extra") from error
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
    """Verify one immutable daily-NetCDF ERA5 run source."""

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
        not {"bundle_id", "classification", "days", "format_version", "land_mask", "schema_id"}
        <= set(manifest)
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
        if not isinstance(record, dict) or not {"date", "path", "role", "sha256"} <= set(record):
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


def execution_shards(dataset: Era5RunDataset, maximum_rows: int) -> tuple[Era5ExecutionShard, ...]:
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


def _write_arrow_csv(projection: object, stream: object, write_options: object) -> None:
    from heatstressbench.app.data.era5.materialization import _write_arrow_csv as write

    write(projection, stream, write_options)


def _formatted_projection_columns(
    transformed: dict[str, object],
    accepted_indices: object,
    invariants: dict[str, object],
    cell_slice: slice,
    projection_names: frozenset[str],
    wind_heights: frozenset[int] = frozenset({10}),
) -> dict[str, object]:
    from heatstressbench.app.data.era5.materialization import (
        _formatted_projection_columns as format_columns,
    )

    return format_columns(
        transformed,
        accepted_indices,
        invariants,
        cell_slice,
        projection_names,
        wind_heights,
    )


def _arrow_projections(
    columns: dict[str, object], projection_names: frozenset[str]
) -> dict[str, object]:
    from heatstressbench.app.data.era5.materialization import _arrow_projections as project

    return project(columns, projection_names)


def _source_batches(
    dataset: Era5RunDataset,
    shard: Era5ExecutionShard,
    valid_times: tuple[datetime, ...],
) -> list[tuple[tuple[tuple[int, int, float], ...], dict[str, object]]]:
    from heatstressbench.app.data.era5.materialization import _source_batches as load

    return load(dataset, shard, valid_times)


def _transformed_batch(arrays: dict[str, object]) -> dict[str, object]:
    from heatstressbench.app.data.era5.materialization import _transformed_batch as transform

    return transform(arrays)


def _format_fixed_array(
    values: object,
    digits: int,
    *,
    fallback: Callable[[int, float], str] | None = None,
) -> tuple[object, int]:
    from heatstressbench.app.data.era5.materialization import _format_fixed_array as format_values

    return format_values(values, digits, fallback=fallback)


def materialize_target_shards(
    dataset: Era5RunDataset,
    shard: Era5ExecutionShard,
    output: Path,
    targets: tuple[str, ...] | None = None,
    wind_heights: Mapping[str, object] | None = None,
) -> MaterializedShard:
    """Vectorize one ERA5 shard directly into its container-ready CSV projections."""

    from heatstressbench.app.data.era5.materialization import (
        materialize_target_shards as materialize,
    )

    return materialize(dataset, shard, output, targets, wind_heights)


class Era5ShardedAdapter:
    """Common ERA5 implementation of the generic sharded run contract."""

    configuration_variant = "era5"
    process_safe_materialization = True
    result_format = "parquet"

    def __init__(
        self,
        schema_id: str,
        verifier: Callable[[Path], Era5RunDataset],
        selected_verifier: Callable[[Path, date, date], Era5RunDataset] | None = None,
    ) -> None:
        self.schema_id = schema_id
        self._verifier = verifier
        self._selected_verifier = selected_verifier

    def verify_dataset(self, root: Path, external_source: Path | None = None) -> Era5RunDataset:
        if external_source is not None:
            if self._selected_verifier is None:
                raise BundleError("ERA5 dataset does not accept an external source")
            dataset = self._verifier(root, acquisition_root=external_source)
        else:
            dataset = self._verifier(root)
        return self._dataset(dataset)

    def verify_selected_dataset(
        self,
        root: Path,
        start: date,
        end: date,
        external_source: Path | None = None,
    ) -> Era5RunDataset:
        if self._selected_verifier is None:
            return self.select_dataset(self.verify_dataset(root, external_source), start, end)
        dataset = self._dataset(
            self._selected_verifier(root, external_source, start, end)
            if external_source is not None
            else self._selected_verifier(root, start, end)
        )
        return self.select_dataset(dataset, start, end)

    def dataset_identity(self, dataset: object) -> dict[str, object]:
        value = self._dataset(dataset)
        return {
            "bundle_id": value.bundle_id,
            "manifest_sha256": value.manifest_sha256,
            "schema_id": self.schema_id,
            "source_path": str(value.root),
        }

    def select_dataset(self, dataset: object, start: date, end: date) -> Era5RunDataset:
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
            raise BundleError("ERA5 run date range is unavailable or incomplete")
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
        self,
        dataset: object,
        shard: object,
        output: Path,
        targets: tuple[str, ...] | None = None,
        wind_heights: Mapping[str, object] | None = None,
    ) -> MaterializedShard:
        return materialize_target_shards(
            self._dataset(dataset), self._shard(shard), output, targets, wind_heights
        )

    @staticmethod
    def _shard(shard: object) -> Era5ExecutionShard:
        if not isinstance(shard, Era5ExecutionShard):
            raise BundleError("sharded ERA5 execution shard type differs")
        return shard

    def _dataset(self, dataset: object) -> Era5RunDataset:
        if getattr(dataset, "schema_id", None) != self.schema_id:
            raise BundleError("ERA5 run dataset type differs")
        return dataset  # type: ignore[return-value]


ADAPTER = Era5ShardedAdapter(SCHEMA_ID, verify_sharded_era5_dataset)
