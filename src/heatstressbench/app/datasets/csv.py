"""Strict CSV provider for the canonical WBGT boundary."""

from __future__ import annotations

import csv
import difflib
import hashlib
import io
import json
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from heatstressbench.app.data.bundle import DatasetBundle, verify_dataset_bundle
from heatstressbench.app.datasets.canonical import (
    CANONICAL_UNITS,
    FIELDS,
    SCHEMA_ID,
    SUPPORTED_UNITS,
    StructuralRowError,
    canonical_row,
)
from heatstressbench.errors import BundleError
from heatstressbench.framework.records import canonical_json_bytes, sha256_hex

IMPORTER_ID = "hsb-csv-wbgt-v1"
MAPPING_FIELDS = frozenset({"columns", "constants", "format_version", "units"})


class CsvInputError(ValueError):
    def __init__(self, code: str, summary: str, *, detail: str | None = None) -> None:
        self.code = code
        self.summary = summary
        self.detail = detail
        super().__init__(summary)


@dataclass(frozen=True, slots=True)
class CsvRejection:
    source_line: int
    row_id: str
    field: str
    value: str
    reason: str


@dataclass(frozen=True, slots=True)
class CsvValidation:
    accepted_rows: tuple[tuple[str, ...], ...]
    rejections: tuple[CsvRejection, ...]
    ignored_headers: tuple[str, ...]
    source_sha256: str
    mapping: dict[str, object]
    mapping_bytes: bytes | None


