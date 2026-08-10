"""Canonical workload, digest, and manifest serialization."""

from __future__ import annotations

from collections.abc import Sequence

from heatstressbench.app.data.generator_n.generator import WorkloadRow
from heatstressbench.errors import GenerationError
from heatstressbench.framework.records import canonical_json_bytes, sha256_hex

WORKLOAD_HEADER = (
    b"row_id,air_temperature_c,dew_point_c,wind_speed_m_s,"
    b"solar_radiation_w_m2,timestamp_utc,longitude_deg_east,"
    b"latitude_deg_north,pressure_hpa,direct_fraction\n"
)
ROW_DIGEST_HEADER = b"row_id,sha256\n"


def fixed_decimal(value: int, scale: int, digits: int) -> str:
    """Format one scaled integer without binary floating point."""

    if scale != 10**digits:
        raise GenerationError("decimal scale must equal 10 raised to its digit count")
    sign = "-" if value < 0 else ""
    whole, fraction = divmod(abs(value), scale)
    return f"{sign}{whole}.{fraction:0{digits}d}"


def canonical_row_line(row: WorkloadRow) -> bytes:
    if row.timestamp_utc.utcoffset() is None or row.timestamp_utc.utcoffset().total_seconds() != 0:
        raise GenerationError("workload timestamps must be UTC instants")
    values = (
        row.row_id,
        fixed_decimal(row.air_temperature_micro_c, 1_000_000, 6),
        fixed_decimal(row.dew_point_micro_c, 1_000_000, 6),
        fixed_decimal(row.wind_speed_micro_m_s, 1_000_000, 6),
        fixed_decimal(row.solar_radiation_micro_w_m2, 1_000_000, 6),
        row.timestamp_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        fixed_decimal(row.longitude_micro_deg_east, 1_000_000, 6),
        fixed_decimal(row.latitude_micro_deg_north, 1_000_000, 6),
        fixed_decimal(row.pressure_micro_hpa, 1_000_000, 6),
        fixed_decimal(row.direct_fraction_nano, 1_000_000_000, 9),
    )
    try:
        return (",".join(values) + "\n").encode("ascii")
    except UnicodeEncodeError as error:
        raise GenerationError("canonical workload rows must contain ASCII only") from error


def serialize_workload(rows: Sequence[WorkloadRow]) -> bytes:
    return WORKLOAD_HEADER + b"".join(canonical_row_line(row) for row in rows)


def serialize_row_digests(rows: Sequence[WorkloadRow]) -> bytes:
    records = (
        f"{row.row_id},{sha256_hex(canonical_row_line(row))}\n".encode("ascii") for row in rows
    )
    return ROW_DIGEST_HEADER + b"".join(records)


__all__ = ["canonical_json_bytes", "sha256_hex"]
