"""Verified daily-NetCDF views for memory-bounded global ERA5 campaigns."""

from __future__ import annotations

import csv
import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

from heatstressbench.app.data.era5 import (
    DATA_HEADER,
    EXPECTED_UNITS,
    RowRejection,
    _fixed,
    coordinate_token,
    derived_relative_humidity,
    normalize_radiation,
)
from heatstressbench.app.data.sharded import CanonicalShard, TargetShard
from heatstressbench.app.wbgt.realistic import BASE_HEADER, JULIA_HEADER, PYWBGT_HEADER, TARGETS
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


@dataclass(frozen=True, slots=True)
class Era5ExecutionShard:
    id: str
    day: Era5Day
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
    dataset: Era5ShardedDataset, maximum_rows: int
) -> tuple[Era5ExecutionShard, ...]:
    """Create deterministic day/cell shards within the configured row bound."""

    if not isinstance(maximum_rows, int) or isinstance(maximum_rows, bool) or maximum_rows < 24:
        raise BundleError("ERA5 maximum rows per shard must be at least 24")
    cells_per_shard = maximum_rows // 24
    shards = []
    for day in dataset.days:
        for ordinal, start in enumerate(range(0, len(dataset.land_cells), cells_per_shard), 1):
            stop = min(start + cells_per_shard, len(dataset.land_cells))
            shards.append(
                Era5ExecutionShard(
                    f"{day.date.isoformat()}-{ordinal:04d}",
                    day,
                    ordinal,
                    start,
                    stop,
                    (stop - start) * 24,
                )
            )
    return tuple(shards)


def _source_value(value: object) -> float:
    if bool(getattr(value, "mask", False)):
        raise RowRejection("missing-source-value")
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise RowRejection("missing-source-value") from error
    if not math.isfinite(result):
        raise RowRejection("non-finite-source-value")
    return result


def materialize_canonical_shard(
    dataset: Era5ShardedDataset, shard: Era5ExecutionShard, output: Path
) -> CanonicalShard:
    """Normalize one logical ERA5 shard into a bounded transient canonical CSV."""

    output.parent.mkdir(parents=True, exist_ok=True)
    selected = dataset.land_cells[shard.cell_start : shard.cell_stop]
    row_digest = hashlib.sha256()
    rejected = Counter[str]()
    accepted = 0
    try:
        stream = output.open("x", encoding="ascii", newline="")
    except OSError as error:
        raise BundleError(f"ERA5 transient shard cannot be created: {output}") from error
    try:
        with stream, _open_netcdf(shard.day.path) as source:  # type: ignore[attr-defined]
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(DATA_HEADER)
            position = 0
            while position < len(selected):
                lat_index = selected[position][0]
                end = position + 1
                while end < len(selected) and selected[end][0] == lat_index:
                    end += 1
                try:
                    arrays = {
                        name: source.variables[name][:, lat_index, :]  # type: ignore[attr-defined]
                        for name in VARIABLES
                    }
                except (IndexError, KeyError, OSError) as error:
                    raise BundleError(
                        f"ERA5 shard source slice is unavailable: {shard.id}"
                    ) from error
                latitude = dataset.latitude[lat_index]
                for _, lon_index, land_fraction in selected[position:end]:
                    longitude = dataset.longitude[lon_index]
                    token = coordinate_token(latitude, longitude)
                    grid_cell_id = f"global-{token}"
                    for time_index, valid_time in enumerate(shard.day.times):
                        row_id = f"era5-global-{token}-{valid_time:%Y%m%d%H}"
                        try:
                            t2m = _source_value(arrays["t2m"][time_index, lon_index])
                            d2m = _source_value(arrays["d2m"][time_index, lon_index])
                            u10 = _source_value(arrays["u10"][time_index, lon_index])
                            v10 = _source_value(arrays["v10"][time_index, lon_index])
                            sp = _source_value(arrays["sp"][time_index, lon_index])
                            ssrd = _source_value(arrays["ssrd"][time_index, lon_index])
                            fdir = _source_value(arrays["fdir"][time_index, lon_index])
                            air = t2m - 273.15
                            dew = d2m - 273.15
                            humidity = derived_relative_humidity(air, dew)
                            wind = math.hypot(u10, v10)
                            if not math.isfinite(wind) or wind < 0:
                                raise RowRejection("invalid-wind-speed")
                            pressure = sp / 100
                            if not math.isfinite(pressure) or pressure <= 0:
                                raise RowRejection("nonpositive-pressure")
                            radiation = normalize_radiation(ssrd / 3600, fdir / 3600)
                        except RowRejection as error:
                            rejected[error.reason_code] += 1
                            continue
                        ghi_text = _fixed(radiation.ghi_w_m2, 9)
                        direct_text = _fixed(radiation.direct_horizontal_w_m2, 9)
                        diffuse_text = format(Decimal(ghi_text) - Decimal(direct_text), ".9f")
                        fraction_text = (
                            "0.000000000"
                            if Decimal(ghi_text) <= 1
                            else format(
                                (Decimal(direct_text) / Decimal(ghi_text)).quantize(
                                    Decimal("0.000000001"), rounding=ROUND_HALF_EVEN
                                ),
                                ".9f",
                            )
                        )
                        start = valid_time - timedelta(hours=1)
                        midpoint = valid_time - timedelta(minutes=30)
                        fields = (
                            row_id,
                            "global",
                            grid_cell_id,
                            start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            valid_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            midpoint.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            _fixed(longitude, 4),
                            _fixed(latitude, 4),
                            _fixed(land_fraction, 6),
                            _fixed(air, 6),
                            _fixed(dew, 6),
                            _fixed(humidity, 6),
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
                            fraction_text,
                            radiation.status,
                        )
                        writer.writerow(fields)
                        row_digest.update((row_id + "\n").encode("ascii"))
                        accepted += 1
                position = end
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    if accepted < 1 or accepted + sum(rejected.values()) != shard.candidate_rows:
        output.unlink(missing_ok=True)
        raise BundleError(f"ERA5 shard normalization coverage differs: {shard.id}")
    return CanonicalShard(
        output,
        accepted,
        sum(rejected.values()),
        sha256_file(output),
        row_digest.hexdigest(),
        dict(sorted(rejected.items())),
    )


