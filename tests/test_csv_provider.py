from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pytest

from heatstressbench.app.datasets.canonical import CANONICAL_UNITS, FIELDS
from heatstressbench.app.datasets.csv import CsvInputError, build_csv_bundle, validate_csv


def _row(**changes: str) -> dict[str, str]:
    values = {
        "row_id": "row-1",
        "air_temperature_c": "35",
        "dew_point_c": "25",
        "wind_speed_m_s": "1.5",
        "solar_radiation_w_m2": "800",
        "timestamp_utc": "2026-08-09T12:00:00Z",
        "longitude_deg_east": "103.8",
        "latitude_deg_north": "1.3",
        "pressure_hpa": "1013.25",
        "direct_fraction": "0.8",
    }
    values.update(changes)
    return values


def _csv(path: Path, headers: tuple[str, ...], rows: list[dict[str, str]]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=headers, lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    content = stream.getvalue().encode("utf-8")
    path.write_bytes(content)
    return content


def _mapping(path: Path, *, columns: dict[str, str], constants: dict[str, object]) -> Path:
    path.write_text(
        json.dumps(
            {
                "columns": columns,
                "constants": constants,
                "format_version": 1,
                "units": CANONICAL_UNITS,
            }
        ),
        encoding="utf-8",
    )
    return path


def test_exact_canonical_headers_are_accepted_in_any_order(tmp_path: Path) -> None:
    source = tmp_path / "input.csv"
    headers = tuple(reversed(FIELDS))
    _csv(source, headers, [_row()])

    result = validate_csv(source)

    assert len(result.accepted_rows) == 1
    assert result.accepted_rows[0][0] == "row-1"
    assert result.ignored_headers == ()


@pytest.mark.parametrize(
    ("headers", "detail"),
    [
        (FIELDS[:-1], "Missing"),
        ((*FIELDS, "extra"), "unexpected"),
    ],
)
def test_native_csv_requires_exact_field_set(
    tmp_path: Path, headers: tuple[str, ...], detail: str
) -> None:
    source = tmp_path / "input.csv"
    _csv(source, headers, [_row()])

    with pytest.raises(CsvInputError) as raised:
        validate_csv(source)

    assert raised.value.code == "CSV_HEADERS"
    assert detail in str(raised.value.detail)


def test_duplicate_headers_fail(tmp_path: Path) -> None:
    source = tmp_path / "input.csv"
    source.write_text(",".join((*FIELDS, "row_id")) + "\n", encoding="utf-8")
    with pytest.raises(CsvInputError, match="duplicate") as raised:
        validate_csv(source)
    assert raised.value.code == "CSV_HEADERS"


def test_mapping_binds_constants_converts_units_and_records_ignored_columns(
    tmp_path: Path,
) -> None:
    source = tmp_path / "input.csv"
    columns = {field: f"source_{field}" for field in FIELDS if field != "pressure_hpa"}
    source_row = {source_name: _row()[field] for field, source_name in columns.items()}
    source_row["source_air_temperature_c"] = "308.15"
    source_row["ignored"] = "metadata"
    _csv(source, (*columns.values(), "ignored"), [source_row])
    units = dict(CANONICAL_UNITS)
    units["air_temperature_c"] = "K"
    mapping = tmp_path / "mapping.json"
    mapping.write_text(
        json.dumps(
            {
                "columns": columns,
                "constants": {"pressure_hpa": "1013.25"},
                "format_version": 1,
                "units": units,
            }
        ),
        encoding="utf-8",
    )

    result = validate_csv(source, mapping)

    assert result.accepted_rows[0][1] == "35"
    assert result.ignored_headers == ("ignored",)


@pytest.mark.parametrize(
    "mutation",
    [
        "missing",
        "duplicate-binding",
        "source-column-reused",
        "unknown-field",
        "unsupported-unit",
    ],
)
def test_invalid_mapping_is_rejected(tmp_path: Path, mutation: str) -> None:
    source = tmp_path / "input.csv"
    _csv(source, FIELDS, [_row()])
    mapping_value: dict[str, object] = {
        "columns": {field: field for field in FIELDS},
        "constants": {},
        "format_version": 1,
        "units": dict(CANONICAL_UNITS),
    }
    columns = mapping_value["columns"]
    assert isinstance(columns, dict)
    if mutation == "missing":
        columns.pop("pressure_hpa")
    elif mutation == "duplicate-binding":
        mapping_value["constants"] = {"pressure_hpa": "1013.25"}
    elif mutation == "source-column-reused":
        columns["pressure_hpa"] = "direct_fraction"
    elif mutation == "unknown-field":
        mapping_value["transform"] = "guess"
    else:
        units = mapping_value["units"]
        assert isinstance(units, dict)
        units["pressure_hpa"] = "psi"
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps(mapping_value), encoding="utf-8")

    with pytest.raises(CsvInputError) as raised:
        validate_csv(source, mapping)
    assert raised.value.code == "CSV_MAPPING"


def test_structural_row_corruption_fails(tmp_path: Path) -> None:
    source = tmp_path / "input.csv"
    _csv(source, FIELDS, [_row(pressure_hpa="not-a-number")])
    with pytest.raises(CsvInputError, match="structurally invalid") as raised:
        validate_csv(source)
    assert raised.value.code == "CSV_ROW"


def test_scientific_rejections_are_explicit_and_valid_rows_survive(tmp_path: Path) -> None:
    source = tmp_path / "input.csv"
    _csv(source, FIELDS, [_row(), _row(row_id="row-2", latitude_deg_north="100")])

    result = validate_csv(source)

    assert len(result.accepted_rows) == 1
    assert result.rejections[0].field == "latitude_deg_north"
    assert result.rejections[0].value == "100"


def test_zero_executable_rows_fail_with_representative_rejection(tmp_path: Path) -> None:
    source = tmp_path / "input.csv"
    _csv(source, FIELDS, [_row(latitude_deg_north="100")])
    with pytest.raises(CsvInputError, match="no executable rows") as raised:
        validate_csv(source)
    assert "latitude_deg_north" in str(raised.value.detail)


def test_bundle_preserves_exact_source_mapping_and_rejections(tmp_path: Path) -> None:
    source = tmp_path / "input.csv"
    source_bytes = _csv(source, FIELDS, [_row(), _row(row_id="row-2", direct_fraction="2")])
    mapping = _mapping(
        tmp_path / "mapping.json",
        columns={field: field for field in FIELDS},
        constants={},
    )
    mapping_bytes = mapping.read_bytes()

    bundle = build_csv_bundle(source, mapping, tmp_path / "bundle")

    assert (bundle.root / "source/input.csv").read_bytes() == source_bytes
    assert (bundle.root / "source/mapping.json").read_bytes() == mapping_bytes
    assert bundle.accepted_rows == 1
    assert bundle.rejected_rows == 1
    assert "direct_fraction,2" in (bundle.root / "rejections.csv").read_text(encoding="ascii")
