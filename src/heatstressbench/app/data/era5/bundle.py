"""Deterministic construction and closed validation of ERA5 pilot bundles."""

from __future__ import annotations

import csv
import hashlib
import io
import math
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path

from heatstressbench.app.data.bundle import DatasetBundle, verify_dataset_bundle
from heatstressbench.app.data.era5.acquisition import _load_canonical_record, verify_acquisition
from heatstressbench.app.data.era5.core import (
    DATA_HEADER,
    DATASET_ID,
    GRID_HEADER,
    GROUPS,
    IMPORTER_ID,
    NETCDF_NAMES,
    PROFILE_ID,
    RADIATION_STATUSES,
    REGIONS,
    REJECTION_CODES,
    REJECTION_HEADER,
    ROW_DIGEST_HEADER,
    SCHEMA_ID,
    SELECTION_HEADER,
    VARIABLES,
    Era5BundleSummary,
    RowRejection,
    _artifact,
    _csv_bytes,
    _fixed,
    _read_netcdf,
    _source_revision,
    _value,
    coordinate_token,
    derived_relative_humidity,
    load_source_profile,
    normalize_radiation,
)
from heatstressbench.errors import BundleError, VerificationError
from heatstressbench.framework.records import canonical_json_bytes, sha256_file, sha256_hex


def build_era5_bundle(
    source: Path,
    profile_path: Path,
    output: Path,
    *,
    creation_revision: str | None = None,
) -> Era5BundleSummary:
    """Build one deterministic, atomic, offline-verifiable ERA5 dataset bundle."""

    profile = load_source_profile(profile_path)
    acquisition, acquisition_bytes = verify_acquisition(source, profile)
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
        if not data_rows:
            raise BundleError("ERA5 pilot produced no accepted rows")

        artifact_paths: dict[str, Path] = {}
        for role, filename, header, rows in (
            ("data", "data.csv", DATA_HEADER, data_rows),
            ("grid", "grid.csv", GRID_HEADER, grid_rows),
            ("selection", "selection.csv", SELECTION_HEADER, selection_rows),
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
            "profile_id": PROFILE_ID,
            "profile_sha256": profile.sha256,
            "raw_artifacts": acquisition["artifacts"],
            "retrieval_client": acquisition["retrieval_client"],
        }
        provenance_path = temporary / "provenance.json"
        provenance_path.write_bytes(canonical_json_bytes(provenance))
        artifact_paths["provenance"] = provenance_path
        identity = {
            "acquisition_sha256": sha256_hex(acquisition_bytes),
            "profile_sha256": profile.sha256,
            "raw_artifacts": [record["sha256"] for record in acquisition["artifacts"]],  # type: ignore[index]
            "source_revision": revision,
            "transformation_sha256": sha256_file(transformation_path),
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
        "row-digests",
        "provenance",
        "transformation",
    }
    allowed = {*required, "rejections"}
    if not required <= set(bundle.artifacts) or not set(bundle.artifacts) <= allowed:
        raise VerificationError("ERA5 dataset artifact roles differ")
    grid, _ = _read_csv(bundle.artifacts["grid"], GRID_HEADER)
    selection, _ = _read_csv(bundle.artifacts["selection"], SELECTION_HEADER)
    data, data_lines = _read_csv(bundle.artifacts["data"], DATA_HEADER)
    digests, _ = _read_csv(bundle.artifacts["row-digests"], ROW_DIGEST_HEADER)
    rejections: list[dict[str, str]] = []
    if "rejections" in bundle.artifacts:
        rejections, _ = _read_csv(bundle.artifacts["rejections"], REJECTION_HEADER)
    if len(grid) != 243 or len(selection) != 243:
        raise VerificationError("ERA5 grid ledger coverage differs")
    grid_ids = [row["grid_cell_id"] for row in grid]
    grid_order = [(row["region_id"], row["grid_cell_id"]) for row in grid]
    if len(set(grid_ids)) != 243 or grid_order != sorted(grid_order):
        raise VerificationError("ERA5 grid identities are duplicated or reordered")
    selection_by_id = {row["grid_cell_id"]: row for row in selection}
    if set(selection_by_id) != set(grid_ids):
        raise VerificationError("ERA5 selection coverage differs")
    included: set[str] = set()
    for row in grid:
        fraction = _decimal_text(row["land_fraction"], "land fraction")
        expected_land = fraction > Decimal("0.5")
        if not Decimal(0) <= fraction <= Decimal(1):
            raise VerificationError("ERA5 land fraction is outside [0,1]")
        if row["era5_land"] != ("true" if expected_land else "false"):
            raise VerificationError("ERA5 land mask classification differs")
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
        values = {field: _decimal_text(row[field], field) for field in DATA_HEADER[6:24]}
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
