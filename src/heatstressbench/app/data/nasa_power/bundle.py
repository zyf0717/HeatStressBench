"""Deterministic construction and validation of sharded NASA POWER bundles."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from datetime import UTC, date, datetime
from itertools import groupby
from pathlib import Path

from heatstressbench.app.data.nasa_power.source import (
    ACQUISITION_FILENAME,
    HEADER,
    LOCATIONS,
    MANIFEST_FILENAME,
    RAW_DIRECTORY,
    REJECTIONS_FILENAME,
    REQUESTS_FILENAME,
    ROW_DIGEST_FILENAME,
    SCHEMA_ID,
    SNAPSHOT_ID,
    SOURCE_NOTES_FILENAME,
    WORKLOAD_FILENAME,
    PowerBundleSummary,
    PowerPartition,
    PowerRequest,
    _canonical_json_record,
    _is_whole_second_utc,
    _load_response,
    _utc_text,
    expected_rows,
    load_request_specifications,
    requests,
)
from heatstressbench.errors import BundleError, VerificationError
from heatstressbench.framework.records import (
    canonical_json_bytes,
    sha256_file,
    sha256_hex,
)

WORKLOAD_HEADER = (",".join(HEADER) + "\n").encode("ascii")
ROW_DIGEST_HEADER = b"row_id,sha256\n"
REJECTION_HEADER = b"row_id,reason,air_temperature_c,dew_point_c,source_relative_humidity_pct\n"
TRANSFORMATIONS = (
    "interval-start-to-midpoint-v1",
    "pressure-kpa-to-hpa-v1",
    "hourly-mean-flux-identity-v1",
    "normalized-radiation-partition-v1",
    "bolton-relative-humidity-review-v1",
    "native-wind-heights-ws2m-ws10m-v1",
)
LOCATION_ORDINAL = {location: ordinal for ordinal, (location, _, _) in enumerate(LOCATIONS)}


def _date(value: str) -> date:
    return datetime.strptime(value, "%Y%m%d").date()


def _source_coverage(specifications: tuple[PowerRequest, ...]) -> tuple[date, date]:
    start = min(_date(item.start) for item in specifications)
    end = max(_date(item.end) for item in specifications)
    if specifications != requests(start, end):
        raise BundleError("NASA POWER request coverage differs")
    return start, end


def _selection(
    specifications: tuple[PowerRequest, ...], start: date | None, end: date | None
) -> tuple[date, date, date, date]:
    source_start, source_end = _source_coverage(specifications)
    if (start is None) != (end is None):
        raise BundleError("NASA POWER bundle date selection is incomplete")
    selected_start = source_start if start is None else start
    selected_end = source_end if end is None else end
    assert selected_start is not None and selected_end is not None
    if selected_start > selected_end or not (
        source_start <= selected_start <= selected_end <= source_end
    ):
        raise BundleError("NASA POWER bundle date range is unavailable")
    return source_start, source_end, selected_start, selected_end


def _ordered(specifications: tuple[PowerRequest, ...]) -> tuple[PowerRequest, ...]:
    return tuple(
        sorted(
            specifications,
            key=lambda item: (
                _date(item.start).year,
                LOCATION_ORDINAL[item.location_id],
                item.window_id,
            ),
        )
    )


def _artifact(path: Path, relative: str) -> dict[str, object]:
    return {
        "bytes": path.stat().st_size,
        "path": relative,
        "sha256": sha256_file(path),
    }


def _canonical_notes(path: Path | None) -> bytes:
    content = (
        path.read_bytes()
        if path is not None
        else canonical_json_bytes(
            {
                "format_version": 1,
                "note": "No local source notes were supplied for this exploratory build.",
            }
        )
    )
    try:
        payload = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError("NASA POWER source notes are malformed") from error
    if not isinstance(payload, dict) or canonical_json_bytes(payload) != content:
        raise BundleError("NASA POWER source notes must be canonical JSON")
    return content


def _validated_acquisition(
    source: Path, specifications: tuple[PowerRequest, ...], request_bytes: bytes
) -> tuple[bytes, dict[str, dict[str, object]]]:
    acquisition_path = source / ACQUISITION_FILENAME
    acquisition_bytes = acquisition_path.read_bytes()
    acquisition = _canonical_json_record(acquisition_path)
    artifacts = acquisition.get("artifacts")
    if (
        set(acquisition)
        != {
            "accessed_at_utc",
            "artifacts",
            "format_version",
            "request_count",
            "requests_sha256",
        }
        or acquisition.get("format_version") != 1
        or acquisition.get("request_count") != len(specifications)
        or acquisition.get("requests_sha256") != sha256_hex(request_bytes)
        or not _is_whole_second_utc(acquisition.get("accessed_at_utc"))
        or not isinstance(artifacts, list)
        or len(artifacts) != len(specifications)
    ):
        raise BundleError("NASA POWER acquisition binding differs")
    by_path = {item.get("path"): item for item in artifacts if isinstance(item, dict)}
    expected_paths = {f"{RAW_DIRECTORY}/{item.filename}" for item in specifications}
    if set(by_path) != expected_paths or len(by_path) != len(artifacts):
        raise BundleError("NASA POWER acquisition paths are duplicated or differ")
    return acquisition_bytes, by_path


def _partition_record(
    year: int,
    start: date,
    end: date,
    accepted: int,
    rejected: int,
    ranges: dict[str, tuple[int, int]],
) -> dict[str, object]:
    candidate = ((end - start).days + 1) * 24 * len(LOCATIONS)
    if accepted + rejected != candidate:
        raise BundleError(f"NASA POWER annual row coverage differs: {year}")
    return {
        "candidate_rows": candidate,
        "date_from": start.isoformat(),
        "date_to": end.isoformat(),
        "executable_rows": accepted,
        "id": f"{year:04d}",
        "ranges": {
            role: {"byte_end": stop, "byte_start": begin}
            for role, (begin, stop) in sorted(ranges.items())
        },
        "rejected_rows": rejected,
    }


def _power_partition(record: dict[str, object]) -> PowerPartition:
    ranges = record["ranges"]
    assert isinstance(ranges, dict)
    parsed_ranges = {
        role: (int(value["byte_start"]), int(value["byte_end"]))  # type: ignore[index]
        for role, value in ranges.items()
        if isinstance(role, str) and isinstance(value, dict)
    }
    return PowerPartition(
        int(record["id"]),
        date.fromisoformat(str(record["date_from"])),
        date.fromisoformat(str(record["date_to"])),
        int(record["candidate_rows"]),
        int(record["executable_rows"]),
        int(record["rejected_rows"]),
        parsed_ranges,
    )


def _render_bundle(
    source: Path,
    source_notes: Path | None,
    output: Path,
    *,
    created_at: datetime | None,
    start: date | None,
    end: date | None,
    copy_source: bool,
) -> PowerBundleSummary:
    source = source.expanduser().resolve()
    output = output.expanduser()
    if output.exists() or output.is_symlink():
        raise BundleError(f"output already exists: {output}")
    request_path = source / REQUESTS_FILENAME
    request_bytes = request_path.read_bytes()
    specifications = load_request_specifications(request_path)
    source_start, source_end, selected_start, selected_end = _selection(specifications, start, end)
    acquisition_bytes, artifacts_by_path = _validated_acquisition(
        source, specifications, request_bytes
    )
    notes_bytes = _canonical_notes(source_notes)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    response_records: list[dict[str, object]] = []
    metadata_records: list[dict[str, object]] = []
    partition_records: list[dict[str, object]] = []
    try:
        workload_path = temporary / WORKLOAD_FILENAME
        digests_path = temporary / ROW_DIGEST_FILENAME
        rejections_path = temporary / REJECTIONS_FILENAME
        with (
            workload_path.open("xb") as workload,
            digests_path.open("xb") as digests,
            rejections_path.open("xb") as rejections,
        ):
            workload.write(WORKLOAD_HEADER)
            digests.write(ROW_DIGEST_HEADER)
            rejections.write(REJECTION_HEADER)
            ordered = _ordered(specifications)
            for year, annual_items in groupby(ordered, key=lambda item: _date(item.start).year):
                items = tuple(annual_items)
                partition_start = max(selected_start, date(year, 1, 1))
                partition_end = min(selected_end, date(year, 12, 31))
                selected = partition_start <= partition_end
                begins = {
                    "rejections": rejections.tell(),
                    "row_digests": digests.tell(),
                    "workload": workload.tell(),
                }
                accepted = 0
                rejected = 0
                for specification in items:
                    relative = f"{RAW_DIRECTORY}/{specification.filename}"
                    raw_path = source / relative
                    content = raw_path.read_bytes()
                    declared = artifacts_by_path.get(relative)
                    if (
                        not isinstance(declared, dict)
                        or set(declared) != {"bytes", "path", "sha256"}
                        or declared.get("path") != relative
                        or declared.get("bytes") != len(content)
                        or declared.get("sha256") != sha256_hex(content)
                    ):
                        raise BundleError(
                            f"NASA POWER acquisition binding differs: raw digest: {relative}"
                        )
                    metadata, lines, rejected_lines = _load_response(
                        raw_path,
                        specification,
                        selected_start=selected_start,
                        selected_end=selected_end,
                    )
                    metadata_records.append(
                        {
                            "api_name": metadata["api_name"],
                            "api_version": metadata["api_version"],
                            "filename": relative,
                            "fill_value": metadata["fill_value"],
                            "parameters": metadata["parameters"],
                            "sources": metadata["sources"],
                            "time_standard": metadata["time_standard"],
                        }
                    )
                    response_records.append(
                        {"bytes": len(content), "path": relative, "sha256": sha256_hex(content)}
                    )
                    for line in lines:
                        workload.write(line)
                        digests.write(
                            line.split(b",", 1)[0]
                            + b","
                            + hashlib.sha256(line).hexdigest().encode("ascii")
                            + b"\n"
                        )
                    for line in rejected_lines:
                        rejections.write(line)
                    accepted += len(lines)
                    rejected += len(rejected_lines)
                if selected:
                    ends = {
                        "rejections": rejections.tell(),
                        "row_digests": digests.tell(),
                        "workload": workload.tell(),
                    }
                    partition_records.append(
                        _partition_record(
                            year,
                            partition_start,
                            partition_end,
                            accepted,
                            rejected,
                            {role: (begins[role], ends[role]) for role in begins},
                        )
                    )

        artifacts = {
            "rejections": _artifact(rejections_path, REJECTIONS_FILENAME),
            "row_digests": _artifact(digests_path, ROW_DIGEST_FILENAME),
            "workload": _artifact(workload_path, WORKLOAD_FILENAME),
        }
        executable_rows = sum(int(item["executable_rows"]) for item in partition_records)
        rejected_rows = sum(int(item["rejected_rows"]) for item in partition_records)
        selected_rows = expected_rows(requests(selected_start, selected_end))
        if executable_rows + rejected_rows != selected_rows:
            raise BundleError("NASA POWER selected row coverage differs")
        manifest_payload = {
            "artifacts": artifacts,
            "classification": "model-derived",
            "created_at_utc": _utc_text(created_at),
            "date_from": selected_start.isoformat(),
            "date_to": selected_end.isoformat(),
            "executable_row_count": executable_rows,
            "exploratory": True,
            "format_version": 3,
            "partitions": partition_records,
            "records": {
                "acquisition": {
                    "path": ACQUISITION_FILENAME,
                    "sha256": sha256_hex(acquisition_bytes),
                },
                "requests": {"path": REQUESTS_FILENAME, "sha256": sha256_hex(request_bytes)},
                "responses": response_records,
                "source_notes": {
                    "path": SOURCE_NOTES_FILENAME,
                    "sha256": sha256_hex(notes_bytes),
                },
            },
            "rejected_row_count": rejected_rows,
            "schema_id": SCHEMA_ID,
            "selected_row_count": selected_rows,
            "snapshot": {"id": SNAPSHOT_ID, "revision": "1", "state": "Exploratory"},
            "source_date_from": source_start.isoformat(),
            "source_date_to": source_end.isoformat(),
            "source_metadata": metadata_records,
            "source_row_count": expected_rows(specifications),
            "transformations": list(TRANSFORMATIONS),
        }
        manifest = canonical_json_bytes(manifest_payload)
        (temporary / MANIFEST_FILENAME).write_bytes(manifest)
        if copy_source:
            (temporary / REQUESTS_FILENAME).write_bytes(request_bytes)
            (temporary / ACQUISITION_FILENAME).write_bytes(acquisition_bytes)
            (temporary / SOURCE_NOTES_FILENAME).write_bytes(notes_bytes)
            raw_output = temporary / RAW_DIRECTORY
            raw_output.mkdir()
            for specification in specifications:
                shutil.copyfile(
                    source / RAW_DIRECTORY / specification.filename,
                    raw_output / specification.filename,
                )
        temporary.replace(output)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return PowerBundleSummary(
        output.resolve(),
        SNAPSHOT_ID,
        executable_rows,
        rejected_rows,
        str(artifacts["workload"]["sha256"]),
        sha256_hex(manifest),
        tuple(_power_partition(item) for item in partition_records),
    )


def build_nasa_power_bundle(
    source: Path,
    source_notes: Path | None,
    output: Path,
    *,
    created_at: datetime | None = None,
    start: date | None = None,
    end: date | None = None,
) -> PowerBundleSummary:
    """Normalize one acquisition into a deterministic annual-sharded bundle."""

    return _render_bundle(
        source,
        source_notes,
        output,
        created_at=created_at,
        start=start,
        end=end,
        copy_source=True,
    )


def verify_nasa_power_bundle(bundle: Path) -> PowerBundleSummary:
    """Reproduce and verify a NASA bundle with bounded row memory."""

    bundle = bundle.expanduser()
    if bundle.is_symlink() or not bundle.is_dir():
        raise VerificationError(f"NASA POWER bundle is invalid: {bundle}")
    try:
        manifest = _canonical_json_record(bundle / MANIFEST_FILENAME)
        if (
            manifest.get("schema_id") != SCHEMA_ID
            or manifest.get("format_version") != 3
            or not _is_whole_second_utc(manifest.get("created_at_utc"))
        ):
            raise BundleError("NASA POWER manifest contract differs")
        created_at = datetime.strptime(
            str(manifest["created_at_utc"]), "%Y-%m-%dT%H:%M:%SZ"
        ).replace(tzinfo=UTC)
        start = date.fromisoformat(str(manifest["date_from"]))
        end = date.fromisoformat(str(manifest["date_to"]))
        specifications = load_request_specifications(bundle / REQUESTS_FILENAME)
        expected_files = {
            ACQUISITION_FILENAME,
            MANIFEST_FILENAME,
            REJECTIONS_FILENAME,
            REQUESTS_FILENAME,
            ROW_DIGEST_FILENAME,
            SOURCE_NOTES_FILENAME,
            WORKLOAD_FILENAME,
            *(f"{RAW_DIRECTORY}/{item.filename}" for item in specifications),
        }
        actual_files = {
            path.relative_to(bundle).as_posix() for path in bundle.rglob("*") if path.is_file()
        }
        if actual_files != expected_files or any(path.is_symlink() for path in bundle.rglob("*")):
            raise BundleError("NASA POWER bundle paths differ")
        verification_root = Path(tempfile.mkdtemp(prefix="hsb-nasa-verify-", dir=bundle.parent))
        try:
            expected = verification_root / "expected"
            summary = _render_bundle(
                bundle,
                bundle / SOURCE_NOTES_FILENAME,
                expected,
                created_at=created_at,
                start=start,
                end=end,
                copy_source=False,
            )
            if (expected / MANIFEST_FILENAME).read_bytes() != (
                bundle / MANIFEST_FILENAME
            ).read_bytes():
                raise BundleError("NASA POWER manifest contract differs")
            for filename in (WORKLOAD_FILENAME, ROW_DIGEST_FILENAME, REJECTIONS_FILENAME):
                if (expected / filename).stat().st_size != (
                    bundle / filename
                ).stat().st_size or sha256_file(expected / filename) != sha256_file(
                    bundle / filename
                ):
                    raise BundleError(f"NASA POWER artifact digest differs: {filename}")
        finally:
            shutil.rmtree(verification_root, ignore_errors=True)
    except VerificationError:
        raise
    except (BundleError, OSError, KeyError, TypeError, ValueError) as error:
        raise VerificationError(str(error)) from error
    return PowerBundleSummary(
        bundle.resolve(),
        summary.snapshot_id,
        summary.row_count,
        summary.rejected_row_count,
        summary.workload_sha256,
        summary.manifest_sha256,
        summary.partitions,
    )
