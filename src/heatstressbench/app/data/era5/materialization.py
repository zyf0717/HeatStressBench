"""Vectorized materialization of bounded ERA5 run shards."""

from __future__ import annotations

import hashlib
import shutil
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from time import perf_counter_ns

from heatstressbench.app.data.era5.core import _fixed, coordinate_token
from heatstressbench.app.data.era5.sharded import (
    _BINARY64_EXACT_INTEGER_LIMIT,
    _NETCDF_READ_LOCK,
    _REJECTION_REASONS,
    VARIABLES,
    Era5ExecutionShard,
    Era5RunDataset,
)
from heatstressbench.app.data.sharded import (
    MaterializedShard,
    TargetShard,
    effective_wind_heights,
)
from heatstressbench.app.targets.registry import profiles as target_profiles
from heatstressbench.app.wbgt.realistic import BASE_HEADER, JULIA_HEADER, KWODZICKI_PYWBGT_HEADER
from heatstressbench.app.wind import effective_wind_terrains, wind_speed_2m_liljegren
from heatstressbench.errors import BundleError
from heatstressbench.framework.records import canonical_json, sha256_bytes, sha256_file

_PROJECTION_TARGETS = {profile.id: profile.projection for profile in target_profiles()}
_PROJECTION_HEADERS = {
    "base": BASE_HEADER,
    "heatstress": BASE_HEADER,
    "julia": JULIA_HEADER,
    "kwodzicki-pywbgt": KWODZICKI_PYWBGT_HEADER,
}
_PROJECTION_BATCH_CELLS = 2_048


