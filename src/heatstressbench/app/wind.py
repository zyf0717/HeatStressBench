"""Shared, provenance-bound wind-height transformations."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

CONFIGURABLE_WIND_TARGETS = frozenset({"heatstress", "heatstress-r", "meteor"})


def wind_speed_2m_liljegren(
    wind_speed_10m_m_s: object,
    solar_radiation_w_m2: object,
    latitude_deg_north: object,
    longitude_deg_east: object,
    times: Sequence[datetime],
) -> np.ndarray:
    """Scale 10 m wind to 2 m with thermofeel's public Liljegren API."""

    import numpy as np
    import thermofeel
    from earthkit.meteo.solar.array import cos_solar_zenith_angle

    wind = np.asarray(wind_speed_10m_m_s, dtype=np.float64)
    radiation = np.asarray(solar_radiation_w_m2, dtype=np.float64)
    latitude = np.asarray(latitude_deg_north, dtype=np.float64)
    longitude = np.asarray(longitude_deg_east, dtype=np.float64)
    if (
        wind.ndim != 1
        or radiation.shape != wind.shape
        or latitude.shape != wind.shape
        or longitude.shape != wind.shape
        or len(times) != len(wind)
        or not np.isfinite(wind).all()
        or not np.isfinite(radiation).all()
        or not np.isfinite(latitude).all()
        or not np.isfinite(longitude).all()
        or (wind < 0).any()
        or (radiation < 0).any()
        or (np.abs(latitude) > 90).any()
        or (np.abs(longitude) > 180).any()
    ):
        raise ValueError("wind-height inputs differ")
    cosines = np.empty(len(wind), dtype=np.float64)
    groups: dict[datetime, list[int]] = {}
    for index, instant in enumerate(times):
        if not isinstance(instant, datetime):
            raise ValueError("wind-height timestamps differ")
        groups.setdefault(instant.replace(tzinfo=None), []).append(index)
    for instant, ordinals in groups.items():
        selected = np.asarray(ordinals, dtype=np.intp)
        cosines[selected] = cos_solar_zenith_angle(
            instant, latitude[selected], longitude[selected]
        )
    result = np.asarray(
        thermofeel.calculate_wind_speed_2m_liljegren(wind, cosines, radiation),
        dtype=np.float64,
    )
    if result.shape != wind.shape or not np.isfinite(result).all():
        raise ValueError("wind-height conversion differs")
    return result
