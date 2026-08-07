"""Deterministic declarative CSV-to-WBGT dataset bundle construction."""

from __future__ import annotations

import csv
import io
import json
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from heatstressbench.app.data.bundle import DatasetBundle, verify_dataset_bundle
from heatstressbench.errors import BundleError, GenerationError
from heatstressbench.framework.records import canonical_json_bytes, sha256_hex

IMPORTER_ID = "hsb-local-csv-wbgt-v1"
SCHEMA_ID = "hsb-wbgt-dataset-v1"
FIELDS = (
    "row_id",
    "air_temperature_c",
    "dew_point_c",
    "wind_speed_m_s",
    "solar_radiation_w_m2",
    "timestamp_utc",
    "longitude_deg_east",
    "latitude_deg_north",
    "pressure_hpa",
    "direct_fraction",
)
UNITS = {
    "row_id": "identity",
    "air_temperature_c": "degC",
    "dew_point_c": "degC",
    "wind_speed_m_s": "m/s",
    "solar_radiation_w_m2": "W/m2",
    "timestamp_utc": "UTC",
    "longitude_deg_east": "degree_east",
    "latitude_deg_north": "degree_north",
    "pressure_hpa": "hPa",
    "direct_fraction": "1",
}
MAPPING_KEYS = {
    "columns",
    "constants",
    "domain",
    "format_version",
    "source",
    "timestamp",
    "transformation",
    "units",
}


@dataclass(frozen=True, slots=True)
class _RejectedRow:
    source_line: int
    row_id: str
    reason: str


def _mapping(path: Path) -> tuple[dict[str, object], bytes]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError("CSV mapping is invalid JSON") from error
    if not isinstance(value, dict) or not MAPPING_KEYS.issubset(value):
        raise BundleError("CSV mapping is incomplete")
    if value["format_version"] != 1 or value["domain"] != "wbgt":
        raise BundleError("CSV mapping format or domain differs")
    if value["timestamp"] != {"interpretation": "utc-whole-second"}:
        raise BundleError("CSV timestamp interpretation differs")
    for key in ("source", "transformation"):
        if not isinstance(value[key], dict):
            raise BundleError(f"CSV mapping {key} record differs")
    source = value["source"]
    if not {"classification", "id", "rights_reference"} <= set(source) or source[
        "classification"
    ] not in {"generated", "observed", "model-derived", "mixed"}:
        raise BundleError("CSV source identity differs")
    if not all(
        isinstance(source[field], str) and source[field]
        for field in ("classification", "id", "rights_reference")
    ):
        raise BundleError("CSV source values must be non-empty strings")
    transformation = value["transformation"]
    if "id" not in transformation or not isinstance(transformation["id"], str):
        raise BundleError("CSV transformation identity differs")
    columns = value["columns"]
    constants = value["constants"]
    units = value["units"]
    if not all(isinstance(record, dict) for record in (columns, constants, units)):
        raise BundleError("CSV columns, constants, and units must be objects")
    if set(columns) & set(constants) or set(columns) | set(constants) != set(FIELDS):
        raise BundleError("CSV mapping must bind every canonical field exactly once")
    if "row_id" not in columns or "timestamp_utc" not in columns:
        raise BundleError("row identity and timestamp must be source columns")
    if units != UNITS:
        raise BundleError("CSV source units differ from canonical WBGT units")
    if not all(isinstance(item, str) and item for item in columns.values()):
        raise BundleError("CSV source column names must be non-empty strings")
    if not all(isinstance(item, (str, int, float)) for item in constants.values()):
        raise BundleError("CSV constants must be scalar values")
    try:
        return value, canonical_json_bytes(value)
    except (GenerationError, UnicodeEncodeError) as error:
        raise BundleError("CSV mapping must use canonical ASCII values") from error


def _row_id(value: str) -> str:
    if not value or any(character in value for character in ",\r\n"):
        raise BundleError("source row ID is unusable")
    try:
        value.encode("ascii")
    except UnicodeEncodeError as error:
        raise BundleError("source row ID must be ASCII") from error
    return value


def _decimal(value: object, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"invalid-{field}") from error
    if not number.is_finite():
        raise ValueError(f"invalid-{field}")
    return number