def _source_batches(
    dataset: Era5RunDataset,
    shard: Era5ExecutionShard,
    valid_times: tuple[datetime, ...],
) -> list[tuple[tuple[tuple[int, int, float], ...], dict[str, object]]]:
    """Copy the bounded source slices while holding the NetCDF lock only for I/O."""

    try:
        import numpy as np
    except ImportError as error:
        raise BundleError("sharded ERA5 runs require the 'era5' extra") from error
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
    dataset: Era5RunDataset,
    shard: Era5ExecutionShard,
    valid_times: tuple[datetime, ...],
    projection_names: frozenset[str],
) -> dict[str, object]:
    """Precompute coordinate and time strings shared by every projection batch."""

    import numpy as np

    cells = dataset.land_cells[shard.cell_start : shard.cell_stop]
    solar_longitude = np.asarray([dataset.longitude[cell[1]] for cell in cells])
    solar_latitude = np.asarray([dataset.latitude[cell[0]] for cell in cells])
    longitude, _ = _format_fixed_array(solar_longitude, 4)
    latitude, _ = _format_fixed_array(solar_latitude, 4)
    result: dict[str, object] = {
        "cells": cells,
        "latitude": latitude,
        "longitude": longitude,
        "row_suffix": np.asarray([value.strftime("%Y%m%d%H") for value in valid_times]),
        "solar_latitude": solar_latitude,
        "solar_longitude": solar_longitude,
        "token": np.asarray(
            [
                coordinate_token(dataset.latitude[cell[0]], dataset.longitude[cell[1]])
                for cell in cells
            ]
        ),
        "solar_instant": np.asarray(
            [value - timedelta(minutes=30) for value in valid_times], dtype=object
        ),
    }
    if projection_names & {"heatstress", "kwodzicki-pywbgt"}:
        result["start"] = np.asarray(
            [(value - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ") for value in valid_times]
        )
    if projection_names & {"base", "julia"}:
        result["midpoint"] = np.asarray(
            [
                (value - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
                for value in valid_times
            ]
        )
    if "kwodzicki-pywbgt" in projection_names:
        result["end"] = np.asarray([value.strftime("%Y-%m-%dT%H:%M:%SZ") for value in valid_times])
    return result


def _formatted_projection_columns(
    transformed: dict[str, object],
    accepted_indices: object,
    invariants: dict[str, object],
    cell_slice: slice,
    projection_names: frozenset[str],
    wind_heights: frozenset[int] = frozenset({10}),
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
        "longitude": np.asarray(invariants["longitude"])[cell_slice][cell_indices],
        "latitude": np.asarray(invariants["latitude"])[cell_slice][cell_indices],
    }
    if "urban" in invariants:
        columns["urban"] = np.where(
            np.asarray(invariants["urban"])[cell_slice][cell_indices], "1", "0"
        )
    for name in ("start", "midpoint", "end"):
        if name in invariants:
            columns[name] = np.asarray(invariants[name])[time_indices]
    numeric_fields = [
        ("air", 6),
        ("dew", 6),
        ("wind", 6),
        ("ghi", 9),
    ]
    if projection_names - {"heatstress"}:
        numeric_fields.extend((("pressure", 6), ("direct", 9)))
    for name, digits in numeric_fields:
        columns[name], _ = _format_fixed_array(np.asarray(transformed[name])[indices], digits)
    columns["wind_10m"] = columns["wind"]
    if 2 in wind_heights:
        latitude = np.asarray(invariants["solar_latitude"])[cell_slice][cell_indices]
        longitude = np.asarray(invariants["solar_longitude"])[cell_slice][cell_indices]
        times = tuple(np.asarray(invariants["solar_instant"])[time_indices].tolist())
        try:
            wind_2m = wind_speed_2m_liljegren(
                np.asarray(transformed["wind"])[indices],
                np.asarray(transformed["ghi"])[indices],
                latitude,
                longitude,
                times,
            )
        except ValueError as error:
            raise BundleError("ERA5 wind-height conversion inputs differ") from error
        columns["wind_2m"], _ = _format_fixed_array(wind_2m, 6)

    if not projection_names - {"heatstress"}:
        return columns
    ghi_text = np.asarray(columns["ghi"])
    direct_text = np.asarray(columns["direct"])
    rounded_ghi = ghi_text.astype(np.float64)
    rounded_direct = direct_text.astype(np.float64)
    if projection_names & {"julia", "kwodzicki-pywbgt"}:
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


def _arrow_projections(
    columns: dict[str, object], projection_names: frozenset[str]
) -> dict[str, object]:
    """Create only the requested tables from shared Arrow string arrays."""

    import numpy as np
    import pyarrow as pa

    shared = {
        name: pa.array(np.asarray(value), type=pa.string())
        for name, value in columns.items()
        if name != "direct"
    }

    def table(names: tuple[str, ...], arrays: tuple[object, ...]) -> object:
        return pa.Table.from_arrays(arrays, names=names)

    base_names = BASE_HEADER
    common_arrays = (
        shared["row_id"],
        shared["air"],
        shared["dew"],
        shared["wind"],
        shared["ghi"],
    )
    projections: dict[str, object] = {}
    if "heatstress" in projection_names:
        row_count = len(shared["row_id"])
        projections["heatstress"] = table(
            base_names,
            (
                *common_arrays,
                shared["start"],
                shared["longitude"],
                shared["latitude"],
                pa.array(np.full(row_count, "1010"), type=pa.string()),
                pa.array(np.full(row_count, "0.8"), type=pa.string()),
            ),
        )
    base_arrays = (
        *common_arrays,
        shared.get("midpoint"),
        shared["longitude"],
        shared["latitude"],
        shared.get("pressure"),
        shared.get("fraction"),
    )
    if "base" in projection_names:
        projections["base"] = table(base_names, base_arrays)
    if "julia" in projection_names:
        projections["julia"] = table(JULIA_HEADER, (*base_arrays, shared["diffuse"]))
    if "kwodzicki-pywbgt" in projection_names:
        projections["kwodzicki-pywbgt"] = table(
            KWODZICKI_PYWBGT_HEADER,
            (
                *base_arrays[:5],
                shared["end"],
                *base_arrays[6:],
                shared["start"],
            ),
        )
    return projections


def _write_arrow_csv(projection: object, stream: object, write_options: object) -> None:
    import pyarrow.csv as pa_csv

    pa_csv.write_csv(projection, stream, write_options=write_options)


def materialize_target_shards(
    dataset: Era5RunDataset,
    shard: Era5ExecutionShard,
    output: Path,
    targets: tuple[str, ...] | None = None,
    wind_heights: Mapping[str, object] | None = None,
    wind_terrains: Mapping[str, object] | None = None,
    urban_mask: object | None = None,
) -> MaterializedShard:
    """Vectorize one ERA5 shard directly into its container-ready CSV projections."""

    total_started = perf_counter_ns()
    selected_targets = tuple(_PROJECTION_TARGETS) if targets is None else targets
    if (
        not selected_targets
        or len(selected_targets) != len(set(selected_targets))
        or not set(selected_targets) <= set(_PROJECTION_TARGETS)
    ):
        raise BundleError("ERA5 target projection selection differs")
    effective_heights = effective_wind_heights(selected_targets, wind_heights)
    terrains = (
        effective_wind_terrains(selected_targets, wind_terrains, variant="era5")
        if wind_terrains is not None
        else {}
    )
    automatic = {target for target, value in terrains.items() if value == "auto"}
    target_projections = {
        target: (
            _PROJECTION_TARGETS[target]
            if effective_heights[target] == 10
            else f"{_PROJECTION_TARGETS[target]}-2m"
        )
        + ("-auto" if target in automatic else "")
        for target in selected_targets
    }
    projection_specs = {
        target_projections[target]: (
            _PROJECTION_TARGETS[target],
            effective_heights[target],
            target in automatic,
        )
        for target in selected_targets
    }
    projection_names = frozenset(profile for profile, _height, _auto in projection_specs.values())
    requested_heights = frozenset(height for _profile, height, _auto in projection_specs.values())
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
        raise BundleError("sharded ERA5 runs require the 'era5' extra") from error
    if automatic and (
        not isinstance(urban_mask, np.ndarray)
        or urban_mask.dtype != np.bool_
        or urban_mask.shape != (len(dataset.latitude), len(dataset.longitude))
    ):
        raise BundleError("ERA5 automatic wind terrain mask shape or dtype differs")
    phase_started = perf_counter_ns()
    batches = _source_batches(dataset, shard, valid_times)
    timings["source_read_ns"] = perf_counter_ns() - phase_started
    phase_started = perf_counter_ns()
    invariants = _projection_invariants(dataset, shard, valid_times, projection_names)
    if automatic:
        invariants["urban"] = np.asarray(
            [
                urban_mask[latitude, longitude]
                for latitude, longitude, _fraction in invariants["cells"]
            ],
            dtype=np.bool_,
        )
    timings["invariant_preparation_ns"] = perf_counter_ns() - phase_started
    paths = {name: output / f"{name}.csv" for name in projection_specs}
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
        for name in paths:
            header = _PROJECTION_HEADERS[projection_specs[name][0]]
            if projection_specs[name][2]:
                header = (*header, "urban")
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
                        projection_names,
                        requested_heights,
                    )
                    timings["numeric_formatting_ns"] += perf_counter_ns() - phase_started
                    row_ids = np.asarray(columns["row_id"])
                    if len(row_ids):
                        row_digest.update(("\n".join(row_ids.tolist()) + "\n").encode("ascii"))
                    accepted += len(row_ids)
                    phase_started = perf_counter_ns()
                    projections = {}
                    for height in requested_heights:
                        height_profiles = frozenset(
                            profile
                            for profile, candidate_height, _auto in projection_specs.values()
                            if candidate_height == height
                        )
                        height_columns = dict(columns)
                        height_columns["wind"] = columns[f"wind_{height}m"]
                        base = _arrow_projections(height_columns, height_profiles)
                        for key, (profile, candidate_height, auto) in projection_specs.items():
                            if candidate_height == height:
                                projection = base[profile]
                                if auto:
                                    import pyarrow as pa

                                    projection = projection.append_column(
                                        "urban", pa.array(columns["urban"], type=pa.string())
                                    )
                                projections[key] = projection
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
            name: TargetShard(path, accepted, sha256_file(path), f"era5-{name}")
            for name, path in paths.items()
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
        {target: projections[target_projections[target]] for target in selected_targets},
        timings,
    )
