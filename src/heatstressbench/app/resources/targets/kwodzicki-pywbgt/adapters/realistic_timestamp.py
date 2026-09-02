# SPDX-License-Identifier: Apache-2.0
"""Timestamp policy shared by the NASA POWER kwodzicki-pywbgt adapter."""

from __future__ import annotations

from datetime import datetime, timedelta

AVERAGING_PERIOD_MINUTES = 60.0


def resolve_geometry_times(
    supplied_times: list[datetime], source_starts: list[datetime]
) -> list[datetime]:
    """Validate interval-end transport and return kwodzicki-pywbgt's effective instants."""

    if len(supplied_times) != len(source_starts):
        raise ValueError("timestamp columns differ")
    geometry: list[datetime] = []
    for supplied, source_start in zip(supplied_times, source_starts, strict=True):
        if supplied != source_start + timedelta(hours=1):
            raise ValueError("supplied timestamp is not the source interval end")
        effective = supplied - timedelta(minutes=30)
        if effective != source_start + timedelta(minutes=30):
            raise ValueError("resolved geometry timestamp is not the interval midpoint")
        geometry.append(effective)
    return geometry
