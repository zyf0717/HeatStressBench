# SPDX-License-Identifier: Apache-2.0
"""Build-time equivalence check for the version-pinned component composition."""

import numpy as np
import thermofeel
from thermofeel.liljegren import (
    CZA_MIN,
    MIN_WIND_10M,
    solve_globe,
    solve_wetbulb,
)

air_c = np.array([-20.0, 0.0, 20.0, 30.0, 45.0, 25.0, 25.0])
air_k = thermofeel.celsius_to_kelvin(air_c)
humidity = np.array([100.0, 75.0, 50.0, 30.0, 5.0, 80.0, 50.0])
pressure = np.array([500.0, 800.0, 1010.0, 1100.0, 1010.0, 1010.0, 1010.0])
wind = np.array([0.0, 0.62, 1.0, 5.0, 15.0, 2.0, 1.0])
solar = np.array([0.0, 15.0, 175.0, 675.0, 925.0, 1200.0, 500.0])
direct_fraction = np.array([-0.1, 0.0, 0.2, 0.8, 0.9, 1.1, 0.8])
cosine = np.array([-1.0, 0.0, 0.1, 0.5, 1.0, 0.2, CZA_MIN - 1e-12])

direct_k = thermofeel.calculate_wbgt_liljegren(
    air_k,
    humidity,
    pressure,
    wind,
    solar,
    direct_fraction,
    cosine,
    wind_scaling="liljegren",
)
speed = thermofeel.calculate_wind_speed_2m_liljegren(np.maximum(wind, MIN_WIND_10M), cosine, solar)
guarded_direct = np.clip(direct_fraction, 0.0, 0.9)
guarded_direct = np.where(cosine < CZA_MIN, 0.0, guarded_direct)
globe_c = solve_globe(air_k, humidity / 100.0, pressure, speed, solar, guarded_direct, cosine)
wet_c = solve_wetbulb(air_k, humidity / 100.0, pressure, speed, solar, guarded_direct, cosine, 1.0)
round_tripped_air_c = thermofeel.kelvin_to_celsius(air_k)
composed_k = thermofeel.celsius_to_kelvin(0.1 * round_tripped_air_c + 0.2 * globe_c + 0.7 * wet_c)

if not np.array_equal(direct_k, composed_k, equal_nan=True):
    raise RuntimeError("thermofeel component composition differs from public WBGT")
