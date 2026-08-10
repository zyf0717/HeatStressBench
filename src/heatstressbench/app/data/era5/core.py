"""Shared ERA5 source contracts and normalization primitives."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal

from heatstressbench.errors import BundleError

DATASET_ID = "reanalysis-era5-single-levels"
RETRIEVAL_CLIENT = "ecmwf-datastores-client"
VARIABLES = {
    "instantaneous": (
        "2m_temperature",
        "2m_dewpoint_temperature",
        "10m_u_component_of_wind",
        "10m_v_component_of_wind",
        "surface_pressure",
    ),
    "accumulated": (
        "surface_solar_radiation_downwards",
        "total_sky_direct_solar_radiation_at_surface",
    ),
    "land-sea-mask": ("land_sea_mask",),
}
NETCDF_NAMES = {
    "2m_temperature": "t2m",
    "2m_dewpoint_temperature": "d2m",
    "10m_u_component_of_wind": "u10",
    "10m_v_component_of_wind": "v10",
    "surface_pressure": "sp",
    "surface_solar_radiation_downwards": "ssrd",
    "total_sky_direct_solar_radiation_at_surface": "fdir",
    "land_sea_mask": "lsm",
}
EXPECTED_UNITS = {
    "t2m": {"K"},
    "d2m": {"K"},
    "u10": {"m s**-1", "m s-1", "m/s"},
    "v10": {"m s**-1", "m s-1", "m/s"},
    "sp": {"Pa"},
    "ssrd": {"J m**-2", "J m-2", "J/m^2"},
    "fdir": {"J m**-2", "J m-2", "J/m^2"},
    "lsm": {"1", "(0 - 1)", "dimensionless"},
}
REJECTION_CODES = {
    "non-finite-source-value",
    "dew-point-exceeds-air-temperature",
    "invalid-relative-humidity",
    "negative-ghi",
    "negative-direct-radiation",
    "direct-radiation-exceeds-ghi",
}


@dataclass(frozen=True, slots=True)
class RadiationResult:
    ghi_w_m2: float
    direct_horizontal_w_m2: float
    normalized_dhi_w_m2: float
    direct_fraction: float
    status: str


class RowRejection(ValueError):
    def __init__(self, reason_code: str) -> None:
        if reason_code not in REJECTION_CODES:
            raise AssertionError(f"unknown ERA5 rejection code: {reason_code}")
        super().__init__(reason_code)
        self.reason_code = reason_code


def coordinate_token(latitude: float, longitude: float) -> str:
    """Encode coordinates as signed ten-thousandth-degree integer tokens."""

    lat = Decimal(str(latitude)) * 10000
    lon = Decimal(str(longitude)) * 10000
    if lat != lat.to_integral_value() or lon != lon.to_integral_value():
        raise BundleError("ERA5 coordinate is not representable at 0.0001 degree")
    lat_int = int(lat)
    lon_int = int(lon)
    return (
        f"{'n' if lat_int >= 0 else 's'}{abs(lat_int):06d}-"
        f"{'e' if lon_int >= 0 else 'w'}{abs(lon_int):07d}"
    )


def derived_relative_humidity(air_temperature_c: float, dew_point_c: float) -> float:
    if not math.isfinite(air_temperature_c) or not math.isfinite(dew_point_c):
        raise RowRejection("non-finite-source-value")
    if dew_point_c > air_temperature_c:
        raise RowRejection("dew-point-exceeds-air-temperature")
    numerator = math.exp(17.67 * dew_point_c / (dew_point_c + 243.5))
    denominator = math.exp(17.67 * air_temperature_c / (air_temperature_c + 243.5))
    result = 100 * numerator / denominator
    if not math.isfinite(result) or result < -1e-9 or result > 100 + 1e-9:
        raise RowRejection("invalid-relative-humidity")
    return min(max(result, 0.0), 100.0)


def normalize_radiation(
    raw_ghi_w_m2: float,
    raw_direct_w_m2: float,
    *,
    tolerance_w_m2: float = 0.001,
    low_ghi_w_m2: float = 1.0,
) -> RadiationResult:
    if not math.isfinite(raw_ghi_w_m2) or not math.isfinite(raw_direct_w_m2):
        raise RowRejection("non-finite-source-value")
    if raw_ghi_w_m2 < -tolerance_w_m2:
        raise RowRejection("negative-ghi")
    if raw_direct_w_m2 < -tolerance_w_m2:
        raise RowRejection("negative-direct-radiation")
    flags: list[str] = []
    ghi = raw_ghi_w_m2
    direct = raw_direct_w_m2
    if ghi < 0:
        ghi = 0.0
        flags.append("negative-ghi-numerical-zero")
    if direct < 0:
        direct = 0.0
        flags.append("negative-direct-numerical-zero")
    if direct - ghi > tolerance_w_m2:
        raise RowRejection("direct-radiation-exceeds-ghi")
    if direct > ghi:
        direct = ghi
        flags.append("direct-closure-numerical-adjustment")
    if ghi <= low_ghi_w_m2:
        direct = 0.0
        diffuse = ghi
        fraction = 0.0
        flags.append("low-ghi-zero-direct")
    else:
        diffuse = ghi - direct
        fraction = direct / ghi
    status = "unchanged" if not flags else flags[0] if len(flags) == 1 else "combined-adjustment"
    return RadiationResult(ghi, direct, diffuse, fraction, status)


def _fixed(value: float, digits: int) -> str:
    if not math.isfinite(value):
        raise BundleError("cannot serialize non-finite ERA5 value")
    quantum = Decimal(1).scaleb(-digits)
    result = Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_EVEN)
    if result == 0:
        result = abs(result)
    return format(result, f".{digits}f")
