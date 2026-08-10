"""Deterministic construction and validation of NASA POWER bundles."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

from heatstressbench.app.data.nasa_power.source import (
    ACQUISITION_FILENAME,
    HEADER,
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
    _canonical_json_record,
    _is_whole_second_utc,
    _load_response,
    _utc_text,
    expected_rows,
    load_request_specifications,
    request_record,
)
from heatstressbench.errors import BundleError, VerificationError
from heatstressbench.framework.records import canonical_json_bytes, sha256_hex
from heatstressbench.framework.records import write_exclusive as _write_exclusive


def build_nasa_power_bundle(
    source: Path,
    source_notes: Path | None,
    output: Path,
    *,
    created_at: datetime | None = None,
) -> PowerBundleSummary:
    """Normalize one complete acquisition into an exclusive exploratory bundle."""

    source = source.expanduser()
    output = output.expanduser()
    if output.exists() or output.is_symlink():
        raise BundleError(f"output already exists: {output}")
    request_bytes = (source / REQUESTS_FILENAME).read_bytes()
    specifications = load_request_specifications(source / REQUESTS_FILENAME)
    source_row_count = expected_rows(specifications)
    acquisition = _canonical_json_record(source / ACQUISITION_FILENAME)
    acquisition_artifacts = acquisition.get("artifacts")
    if not isinstance(acquisition_artifacts, list) or len(acquisition_artifacts) != len(
        specifications
    ):
        raise BundleError("NASA POWER acquisition artifact count differs")
    notes_bytes = (
        source_notes.read_bytes()
        if source_notes is not None
        else canonical_json_bytes(
            {
                "format_version": 1,
                "note": "No local source notes were supplied for this exploratory build.",
            }
        )
    )
    try:
        notes_payload = json.loads(notes_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError("NASA POWER source notes are malformed") from error
    if not isinstance(notes_payload, dict) or canonical_json_bytes(notes_payload) != notes_bytes:
        raise BundleError("NASA POWER source notes must be canonical JSON")
    workload_lines: list[bytes] = []
    rejection_lines: list[bytes] = []
    response_records: list[dict[str, object]] = []
    metadata_records: list[dict[str, object]] = []
    artifacts_by_path = {
        item.get("path"): item for item in acquisition_artifacts if isinstance(item, dict)
    }
    for specification in specifications:
        relative = f"{RAW_DIRECTORY}/{specification.filename}"
        path = source / relative
        content = path.read_bytes()
        record = artifacts_by_path.get(relative)
        if (
            not isinstance(record, dict)
            or record.get("path") != relative
            or record.get("bytes") != len(content)
            or record.get("sha256") != sha256_hex(content)
        ):
            raise BundleError(f"NASA POWER raw digest differs: {relative}")
        metadata, lines, rejected = _load_response(path, specification)
        workload_lines.extend(lines)
        rejection_lines.extend(rejected)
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
    if len(workload_lines) + len(rejection_lines) != source_row_count:
        raise BundleError("NASA POWER normalized and rejected row coverage differs")
    workload = (",".join(HEADER) + "\n").encode("ascii") + b"".join(workload_lines)
    row_digests = b"row_id,sha256\n" + b"".join(
        line.split(b",", 1)[0] + b"," + hashlib.sha256(line).hexdigest().encode("ascii") + b"\n"
        for line in workload_lines
    )
    rejections = (
        b"row_id,reason,air_temperature_c,dew_point_c,source_relative_humidity_pct\n"
        + b"".join(rejection_lines)
    )
    manifest_payload = {
        "artifacts": {
            "row_digests": {
                "bytes": len(row_digests),
                "path": ROW_DIGEST_FILENAME,
                "sha256": sha256_hex(row_digests),
            },
            "rejections": {
                "bytes": len(rejections),
                "path": REJECTIONS_FILENAME,
                "sha256": sha256_hex(rejections),
            },
            "workload": {
                "bytes": len(workload),
                "path": WORKLOAD_FILENAME,
                "sha256": sha256_hex(workload),
            },
        },
        "created_at_utc": _utc_text(created_at),
        "exploratory": True,
        "format_version": 1,
        "records": {
            "acquisition": {
                "path": ACQUISITION_FILENAME,
                "sha256": sha256_hex((source / ACQUISITION_FILENAME).read_bytes()),
            },
            "requests": {"path": REQUESTS_FILENAME, "sha256": sha256_hex(request_bytes)},
            "responses": response_records,
            "source_notes": {
                "path": SOURCE_NOTES_FILENAME,
                "sha256": sha256_hex(notes_bytes),
            },
        },
        "schema": {"id": SCHEMA_ID},
        "snapshot": {"id": SNAPSHOT_ID, "revision": "1", "state": "Exploratory"},
        "source_metadata": metadata_records,
        "source_row_count": source_row_count,
        "executable_row_count": len(workload_lines),
        "rejected_row_count": len(rejection_lines),
        "transformations": [
            "interval-start-to-midpoint-v1",
            "pressure-kpa-to-hpa-v1",
            "hourly-mean-flux-identity-v1",
            "normalized-radiation-partition-v1",
            "bolton-relative-humidity-review-v1",
        ],
    }
    manifest = canonical_json_bytes(manifest_payload)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    try:
        _write_exclusive(temporary / WORKLOAD_FILENAME, workload)
        _write_exclusive(temporary / ROW_DIGEST_FILENAME, row_digests)
        _write_exclusive(temporary / REJECTIONS_FILENAME, rejections)
        _write_exclusive(temporary / REQUESTS_FILENAME, request_bytes)
        _write_exclusive(
            temporary / ACQUISITION_FILENAME, (source / ACQUISITION_FILENAME).read_bytes()
        )
        _write_exclusive(temporary / SOURCE_NOTES_FILENAME, notes_bytes)
        raw_output = temporary / RAW_DIRECTORY
        raw_output.mkdir()
        for specification in specifications:
            _write_exclusive(
                raw_output / specification.filename,
                (source / RAW_DIRECTORY / specification.filename).read_bytes(),
            )
        _write_exclusive(temporary / MANIFEST_FILENAME, manifest)
        temporary.replace(output)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return PowerBundleSummary(
        output=output,
        snapshot_id=SNAPSHOT_ID,
        row_count=len(workload_lines),
        rejected_row_count=len(rejection_lines),
        workload_sha256=sha256_hex(workload),
        manifest_sha256=sha256_hex(manifest),
    )


def verify_nasa_power_bundle(bundle: Path) -> PowerBundleSummary:
    """Verify the normalized bundle, its source records, and raw response digests."""

    bundle = bundle.expanduser()
    try:
        manifest = _canonical_json_record(bundle / MANIFEST_FILENAME)
    except (BundleError, OSError) as error:
        raise VerificationError("NASA POWER manifest is malformed") from error
    if (
        not {
            "artifacts",
            "created_at_utc",
            "exploratory",
            "executable_row_count",
            "format_version",
            "records",
            "rejected_row_count",
            "schema",
            "snapshot",
            "source_metadata",
            "source_row_count",
            "transformations",
        }
        <= set(manifest)
        or manifest.get("format_version") != 1
        or not _is_whole_second_utc(manifest.get("created_at_utc"))
        or manifest.get("exploratory") is not True
        or manifest.get("schema") != {"id": SCHEMA_ID}
        or manifest.get("transformations")
        != [
            "interval-start-to-midpoint-v1",
            "pressure-kpa-to-hpa-v1",
            "hourly-mean-flux-identity-v1",
            "normalized-radiation-partition-v1",
            "bolton-relative-humidity-review-v1",
        ]
    ):
        raise VerificationError("NASA POWER manifest contract differs")
    snapshot = manifest.get("snapshot")
    if snapshot != {"id": SNAPSHOT_ID, "revision": "1", "state": "Exploratory"}:
        raise VerificationError("NASA POWER snapshot identity differs")
    try:
        specifications = load_request_specifications(bundle / REQUESTS_FILENAME)
    except (BundleError, OSError) as error:
        raise VerificationError("NASA POWER request record differs") from error
    expected_request_bytes = canonical_json_bytes(request_record(specifications))
    source_row_count = expected_rows(specifications)
    if manifest.get("source_row_count") != source_row_count:
        raise VerificationError("NASA POWER source row count differs")
    records = manifest.get("records")
    if not isinstance(records, dict) or not {
        "acquisition",
        "requests",
        "responses",
        "source_notes",
    } <= set(records):
        raise VerificationError("NASA POWER manifest records differ")

    def verify_record(name: str, filename: str) -> bytes:
        record = records.get(name)
        content = (bundle / filename).read_bytes()
        if (
            not isinstance(record, dict)
            or not {"path", "sha256"} <= set(record)
            or record.get("path") != filename
            or record.get("sha256") != sha256_hex(content)
        ):
            raise VerificationError(f"NASA POWER {name} record differs")
        return content

    verify_record("requests", REQUESTS_FILENAME)
    acquisition_content = verify_record("acquisition", ACQUISITION_FILENAME)
    notes_content = verify_record("source_notes", SOURCE_NOTES_FILENAME)
    try:
        acquisition = json.loads(acquisition_content)
        notes = json.loads(notes_content)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise VerificationError("NASA POWER bound record is malformed") from error
    if (
        not isinstance(acquisition, dict)
        or set(acquisition)
        != {
            "accessed_at_utc",
            "artifacts",
            "format_version",
            "request_count",
            "requests_sha256",
        }
        or not _is_whole_second_utc(acquisition.get("accessed_at_utc"))
        or canonical_json_bytes(acquisition) != acquisition_content
        or acquisition.get("format_version") != 1
        or acquisition.get("request_count") != len(specifications)
        or acquisition.get("requests_sha256") != sha256_hex(expected_request_bytes)
    ):
        raise VerificationError("NASA POWER acquisition record differs")
    if not isinstance(notes, dict) or canonical_json_bytes(notes) != notes_content:
        raise VerificationError("NASA POWER source notes differ")

    expected_relative_paths = [f"{RAW_DIRECTORY}/{item.filename}" for item in specifications]
    raw_directory = bundle / RAW_DIRECTORY
    try:
        actual_relative_paths = sorted(
            f"{RAW_DIRECTORY}/{path.name}"
            for path in raw_directory.iterdir()
            if path.is_file() and not path.is_symlink()
        )
        raw_entries = list(raw_directory.iterdir())
    except OSError as error:
        raise VerificationError("NASA POWER raw response directory is absent") from error
    if actual_relative_paths != sorted(expected_relative_paths) or len(raw_entries) != len(
        specifications
    ):
        raise VerificationError("NASA POWER raw response paths differ")

    acquisition_artifacts = acquisition.get("artifacts")
    response_records = records.get("responses")
    if (
        not isinstance(acquisition_artifacts, list)
        or not isinstance(response_records, list)
        or len(acquisition_artifacts) != len(specifications)
        or len(response_records) != len(specifications)
    ):
        raise VerificationError("NASA POWER response record count differs")
    acquisition_by_path: dict[str, dict[str, object]] = {}
    response_by_path: dict[str, dict[str, object]] = {}
    for label, items, destination in (
        ("acquisition", acquisition_artifacts, acquisition_by_path),
        ("manifest", response_records, response_by_path),
    ):
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                raise VerificationError(f"NASA POWER {label} response record differs")
            relative = str(item["path"])
            if relative in destination:
                raise VerificationError(f"NASA POWER {label} response path is duplicated")
            destination[relative] = item
    if set(acquisition_by_path) != set(expected_relative_paths) or set(response_by_path) != set(
        expected_relative_paths
    ):
        raise VerificationError("NASA POWER manifested response paths differ")

    workload_lines: list[bytes] = []
    rejection_lines: list[bytes] = []
    parsed_metadata: list[dict[str, object]] = []
    for specification in specifications:
        relative = f"{RAW_DIRECTORY}/{specification.filename}"
        content = (bundle / relative).read_bytes()
        digest = sha256_hex(content)
        expected_record = {"bytes": len(content), "path": relative, "sha256": digest}
        if (
            acquisition_by_path[relative] != expected_record
            or response_by_path[relative] != expected_record
        ):
            raise VerificationError(f"NASA POWER raw response binding differs: {relative}")
        try:
            metadata, lines, rejected = _load_response(bundle / relative, specification)
        except (BundleError, OSError) as error:
            raise VerificationError(
                f"NASA POWER raw response metadata differs: {relative}"
            ) from error
        workload_lines.extend(lines)
        rejection_lines.extend(rejected)
        parsed_metadata.append(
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
    if manifest.get("source_metadata") != parsed_metadata:
        raise VerificationError("NASA POWER manifest source metadata differs")
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict):
        raise VerificationError("NASA POWER manifest artifacts differ")
    for name, filename in (
        ("workload", WORKLOAD_FILENAME),
        ("row_digests", ROW_DIGEST_FILENAME),
        ("rejections", REJECTIONS_FILENAME),
    ):
        record = artifacts.get(name)
        content = (bundle / filename).read_bytes()
        if (
            not isinstance(record, dict)
            or not {"bytes", "path", "sha256"} <= set(record)
            or record.get("path") != filename
            or record.get("bytes") != len(content)
            or record.get("sha256") != sha256_hex(content)
        ):
            raise VerificationError(f"NASA POWER {name} digest differs")
    if set(artifacts) != {"workload", "row_digests", "rejections"}:
        raise VerificationError("NASA POWER manifest artifact set differs")
    workload = (bundle / WORKLOAD_FILENAME).read_bytes()
    expected_workload = (",".join(HEADER) + "\n").encode("ascii") + b"".join(workload_lines)
    expected_rejections = (
        b"row_id,reason,air_temperature_c,dew_point_c,source_relative_humidity_pct\n"
        + b"".join(rejection_lines)
    )
    if (
        workload != expected_workload
        or (bundle / REJECTIONS_FILENAME).read_bytes() != expected_rejections
    ):
        raise VerificationError("NASA POWER normalized artifacts differ from raw responses")
    try:
        rows = list(csv.reader(io.StringIO(workload.decode("ascii"), newline="")))
    except (UnicodeDecodeError, csv.Error) as error:
        raise VerificationError("NASA POWER workload is malformed") from error
    row_count = manifest.get("executable_row_count")
    rejected_row_count = manifest.get("rejected_row_count")
    if (
        not isinstance(row_count, int)
        or not isinstance(rejected_row_count, int)
        or row_count + rejected_row_count != source_row_count
    ):
        raise VerificationError("NASA POWER manifest row coverage differs")
    if not rows or tuple(rows[0]) != HEADER or len(rows) - 1 != row_count:
        raise VerificationError("NASA POWER workload shape differs")
    if len({row[0] for row in rows[1:]}) != row_count:
        raise VerificationError("NASA POWER row IDs are not unique")
    try:
        rejection_rows = list(
            csv.reader(
                io.StringIO((bundle / REJECTIONS_FILENAME).read_text(encoding="ascii"), newline="")
            )
        )
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise VerificationError("NASA POWER rejection ledger is malformed") from error
    rejection_header = (
        "row_id",
        "reason",
        "air_temperature_c",
        "dew_point_c",
        "source_relative_humidity_pct",
    )
    if not rejection_rows or tuple(rejection_rows[0]) != rejection_header:
        raise VerificationError("NASA POWER rejection ledger header differs")
    rejected_ids = {row[0] for row in rejection_rows[1:]}
    if len(rejection_rows) - 1 != rejected_row_count or len(rejected_ids) != rejected_row_count:
        raise VerificationError("NASA POWER rejected row count differs")
    if rejected_ids & {row[0] for row in rows[1:]}:
        raise VerificationError("NASA POWER executable and rejected rows overlap")
    row_digest_content = (bundle / ROW_DIGEST_FILENAME).read_bytes()
    expected_digests = b"row_id,sha256\n" + b"".join(
        row[0].encode("ascii")
        + b","
        + hashlib.sha256((",".join(row) + "\n").encode("ascii")).hexdigest().encode("ascii")
        + b"\n"
        for row in rows[1:]
    )
    if row_digest_content != expected_digests:
        raise VerificationError("NASA POWER row digests differ")
    return PowerBundleSummary(
        output=bundle,
        snapshot_id=str(snapshot["id"]),
        row_count=row_count,
        rejected_row_count=rejected_row_count,
        workload_sha256=sha256_hex(workload),
        manifest_sha256=sha256_hex((bundle / MANIFEST_FILENAME).read_bytes()),
    )