def _mapping(path: Path | None) -> tuple[dict[str, object], bytes | None]:
    if path is None:
        value: dict[str, object] = {
            "columns": {field: field for field in FIELDS},
            "constants": {},
            "format_version": 1,
            "units": dict(CANONICAL_UNITS),
        }
        return value, None
    try:
        content = path.read_bytes()
        value = json.loads(content.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CsvInputError(
            "CSV_MAPPING", "CSV mapping is not valid UTF-8 JSON", detail=str(error)
        ) from error
    if not isinstance(value, dict):
        raise CsvInputError("CSV_MAPPING", "CSV mapping must be a JSON object")
    unknown = sorted(set(value) - MAPPING_FIELDS)
    if unknown:
        raise CsvInputError(
            "CSV_MAPPING", "CSV mapping contains unknown fields", detail=", ".join(unknown)
        )
    if value.get("format_version") != 1:
        raise CsvInputError("CSV_MAPPING", "CSV mapping format_version must equal 1")
    columns = value.get("columns", {})
    constants = value.get("constants", {})
    units = value.get("units", {})
    if not all(isinstance(item, dict) for item in (columns, constants, units)):
        raise CsvInputError(
            "CSV_MAPPING", "CSV mapping columns, constants, and units must be objects"
        )
    bound = set(columns) | set(constants)
    if set(columns) & set(constants) or bound != set(FIELDS):
        missing = sorted(set(FIELDS) - bound)
        duplicated = sorted(set(columns) & set(constants))
        raise CsvInputError(
            "CSV_MAPPING",
            "CSV mapping must bind every canonical field exactly once",
            detail=f"Missing: {missing}; duplicate bindings: {duplicated}.",
        )
    if any(not isinstance(field, str) or not field for field in columns.values()):
        raise CsvInputError("CSV_MAPPING", "Mapped source column names must be non-empty strings")
    source_columns = list(columns.values())
    if len(source_columns) != len(set(source_columns)):
        raise CsvInputError("CSV_MAPPING", "A source column cannot bind multiple canonical fields")
    unknown_units = sorted(set(units) - set(FIELDS))
    if unknown_units:
        raise CsvInputError(
            "CSV_MAPPING",
            "CSV mapping units contain unknown fields",
            detail=", ".join(unknown_units),
        )
    normalized_units = dict(CANONICAL_UNITS)
    for field, unit in units.items():
        if not isinstance(unit, str) or not unit:
            raise CsvInputError("CSV_MAPPING", f"CSV source unit must be a string: {field}")
        if unit not in SUPPORTED_UNITS[field]:
            raise CsvInputError(
                "CSV_MAPPING", f"CSV source unit is unsupported for {field}: {unit!r}"
            )
        normalized_units[field] = unit
    normalized = {
        "columns": dict(columns),
        "constants": dict(constants),
        "format_version": 1,
        "units": normalized_units,
    }
    return normalized, content


def _read_source(path: Path) -> tuple[bytes, str]:
    try:
        content = path.read_bytes()
        return content, content.decode("utf-8")
    except OSError as error:
        raise CsvInputError(
            "DATASET_SOURCE_MISSING", f"CSV source is unavailable: {path}", detail=str(error)
        ) from error
    except UnicodeDecodeError as error:
        raise CsvInputError(
            "CSV_ROW", "CSV source must be valid UTF-8", detail=str(error)
        ) from error


def validate_csv(source: Path, mapping_path: Path | None = None) -> CsvValidation:
    """Validate and canonicalize a CSV without writing output."""

    mapping, mapping_bytes = _mapping(mapping_path)
    source_bytes, text = _read_source(source)
    columns = mapping["columns"]
    constants = mapping["constants"]
    units = mapping["units"]
    assert isinstance(columns, dict) and isinstance(constants, dict) and isinstance(units, dict)
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    headers = reader.fieldnames
    if headers is None:
        raise CsvInputError("CSV_HEADERS", "CSV header is missing")
    if len(headers) != len(set(headers)):
        duplicates = sorted({field for field in headers if headers.count(field) > 1})
        raise CsvInputError(
            "CSV_HEADERS", "CSV header contains duplicate columns", detail=", ".join(duplicates)
        )
    actual = set(headers)
    required = set(columns.values())
    if mapping_path is None and actual != set(FIELDS):
        missing = sorted(set(FIELDS) - actual)
        unexpected = sorted(actual - set(FIELDS))
        suggestions = {
            field: matches[0]
            for field in unexpected
            if (matches := difflib.get_close_matches(field, missing, n=1))
        }
        raise CsvInputError(
            "CSV_HEADERS",
            "CSV headers do not match the canonical WBGT schema",
            detail=f"Missing: {missing}; unexpected: {unexpected}; suggestions: {suggestions}.",
        )
    if not required <= actual:
        raise CsvInputError(
            "CSV_HEADERS",
            "CSV source is missing mapped columns",
            detail=f"Missing: {sorted(required - actual)}.",
        )
    accepted: list[tuple[str, ...]] = []
    rejected: list[CsvRejection] = []
    seen: set[str] = set()
    try:
        for source_line, source_row in enumerate(reader, 2):
            if None in source_row or any(value is None for value in source_row.values()):
                raise CsvInputError(
                    "CSV_ROW",
                    f"CSV row {source_line} has a different field count from the header",
                )
            values = {
                field: source_row[str(columns[field])] if field in columns else constants[field]
                for field in FIELDS
            }
            try:
                row, issues = canonical_row(values, units)  # type: ignore[arg-type]
            except StructuralRowError as error:
                raise CsvInputError(
                    "CSV_ROW",
                    f"CSV row {source_line} is structurally invalid",
                    detail=f"{error.field}={error.value!r}: {error.reason}.",
                ) from error
            row_id = row[0]
            if row_id in seen:
                raise CsvInputError("CSV_ROW", f"CSV row_id is duplicated: {row_id}")
            seen.add(row_id)
            if issues:
                rejected.extend(
                    CsvRejection(source_line, row_id, issue.field, issue.value, issue.reason)
                    for issue in issues
                )
            else:
                accepted.append(row)
    except csv.Error as error:
        raise CsvInputError(
            "CSV_ROW", "CSV source is structurally malformed", detail=str(error)
        ) from error
    if not accepted:
        representative = rejected[0] if rejected else None
        detail = (
            f"First rejection: row {representative.source_line}, {representative.field}: {representative.reason}."
            if representative
            else "The CSV contains no data rows."
        )
        raise CsvInputError("CSV_ROW", "CSV import produced no executable rows", detail=detail)
    return CsvValidation(
        tuple(accepted),
        tuple(rejected),
        tuple(header for header in headers if header not in required),
        hashlib.sha256(source_bytes).hexdigest(),
        mapping,
        mapping_bytes,
    )


def _csv_bytes(header: tuple[str, ...], rows: list[tuple[str, ...]]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return stream.getvalue().encode("ascii")


def build_csv_bundle(source: Path, mapping_path: Path | None, output: Path) -> DatasetBundle:
    if output.exists() or output.is_symlink():
        raise BundleError(f"output already exists: {output}")
    try:
        validated = validate_csv(source, mapping_path)
    except CsvInputError as error:
        raise BundleError(
            error.summary if error.detail is None else f"{error.summary}: {error.detail}"
        ) from error
    source_bytes = source.read_bytes()
    mapping_digest = (
        sha256_hex(validated.mapping_bytes) if validated.mapping_bytes is not None else None
    )
    normalized_mapping = canonical_json_bytes(validated.mapping)
    transformation = canonical_json_bytes(
        {
            "ignored_source_columns": list(validated.ignored_headers),
            "importer": IMPORTER_ID,
            "mapping": validated.mapping,
            "mapping_sha256": mapping_digest,
        }
    )
    provenance = canonical_json_bytes(
        {"classification": "observed", "source_sha256": validated.source_sha256}
    )
    contents: dict[str, tuple[str, bytes]] = {
        "data": ("data.csv", _csv_bytes(FIELDS, list(validated.accepted_rows))),
        "provenance": ("provenance.json", provenance),
        "source": ("source/input.csv", source_bytes),
        "transformation": ("transformation.json", transformation),
    }
    if validated.mapping_bytes is not None:
        contents["mapping"] = ("source/mapping.json", validated.mapping_bytes)
    else:
        contents["mapping"] = ("source/effective-mapping.json", normalized_mapping)
    if validated.rejections:
        contents["rejections"] = (
            "rejections.csv",
            _csv_bytes(
                ("source_line", "row_id", "field", "value", "reason"),
                [
                    (
                        str(item.source_line),
                        item.row_id,
                        item.field,
                        item.value,
                        item.reason,
                    )
                    for item in validated.rejections
                ],
            ),
        )
    artifacts = [
        {"path": path, "role": role, "sha256": sha256_hex(content)}
        for role, (path, content) in sorted(contents.items())
    ]
    bundle_identity = {
        "importer": IMPORTER_ID,
        "mapping": validated.mapping,
        "mapping_sha256": mapping_digest,
        "source_sha256": validated.source_sha256,
    }
    manifest = canonical_json_bytes(
        {
            "artifacts": artifacts,
            "bundle_id": f"sha256:{sha256_hex(canonical_json_bytes(bundle_identity))}",
            "classification": "observed",
            "counts": {
                "accepted_rows": len(validated.accepted_rows),
                "rejected_rows": len({item.source_line for item in validated.rejections}),
            },
            "format_version": 1,
            "immutable_inputs": {
                "mapping_sha256": mapping_digest,
                "source_sha256": validated.source_sha256,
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
    temporary = Path(tempfile.mkdtemp(prefix="hsb-csv-", dir=output.parent.resolve()))
    try:
        for _, (path, content) in contents.items():
            destination = temporary / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
        (temporary / "manifest.json").write_bytes(manifest)
        temporary.replace(output)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return verify_dataset_bundle(output)