def _decimal_text(value: Decimal) -> str:
    if value == 0:
        return "0"
    rendered = format(value, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def _canonical_row(values: dict[str, object]) -> list[str]:
    row_id = _row_id(str(values["row_id"]))
    try:
        timestamp = str(values["timestamp_utc"])
        datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as error:
        raise ValueError("invalid-timestamp_utc") from error
    numbers = {
        field: _decimal(values[field], field)
        for field in FIELDS
        if field not in {"row_id", "timestamp_utc"}
    }
    if numbers["dew_point_c"] > numbers["air_temperature_c"]:
        raise ValueError("dew-point-above-air-temperature")
    if numbers["wind_speed_m_s"] < 0:
        raise ValueError("negative-wind-speed")
    if numbers["solar_radiation_w_m2"] < 0:
        raise ValueError("negative-solar-radiation")
    if not -180 <= numbers["longitude_deg_east"] <= 180:
        raise ValueError("longitude-out-of-range")
    if not -90 <= numbers["latitude_deg_north"] <= 90:
        raise ValueError("latitude-out-of-range")
    if numbers["pressure_hpa"] <= 0:
        raise ValueError("nonpositive-pressure")
    if not 0 <= numbers["direct_fraction"] <= 1:
        raise ValueError("direct-fraction-out-of-range")
    if numbers["solar_radiation_w_m2"] == 0 and numbers["direct_fraction"] != 0:
        raise ValueError("nonzero-direct-fraction-with-zero-radiation")
    return [
        row_id
        if field == "row_id"
        else timestamp
        if field == "timestamp_utc"
        else _decimal_text(numbers[field])
        for field in FIELDS
    ]


def _csv_bytes(header: tuple[str, ...], rows: list[list[str]]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return stream.getvalue().encode("ascii")


def build_local_csv_bundle(source: Path, mapping_path: Path, output: Path) -> DatasetBundle:
    if output.exists():
        raise BundleError(f"output already exists: {output}")
    mapping, mapping_bytes = _mapping(mapping_path)
    columns = mapping["columns"]
    constants = mapping["constants"]
    try:
        source_bytes = source.read_bytes()
        text = source_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise BundleError("source CSV is unavailable or not UTF-8") from error
    reader = csv.DictReader(io.StringIO(text, newline=""))
    required_headers = set(columns.values())
    if reader.fieldnames is None or len(reader.fieldnames) != len(set(reader.fieldnames)):
        raise BundleError("source CSV header is missing or duplicated")
    if not required_headers <= set(reader.fieldnames):
        raise BundleError("source CSV is missing a mapped column")
    accepted: list[list[str]] = []
    rejected: list[_RejectedRow] = []
    seen: set[str] = set()
    row_id_column = columns["row_id"]
    for source_line, row in enumerate(reader, 2):
        raw_id = row.get(row_id_column, "")
        row_id = _row_id(raw_id)
        if row_id in seen:
            raise BundleError(f"duplicate source row ID: {row_id}")
        seen.add(row_id)
        values = {
            field: row[columns[field]] if field in columns else constants[field] for field in FIELDS
        }
        try:
            accepted.append(_canonical_row(values))
        except (ValueError, KeyError) as error:
            rejected.append(_RejectedRow(source_line, row_id, str(error)))
    if not accepted:
        raise BundleError("CSV import produced no accepted rows")
    data = _csv_bytes(FIELDS, accepted)
    rejection_bytes = (
        _csv_bytes(
            ("source_line", "row_id", "reason"),
            [[str(item.source_line), item.row_id, item.reason] for item in rejected],
        )
        if rejected
        else None
    )
    source_sha = sha256_hex(source_bytes)
    mapping_sha = sha256_hex(mapping_bytes)
    bundle_digest = sha256_hex(
        canonical_json_bytes(
            {"importer": IMPORTER_ID, "mapping_sha256": mapping_sha, "source_sha256": source_sha}
        )
    )
    provenance = canonical_json_bytes(
        {
            "classification": mapping["source"]["classification"],
            "rights_reference": mapping["source"]["rights_reference"],
            "source_id": mapping["source"]["id"],
            "source_sha256": source_sha,
        }
    )
    transformation = canonical_json_bytes(
        {
            "id": mapping["transformation"]["id"],
            "importer": IMPORTER_ID,
            "mapping": mapping,
            "mapping_sha256": mapping_sha,
        }
    )
    contents = {
        "data": ("data.csv", data),
        "provenance": ("provenance.json", provenance),
        "transformation": ("transformation.json", transformation),
    }
    if rejection_bytes is not None:
        contents["rejections"] = ("rejections.csv", rejection_bytes)
    artifacts = [
        {"path": filename, "role": role, "sha256": sha256_hex(content)}
        for role, (filename, content) in sorted(contents.items())
    ]
    manifest = canonical_json_bytes(
        {
            "artifacts": artifacts,
            "bundle_id": f"sha256:{bundle_digest}",
            "classification": mapping["source"]["classification"],
            "counts": {"accepted_rows": len(accepted), "rejected_rows": len(rejected)},
            "format_version": 1,
            "immutable_inputs": {
                "mapping_sha256": mapping_sha,
                "source_sha256": source_sha,
            },
            "schema_id": SCHEMA_ID,
            "source": {"path": "provenance.json", "sha256": sha256_hex(provenance)},
            "transformation": {
                "path": "transformation.json",
                "sha256": sha256_hex(transformation),
            },
        }
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix="hsb-local-csv-", dir=output.parent.resolve()))
    try:
        for _, (filename, content) in contents.items():
            (temporary / filename).write_bytes(content)
        (temporary / "manifest.json").write_bytes(manifest)
        temporary.replace(output)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return verify_dataset_bundle(output)
