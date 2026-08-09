"""Canonical WBGT input schema and row validation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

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
NUMERIC_FIELDS = frozenset(FIELDS) - {"row_id", "timestamp_utc"}
CANONICAL_UNITS = {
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
SUPPORTED_UNITS = {
    **{field: {unit} for field, unit in CANONICAL_UNITS.items()},
    "air_temperature_c": {"degC", "K", "degF"},
    "dew_point_c": {"degC", "K", "degF"},
    "wind_speed_m_s": {"m/s", "km/h"},
    "solar_radiation_w_m2": {"W/m2", "kW/m2"},
    "pressure_hpa": {"hPa", "Pa", "kPa"},
}


class StructuralRowError(ValueError):
    def __init__(self, field: str, value: object, reason: str) -> None:
        self.field = field
        self.value = value
        self.reason = reason
        super().__init__(f"{field}: {reason}")


@dataclass(frozen=True, slots=True)
class ScientificRejection:
    field: str
    value: str
    reason: str


def decimal_text(value: Decimal) -> str:
    if value == 0:
        return "0"
    rendered = format(value, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def _decimal(value: object, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise StructuralRowError(field, value, "not a decimal number") from error
    if not number.is_finite():
        raise StructuralRowError(field, value, "must be finite")
    return number


def _convert(value: object, field: str, unit: str) -> Decimal:
    number = _decimal(value, field)
    canonical = CANONICAL_UNITS[field]
    if unit == canonical:
        return number
    if field in {"air_temperature_c", "dew_point_c"}:
        if unit == "K":
            return number - Decimal("273.15")
        if unit == "degF":
            return (number - Decimal(32)) * Decimal(5) / Decimal(9)
    if field == "wind_speed_m_s" and unit == "km/h":
        return number / Decimal("3.6")
    if field == "solar_radiation_w_m2" and unit == "kW/m2":
        return number * Decimal(1000)
    if field == "pressure_hpa":
        if unit == "Pa":
            return number / Decimal(100)
        if unit == "kPa":
            return number * Decimal(10)
    raise StructuralRowError(field, value, f"unsupported source unit {unit!r}")


def canonical_row(
    values: dict[str, object], units: dict[str, str]
) -> tuple[tuple[str, ...], tuple[ScientificRejection, ...]]:
    """Parse structural values and report domain-invalid scientific values."""

    row_id = str(values["row_id"])
    if not row_id or any(character in row_id for character in ",\r\n"):
        raise StructuralRowError("row_id", row_id, "must be a non-empty CSV-safe identity")
    try:
        row_id.encode("ascii")
    except UnicodeEncodeError as error:
        raise StructuralRowError("row_id", row_id, "must be ASCII") from error
    timestamp = str(values["timestamp_utc"])
    try:
        datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as error:
        raise StructuralRowError(
            "timestamp_utc", timestamp, "must use YYYY-MM-DDTHH:MM:SSZ"
        ) from error
    numbers = {field: _convert(values[field], field, units[field]) for field in NUMERIC_FIELDS}
    rejected: list[ScientificRejection] = []

    def reject(field: str, reason: str) -> None:
        rejected.append(ScientificRejection(field, decimal_text(numbers[field]), reason))

    if numbers["dew_point_c"] > numbers["air_temperature_c"]:
        reject("dew_point_c", "dew point exceeds air temperature")
    if numbers["wind_speed_m_s"] < 0:
        reject("wind_speed_m_s", "wind speed is negative")
    if numbers["solar_radiation_w_m2"] < 0:
        reject("solar_radiation_w_m2", "solar radiation is negative")
    if not Decimal(-180) <= numbers["longitude_deg_east"] <= Decimal(180):
        reject("longitude_deg_east", "longitude is outside [-180, 180]")
    if not Decimal(-90) <= numbers["latitude_deg_north"] <= Decimal(90):
        reject("latitude_deg_north", "latitude is outside [-90, 90]")
    if numbers["pressure_hpa"] <= 0:
        reject("pressure_hpa", "pressure is not positive")
    if not Decimal(0) <= numbers["direct_fraction"] <= Decimal(1):
        reject("direct_fraction", "direct fraction is outside [0, 1]")
    if numbers["solar_radiation_w_m2"] == 0 and numbers["direct_fraction"] != 0:
        reject("direct_fraction", "direct fraction is nonzero when radiation is zero")

    row = tuple(
        row_id
        if field == "row_id"
        else timestamp
        if field == "timestamp_utc"
        else decimal_text(numbers[field])
        for field in FIELDS
    )
    return row, tuple(rejected)