def project_target_shard(source: CanonicalShard, output: Path, target: str) -> TargetShard:
    """Stream one canonical shard into a target CSV while retaining ERA5 row IDs."""

    if target not in TARGETS:
        raise BundleError(f"unknown ERA5 campaign target: {target}")
    header = (
        JULIA_HEADER
        if target == "heatstress-jl"
        else PYWBGT_HEADER
        if target == "pywbgt"
        else BASE_HEADER
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    previous = ""
    try:
        with (
            source.path.open(encoding="ascii", newline="") as input_stream,
            output.open("x", encoding="ascii", newline="") as output_stream,
        ):
            reader = csv.DictReader(input_stream)
            if tuple(reader.fieldnames or ()) != DATA_HEADER:
                raise BundleError("ERA5 canonical shard header differs")
            writer = csv.writer(output_stream, lineterminator="\n")
            writer.writerow(header)
            for row in reader:
                row_id = row.get("row_id", "")
                if not row_id or row_id == previous:
                    raise BundleError("ERA5 canonical shard row identities differ")
                previous = row_id
                legacy = target == "heatstress"
                supplied_time = (
                    row["interval_end_utc"]
                    if target == "pywbgt"
                    else row["interval_start_utc"]
                    if legacy
                    else row["solar_geometry_time_utc"]
                )
                fields = [
                    row_id,
                    row["air_temperature_c"],
                    row["dew_point_c"],
                    row["wind_speed_10m_m_s"],
                    row["ghi_w_m2"],
                    supplied_time,
                    row["longitude_deg_east"],
                    row["latitude_deg_north"],
                    "1010" if legacy else row["pressure_hpa"],
                    "0.8" if legacy else row["direct_fraction"],
                ]
                if target == "heatstress-jl":
                    fields.append(row["normalized_dhi_w_m2"])
                elif target == "pywbgt":
                    fields.append(row["interval_start_utc"])
                writer.writerow(fields)
                count += 1
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    if count != source.row_count:
        output.unlink(missing_ok=True)
        raise BundleError("ERA5 target shard row count differs")
    return TargetShard(output, count, sha256_file(output))


class Era5ShardedAdapter:
    """ERA5 source implementation for the generic sharded campaign contract."""

    schema_id = SCHEMA_ID
    configuration_variant = "era5"

    def verify_dataset(self, root: Path) -> Era5ShardedDataset:
        return verify_sharded_era5_dataset(root)

    def dataset_identity(self, dataset: object) -> dict[str, object]:
        if not isinstance(dataset, Era5ShardedDataset):
            raise BundleError("sharded ERA5 dataset type differs")
        return {
            "bundle_id": dataset.bundle_id,
            "manifest_sha256": dataset.manifest_sha256,
            "schema_id": self.schema_id,
            "source_path": str(dataset.root),
        }

    def execution_shards(self, dataset: object, maximum_rows: int) -> tuple[object, ...]:
        if not isinstance(dataset, Era5ShardedDataset):
            raise BundleError("sharded ERA5 dataset type differs")
        return execution_shards(dataset, maximum_rows)

    def shard_id(self, shard: object) -> str:
        return self._shard(shard).id

    def shard_partition(self, shard: object) -> str:
        return self._shard(shard).day.date.isoformat()

    def shard_ordinal(self, shard: object) -> int:
        return self._shard(shard).ordinal

    def shard_record(self, shard: object) -> dict[str, object]:
        value = self._shard(shard)
        return {
            "candidate_rows": value.candidate_rows,
            "cell_start": value.cell_start,
            "cell_stop": value.cell_stop,
            "date": value.day.date.isoformat(),
            "id": value.id,
            "ordinal": value.ordinal,
        }

    def materialize_canonical_shard(
        self, dataset: object, shard: object, output: Path
    ) -> CanonicalShard:
        if not isinstance(dataset, Era5ShardedDataset):
            raise BundleError("sharded ERA5 dataset type differs")
        return materialize_canonical_shard(dataset, self._shard(shard), output)

    def project_target_shard(
        self, source: CanonicalShard, output: Path, target: str
    ) -> TargetShard:
        return project_target_shard(source, output, target)

    @staticmethod
    def _shard(shard: object) -> Era5ExecutionShard:
        if not isinstance(shard, Era5ExecutionShard):
            raise BundleError("sharded ERA5 execution shard type differs")
        return shard


ADAPTER = Era5ShardedAdapter()
