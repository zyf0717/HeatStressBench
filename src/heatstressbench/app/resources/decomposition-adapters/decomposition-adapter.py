# SPDX-License-Identifier: Apache-2.0
"""In-target decomposition adapter for Python WBGT targets."""

from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import os
from pathlib import Path

import numpy as np

COMPONENT_HEADER = (
    "cycle_ordinal",
    "row_id",
    "row_ordinal",
    "wbgt_status",
    "wbgt_c",
    "tg_status",
    "tg_c",
    "tnwb_status",
    "tnwb_c",
)
EVIDENCE_HEADER = (
    "relative_humidity_percent",
    "air_vapour_pressure_hpa",
    "cosine_solar_zenith",
    "effective_solar_radiation_w_m2",
    "effective_direct_fraction",
    "effective_wind_speed_m_s",
    "effective_pressure_hpa",
    "atmospheric_emissivity",
    "wet_bulb_saturation_vapour_pressure_hpa",
)


def _component_evidence() -> bool:
    setting = os.environ.get("HSB_COMPONENT_EVIDENCE", "1")
    if setting not in {"0", "1"}:
        raise RuntimeError("component evidence setting is invalid")
    return setting == "1"


def _adapter():
    path = os.environ.get("HSB_SELECTED_ADAPTER", "/opt/adapter.py")
    spec = importlib.util.spec_from_file_location("target_adapter", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load target adapter")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _status(value: float) -> str:
    if np.isnan(value):
        return "non-convergent"
    if not np.isfinite(value):
        return "non-finite"
    return "ok"


def _field(value: float, status: str) -> str:
    return repr(float(value)) if status == "ok" else ""


def _component_field(value: float, *, available: bool = True) -> str:
    return _field(value, _status(value)) if available else ""


def _thermofeel(input_path: Path, component_evidence: bool):
    import thermofeel
    from thermofeel.liljegren import (
        CZA_MIN,
        MIN_WIND_10M,
        esat,
        solve_globe,
        solve_wetbulb,
    )

    adapter = _adapter()
    if hasattr(adapter, "load"):
        row_ids, arrays, timestamps = adapter.load(input_path)
    else:
        row_ids, arrays, timestamps = adapter.read_input(input_path, decomposition=True)
    air_k = thermofeel.celsius_to_kelvin(arrays["air_temperature_c"])
    dew_k = thermofeel.celsius_to_kelvin(arrays["dew_point_c"])
    humidity = thermofeel.calculate_relative_humidity_percent(air_k, dew_k)
    if hasattr(adapter, "solar_cosines"):
        cosines = adapter.solar_cosines(
            timestamps, arrays["latitude_deg_north"], arrays["longitude_deg_east"]
        )
    else:
        cosines = np.empty(len(timestamps))
        groups = {}
        for index, instant in enumerate(timestamps):
            groups.setdefault(instant, []).append(index)
        for instant, ordinals in groups.items():
            selected = np.asarray(ordinals)
            cosines[selected] = adapter.cos_solar_zenith_angle(
                instant,
                arrays["latitude_deg_north"][selected],
                arrays["longitude_deg_east"][selected],
            )
    speed = thermofeel.calculate_wind_speed_2m_liljegren(
        np.maximum(arrays["wind_speed_m_s"], MIN_WIND_10M),
        cosines,
        arrays["solar_radiation_w_m2"],
    )
    direct = np.clip(arrays["direct_fraction"], 0.0, 0.9)
    direct = np.where(cosines < CZA_MIN, 0.0, direct)
    globe = solve_globe(
        air_k,
        humidity / 100.0,
        arrays["pressure_hpa"],
        speed,
        arrays["solar_radiation_w_m2"],
        direct,
        cosines,
    )
    wet = solve_wetbulb(
        air_k,
        humidity / 100.0,
        arrays["pressure_hpa"],
        speed,
        arrays["solar_radiation_w_m2"],
        direct,
        cosines,
        1.0,
    )
    air_c = thermofeel.kelvin_to_celsius(air_k)
    wbgt_c = 0.1 * air_c + 0.2 * globe + 0.7 * wet
    wbgt = np.asarray(
        thermofeel.kelvin_to_celsius(thermofeel.celsius_to_kelvin(wbgt_c)),
        dtype=np.float64,
    )
    precomponents: tuple[np.ndarray, ...] = ()
    if component_evidence:
        air_vapour_pressure = humidity / 100.0 * esat(air_k)
        precomponents = (
            humidity,
            air_vapour_pressure,
            cosines,
            arrays["solar_radiation_w_m2"],
            direct,
            speed,
            arrays["pressure_hpa"],
            0.575 * air_vapour_pressure**0.143,
            esat(wet + 273.15),
        )
    return row_ids, globe, wet, wbgt, precomponents


def _kwodzicki_pywbgt(input_path: Path, config_path: Path, component_evidence: bool):
    import pywbgt
    from metpy.units import units

    adapter = _adapter()
    try:
        config = json.loads(config_path.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("run configuration differs") from error
    urban = adapter.wind_terrain(config)
    if hasattr(adapter, "load"):
        loaded = (
            adapter.load(input_path, automatic=True) if urban is None else adapter.load(input_path)
        )
        row_ids, arrays, timestamps = loaded[:3]
    else:
        row_ids, arrays, timestamps = adapter.read_input(input_path, decomposition=True)
    size = timestamps.size
    outputs = pywbgt.wbgt(
        timestamps,
        arrays["latitude_deg_north"],
        arrays["longitude_deg_east"],
        units.Quantity(arrays["solar_radiation_w_m2"].copy(), "watt/meter**2"),
        units.Quantity(arrays["pressure_hpa"], "hPa"),
        units.Quantity(arrays["air_temperature_c"], "degree_Celsius"),
        units.Quantity(arrays["dew_point_c"], "degree_Celsius"),
        units.Quantity(arrays["wind_speed_m_s"], "meter/second"),
        method="liljegren",
        urban=arrays["urban"] if urban is None else np.full(size, urban, dtype=np.int32),
        gmt=0,
        avg=float(getattr(adapter, "AVERAGING_PERIOD_MINUTES", 1.0)),
        zspeed=units.Quantity(10.0, "meter"),
        dT=units.Quantity(np.full(size, -1.0), "degree_Celsius"),
        min_speed=units.Quantity(2.0, "knot"),
        d_globe=units.Quantity(0.0508, "meter"),
    )

    def celsius(index: int) -> np.ndarray:
        return np.asarray(outputs[index].to("degree_Celsius").magnitude, dtype=np.float64)

    wet = celsius(2)
    precomponents: tuple[np.ndarray, ...] = ()
    if component_evidence:
        from metpy.calc import relative_humidity_from_dewpoint
        from pywbgt.solar import solar_parameters

        solar, cosine, direct = solar_parameters(
            timestamps,
            arrays["latitude_deg_north"],
            arrays["longitude_deg_east"],
            arrays["solar_radiation_w_m2"].copy(),
            gmt=0,
            avg=float(getattr(adapter, "AVERAGING_PERIOD_MINUTES", 1.0)),
        )
        returned_solar = np.asarray(outputs[4].to("watt/meter**2").magnitude, dtype=float)
        returned = np.isfinite(returned_solar)
        if not np.allclose(solar[returned], returned_solar[returned], rtol=0.0, atol=1e-4):
            raise RuntimeError("kwodzicki-pywbgt solar preprocessing replay differs")
        humidity_fraction = np.asarray(
            relative_humidity_from_dewpoint(
                units.Quantity(arrays["air_temperature_c"], "degree_Celsius"),
                units.Quantity(arrays["dew_point_c"], "degree_Celsius"),
            ).magnitude,
            dtype=float,
        )

        def esat(temperature_k: np.ndarray) -> np.ndarray:
            y = (temperature_k - 273.15) / (temperature_k - 32.18)
            return 1.004 * 6.1121 * np.exp(17.502 * y)

        air_vapour_pressure = humidity_fraction * esat(arrays["air_temperature_c"] + 273.15)
        precomponents = (
            100.0 * humidity_fraction,
            air_vapour_pressure,
            cosine,
            solar,
            direct,
            np.asarray(outputs[5].to("meter/second").magnitude, dtype=float),
            arrays["pressure_hpa"],
            0.575 * air_vapour_pressure**0.143,
            esat(wet + 273.15),
        )
    return row_ids, celsius(0), wet, celsius(3), precomponents


def _kong_huber_pywbgt(input_path: Path, output_path: Path, component_evidence: bool):
    adapter = _adapter()
    row_ids, arrays, timestamps = adapter.load(input_path)
    globe, wet, wbgt, evidence, _ = adapter.calculate_components(
        arrays, timestamps, output_path.parent, include_evidence=component_evidence
    )
    return row_ids, globe, wet, wbgt, evidence if component_evidence else ()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("cycles", type=int)
    parser.add_argument("target", choices=("thermofeel", "kong-huber-pywbgt", "kwodzicki-pywbgt"))
    parser.add_argument("config", type=Path)
    arguments = parser.parse_args()
    if arguments.cycles < 1:
        parser.error("cycles must be positive")
    config = json.loads(arguments.config.read_bytes())
    if (
        not isinstance(config, dict)
        or config.get("format_version") != 3
        or config.get("operation_id") != "liljegren-outdoor-wbgt-v1"
        or config.get("target_id") != arguments.target
    ):
        raise RuntimeError("run configuration differs")
    component_evidence = _component_evidence()
    layout = os.environ.get("HSB_RESULT_LAYOUT")
    if layout not in {"comparison", "evidence"} or (layout == "evidence") != component_evidence:
        raise RuntimeError("result layout and evidence setting differ")
    if arguments.target == "thermofeel":
        row_ids, globe, wet, wbgt, precomponents = _thermofeel(arguments.input, component_evidence)
    elif arguments.target == "kong-huber-pywbgt":
        row_ids, globe, wet, wbgt, precomponents = _kong_huber_pywbgt(
            arguments.input, arguments.output, component_evidence
        )
    else:
        row_ids, globe, wet, wbgt, precomponents = _kwodzicki_pywbgt(
            arguments.input, arguments.config, component_evidence
        )
    with arguments.output.open("w", encoding="ascii", newline="\n") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(COMPONENT_HEADER + (EVIDENCE_HEADER if component_evidence else ()))
        for cycle in range(1, arguments.cycles + 1):
            if not (len(row_ids) == len(globe) == len(wet) == len(wbgt)):
                raise RuntimeError("target component result lengths differ")
            for ordinal, (row_id, globe_value, wet_value, wbgt_value) in enumerate(
                zip(row_ids, globe, wet, wbgt),  # noqa: B905 - target supports Python 3.8
                start=1,
            ):
                statuses = tuple(_status(value) for value in (globe_value, wet_value, wbgt_value))
                row = (
                    cycle,
                    row_id,
                    ordinal,
                    statuses[2],
                    _field(wbgt_value, statuses[2]),
                    statuses[0],
                    _field(globe_value, statuses[0]),
                    statuses[1],
                    _field(wet_value, statuses[1]),
                )
                if component_evidence:
                    row += tuple(
                        _component_field(
                            values[ordinal - 1],
                            available=index != 8 or statuses[1] == "ok",
                        )
                        for index, values in enumerate(precomponents)
                    )
                writer.writerow(row)


if __name__ == "__main__":
    main()
