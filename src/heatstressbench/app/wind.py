"""Shared, provenance-bound wind-height transformations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

CONFIGURABLE_WIND_TARGETS = frozenset({"heatstress", "heatstress-r", "meteor"})
CONFIGURABLE_WIND_TERRAIN_TARGETS = frozenset(
    {
        "argonne-liljegren-c",
        "heatmetrics",
        "heatstress-jl",
        "kwodzicki-pywbgt",
        "lwbgt",
        "mdljts-wbgt",
    }
)


def effective_wind_terrains(
    targets: tuple[str, ...],
    values: Mapping[str, object] | None = None,
    *,
    variant: str | None = None,
) -> dict[str, str]:
    """Validate and complete native wind-terrain selections."""

    from heatstressbench.errors import RunError

    expected = set(targets) & CONFIGURABLE_WIND_TERRAIN_TARGETS
    supplied = {} if values is None else dict(values)
    if values is not None and set(supplied) != expected:
        raise RunError("target wind-terrain configuration differs")
    result = {target: supplied.get(target, "auto") for target in targets if target in expected}
    if any(
        not isinstance(value, str) or value not in ("urban", "rural", "auto")
        for value in result.values()
    ):
        raise RunError("target wind terrain differs")
    if variant is not None and variant != "era5" and "auto" in result.values():
        raise RunError("wind_terrain: auto requires ERA5; specify urban or rural")
    return result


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
        cosines[selected] = cos_solar_zenith_angle(instant, latitude[selected], longitude[selected])
    result = np.asarray(
        thermofeel.calculate_wind_speed_2m_liljegren(wind, cosines, radiation),
        dtype=np.float64,
    )
    if result.shape != wind.shape or not np.isfinite(result).all():
        raise ValueError("wind-height conversion differs")
    return result
