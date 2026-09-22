"""Generated WBGT target configuration from dataset and target semantics."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from heatstressbench.app.catalog import load
from heatstressbench.app.wind import (
    CONFIGURABLE_WIND_TARGETS,
    CONFIGURABLE_WIND_TERRAIN_TARGETS,
)
from heatstressbench.errors import TargetError
from heatstressbench.framework.records import canonical_json, read_object, sha256_file

_OPERATION = "liljegren-outdoor-wbgt-v1"
TARGET_CONFIGURATION_FORMAT_VERSION = 3
_REALISTIC_CONTROLS = {
    "heatmetrics": {
        "air_temperature_c",
        "dew_point_c",
        "direct_radiation",
        "globe_diameter_m",
        "minimum_wind_speed_m_s",
        "pressure_hpa",
        "solar_geometry_midpoint",
        "solar_radiation_w_m2",
        "vertical_temperature_difference_c",
        "wind_measurement_height_m",
        "wind_speed_10m_m_s",
    },
    "heatstress": {
        "air_temperature_c",
        "dew_point_c",
        "solar_radiation_w_m2",
        "wind_speed_10m_m_s",
    },
    "heatstress-r": {
        "air_temperature_c",
        "dew_point_c",
        "direct_radiation",
        "globe_diameter_m",
        "minimum_wind_speed_m_s",
        "pressure_hpa",
        "solar_geometry_midpoint",
        "solar_radiation_w_m2",
        "solver_tolerances",
        "surface_albedo",
        "wind_speed_10m_m_s",
    },
    "heatstress-jl": {
        "air_temperature_c",
        "dew_point_c",
        "direct_radiation",
        "globe_diameter_m",
        "minimum_wind_speed_m_s",
        "pressure_hpa",
        "solar_geometry_midpoint",
        "solar_radiation_w_m2",
        "solver_tolerances",
        "surface_albedo",
        "vertical_temperature_difference_c",
        "wind_measurement_height_m",
        "wind_speed_10m_m_s",
    },
    "argonne-liljegren-c": {
        "air_temperature_c",
        "dew_point_c",
        "pressure_hpa",
        "solar_geometry_midpoint",
        "solar_radiation_w_m2",
        "vertical_temperature_difference_c",
        "wind_measurement_height_m",
        "wind_speed_10m_m_s",
    },
    "mdljts-wbgt": {
        "air_temperature_c",
        "dew_point_c",
        "pressure_hpa",
        "solar_geometry_midpoint",
        "solar_radiation_w_m2",
        "vertical_temperature_difference_c",
        "wind_measurement_height_m",
        "wind_speed_10m_m_s",
    },
    "meteor": {
        "air_temperature_c",
        "dew_point_c",
        "solar_radiation_w_m2",
        "wind_speed_10m_m_s",
    },
    "kong-huber-pywbgt": {
        "air_temperature_c",
        "dew_point_c",
        "pressure_hpa",
        "solar_geometry_midpoint",
        "solar_radiation_w_m2",
        "wind_measurement_height_m",
        "wind_speed_10m_m_s",
    },
    "kwodzicki-pywbgt": {
        "air_temperature_c",
        "dew_point_c",
        "pressure_hpa",
        "solar_geometry_midpoint",
        "solar_radiation_w_m2",
        "vertical_temperature_difference_c",
        "wind_measurement_height_m",
        "wind_speed_10m_m_s",
    },
    "lwbgt": {
        "air_temperature_c",
        "dew_point_c",
        "pressure_hpa",
        "solar_geometry_midpoint",
        "solar_radiation_w_m2",
        "vertical_temperature_difference_c",
        "wind_measurement_height_m",
        "wind_speed_10m_m_s",
    },
    "thermofeel": {
        "air_temperature_c",
        "dew_point_c",
        "direct_radiation",
        "pressure_hpa",
        "solar_geometry_midpoint",
        "solar_radiation_w_m2",
        "wind_speed_10m_m_s",
    },
}
_SCALARS = {
    "globe_diameter_m": ("black-globe diameter", "m", "0.0508"),
    "minimum_wind_speed_m_s": ("minimum solver wind speed", "m s-1", "0.13"),
    "solver_tolerances": (
        "root, residual, and dew-point tolerances",
        "K",
        "0.000001,0.0001,0.0001",
    ),
    "surface_albedo": ("surface shortwave albedo", "1", "0.45"),
    "wind_measurement_height_m": ("wind measurement height above surface", "m", "10"),
}
_LILJEGREN_VERTICAL_TEMPERATURE_POLICY = "fixed-positive-nocturnal-inversion-sign-v1"
_LILJEGREN_VERTICAL_TEMPERATURE_DIFFERENCE_C = "1"
_LILJEGREN_VERTICAL_TEMPERATURE_PROVENANCE = (
    "heatstressbench-supplied-missing-input-nocturnal-inversion-assumption"
)
_LILJEGREN_VERTICAL_TEMPERATURE_RATIONALE = (
    "Nominal positive upper-minus-lower temperature difference representing a nocturnal "
    "near-surface inversion when the source dataset lacks a vertical temperature profile. "
    "The Liljegren SRDT classifier uses only the sign of this value and only at night; the "
    "value is not an observed or estimated inversion strength."
)
_LILJEGREN_VERTICAL_TEMPERATURE_CITATIONS = [
    {
        "authors": ["Jielun Sun", "et al."],
        "doi": "10.1002/2015RG000487",
        "journal": "Reviews of Geophysics",
        "locator": "Abstract",
        "pages": "956-993",
        "title": "Review of wave-turbulence interactions in the stable atmospheric boundary layer",
        "url": "https://doi.org/10.1002/2015RG000487",
        "volume": "53",
        "year": 2015,
    },
    {
        "authors": [
            "Amandine Kaiser",
            "Davide Faranda",
            "Sebastian Krumscheid",
            "Danijel Belušić",
            "Nikki Vercauteren",
        ],
        "doi": "10.1175/JAS-D-19-0287.1",
        "journal": "Journal of the Atmospheric Sciences",
        "locator": "Introduction",
        "pages": "2921-2940",
        "title": "Detecting Regime Transitions of the Nocturnal and Polar Near-Surface Temperature Inversion",
        "url": "https://doi.org/10.1175/JAS-D-19-0287.1",
        "volume": "77",
        "year": 2020,
    },
]
_LILJEGREN_VERTICAL_TEMPERATURE_CONTROL = {
    "applicability": "nighttime SRDT stability classification",
    "citations": _LILJEGREN_VERTICAL_TEMPERATURE_CITATIONS,
    "derivation": "nominal positive value; only the sign is consumed by the nighttime classifier",
    "interpretation": "vertical temperature difference (upper minus lower)",
    "kind": "scalar",
    "policy": _LILJEGREN_VERTICAL_TEMPERATURE_POLICY,
    "provenance": _LILJEGREN_VERTICAL_TEMPERATURE_PROVENANCE,
    "rationale": _LILJEGREN_VERTICAL_TEMPERATURE_RATIONALE,
    "unit": "degC",
    "value": _LILJEGREN_VERTICAL_TEMPERATURE_DIFFERENCE_C,
}
_NATIVE_CONTROLS: dict[str, dict[str, object]] = {
    "heatmetrics": {
        "humidity_mapping": "heatmetrics-pressure-enhanced-esat-ratio-v1",
        "minimum_wind_speed_m_s": "0.5",
        "solar_geometry": "heatmetrics-hour-integrated-cosine",
        "terrain": "urban",
        "vertical_temperature_difference_c": _LILJEGREN_VERTICAL_TEMPERATURE_DIFFERENCE_C,
        "vertical_temperature_difference_policy": _LILJEGREN_VERTICAL_TEMPERATURE_POLICY,
        "vertical_temperature_difference_provenance": _LILJEGREN_VERTICAL_TEMPERATURE_PROVENANCE,
        "vertical_temperature_difference_rationale": (_LILJEGREN_VERTICAL_TEMPERATURE_RATIONALE),
        "wind_measurement_height_m": "10",
        "workers": "1",
    },
    "heatstress": {
        "direct_fraction": "0.8-fixed",
        "pressure_hpa": "1010-fixed",
        "timestamp_policy": "interval-start-utc-hour",
        "workers": "1",
    },
    "heatstress-r": {"workers": "1"},
    "heatstress-jl": {
        "diagnostics": "component-and-wind-height-aware",
        "terrain": "urban",
        "vertical_temperature_difference_c": _LILJEGREN_VERTICAL_TEMPERATURE_DIFFERENCE_C,
        "vertical_temperature_difference_policy": _LILJEGREN_VERTICAL_TEMPERATURE_POLICY,
        "vertical_temperature_difference_provenance": _LILJEGREN_VERTICAL_TEMPERATURE_PROVENANCE,
        "vertical_temperature_difference_rationale": (_LILJEGREN_VERTICAL_TEMPERATURE_RATIONALE),
        "wind_height_policy": "liljegren-stability-power-law",
        "workers": "1",
    },
    "argonne-liljegren-c": {
        "averaging_period_minutes": "0",
        "radiation_partition": "target-derived",
        "terrain": "urban",
        "vertical_temperature_difference_c": _LILJEGREN_VERTICAL_TEMPERATURE_DIFFERENCE_C,
        "vertical_temperature_difference_policy": _LILJEGREN_VERTICAL_TEMPERATURE_POLICY,
        "vertical_temperature_difference_provenance": _LILJEGREN_VERTICAL_TEMPERATURE_PROVENANCE,
        "vertical_temperature_difference_rationale": (_LILJEGREN_VERTICAL_TEMPERATURE_RATIONALE),
        "wind_measurement_height_m": "10",
        "workers": "1",
    },
    "mdljts-wbgt": {
        "averaging_period_minutes": "0",
        "radiation_partition": "target-derived",
        "terrain": "urban",
        "vertical_temperature_difference_c": _LILJEGREN_VERTICAL_TEMPERATURE_DIFFERENCE_C,
        "vertical_temperature_difference_policy": _LILJEGREN_VERTICAL_TEMPERATURE_POLICY,
        "vertical_temperature_difference_provenance": _LILJEGREN_VERTICAL_TEMPERATURE_PROVENANCE,
        "vertical_temperature_difference_rationale": (_LILJEGREN_VERTICAL_TEMPERATURE_RATIONALE),
        "wind_measurement_height_m": "10",
        "workers": "1",
    },
    "meteor": {
        "direct_fraction": "0.8-fixed",
        "humidity_mapping": "meteor-svp-ratio-v1",
        "pressure_hpa": "1010-fixed",
        "solar_geometry": "calendar-date-latitude-1200-utc",
        "surface_albedo": "0.4-fixed",
        "workers": "1",
    },
    "kong-huber-pywbgt": {
        "averaging_period_minutes": "60",
        "humidity_mapping": "hsb-bolton-dew-point-v1",
        "radiation_partition": "target-derived",
        "solver_cosine_policy": "documented-nonpositive-minus-0.5",
        "timestamp": {
            "effective_geometry_time": "upstream-integer-hour-truncation",
            "source_timestamp": "interval-midpoint",
            "supplied_target_timestamp": "interval-midpoint",
        },
        "wind_measurement_height_m": "10",
        "workers": "1",
    },
    "kwodzicki-pywbgt": {
        "radiation_partition": "target-derived",
        "terrain": "urban",
        "timestamp": {
            "averaging_period_minutes": "60",
            "effective_geometry_time": "interval-midpoint",
            "source_timestamp": "interval-start",
            "supplied_target_timestamp": "interval-end",
        },
        "vertical_temperature_difference_c": _LILJEGREN_VERTICAL_TEMPERATURE_DIFFERENCE_C,
        "vertical_temperature_difference_policy": _LILJEGREN_VERTICAL_TEMPERATURE_POLICY,
        "vertical_temperature_difference_provenance": _LILJEGREN_VERTICAL_TEMPERATURE_PROVENANCE,
        "vertical_temperature_difference_rationale": (_LILJEGREN_VERTICAL_TEMPERATURE_RATIONALE),
        "workers": "1",
    },
    "lwbgt": {
        "averaging_period_minutes": "0",
        "radiation_partition": "target-derived",
        "terrain": "urban",
        "vertical_temperature_difference_c": _LILJEGREN_VERTICAL_TEMPERATURE_DIFFERENCE_C,
        "vertical_temperature_difference_policy": _LILJEGREN_VERTICAL_TEMPERATURE_POLICY,
        "vertical_temperature_difference_provenance": _LILJEGREN_VERTICAL_TEMPERATURE_PROVENANCE,
        "vertical_temperature_difference_rationale": (_LILJEGREN_VERTICAL_TEMPERATURE_RATIONALE),
        "wind_measurement_height_m": "10",
        "workers": "1",
    },
    "thermofeel": {
        "wind_measurement_height_m": "10-fixed",
        "wind_scaling": "liljegren",
        "workers": "1",
    },
}
_MAPPING_REVISIONS = {
    "nasa-power": {
        "heatmetrics": "heatmetrics-nasa-power-native-v2",
        "heatstress": "heatstress-nasa-power-native-v4",
        "heatstress-r": "heatstress-r-nasa-power-native-v2",
        "heatstress-jl": "heatstress-jl-nasa-power-wind-height-v4",
        "argonne-liljegren-c": "argonne-liljegren-c-nasa-power-native-v5",
        "mdljts-wbgt": "mdljts-wbgt-nasa-power-native-v4",
        "meteor": "meteor-nasa-power-native-v1",
        "kong-huber-pywbgt": "kong-huber-pywbgt-nasa-power-native-v3",
        "kwodzicki-pywbgt": "kwodzicki-pywbgt-nasa-power-native-v4",
        "lwbgt": "lwbgt-nasa-power-native-v2",
        "thermofeel": "thermofeel-nasa-power-native-v2",
    },
    "era5": {
        "heatmetrics": "heatmetrics-era5-global-native-v2",
        "heatstress": "heatstress-era5-global-native-v4",
        "heatstress-r": "heatstress-r-era5-global-native-v2",
        "heatstress-jl": "heatstress-jl-era5-global-wind-height-v5",
        "argonne-liljegren-c": "argonne-liljegren-c-era5-global-native-v5",
        "mdljts-wbgt": "mdljts-wbgt-era5-global-native-v4",
        "meteor": "meteor-era5-global-native-v2",
        "kong-huber-pywbgt": "kong-huber-pywbgt-era5-global-native-v3",
        "kwodzicki-pywbgt": "kwodzicki-pywbgt-era5-global-native-v4",
        "lwbgt": "lwbgt-era5-global-native-v2",
        "thermofeel": "thermofeel-era5-global-native-v2",
    },
}
_DECOMPOSITION_DIRECT = {
    "heatmetrics": {"kind": "row-varying"},
    "heatstress": {"kind": "fixed", "value": "0.8"},
    "heatstress-r": {"kind": "row-varying"},
    "heatstress-jl": {"kind": "derived", "policy": "liljegren-clearness"},
    "argonne-liljegren-c": {"kind": "derived", "policy": "calc_solar_parameters"},
    "mdljts-wbgt": {"kind": "derived", "policy": "calc_solar_parameters"},
    "meteor": {"kind": "fixed", "value": "0.8"},
    "kong-huber-pywbgt": {"kind": "derived", "policy": "kong-native-fdir"},
    "kwodzicki-pywbgt": {"kind": "derived", "policy": "kwodzicki-pywbgt-clearness"},
    "lwbgt": {"kind": "derived", "policy": "calc_solar_parameters"},
    "thermofeel": {
        "kind": "row-varying-transformed",
        "policy": "clamp-0-0.9-and-low-solar-zero",
    },
}


@dataclass(frozen=True, slots=True)
class ResolvedTargetConfiguration:
    id: str
    target: str
    variant: str
    value: dict[str, object]
    content: bytes
    sha256: str
    capability_sha256: str


def _row_effective(variant: str, control: str) -> dict[str, object]:
    transformation = {
        "air_temperature_c": "identity-v1",
        "dew_point_c": "identity-v1",
        "wind_speed_10m_m_s": "identity-v1",
        "solar_radiation_w_m2": (
            "hourly-mean-flux-identity-v1"
            if variant == "nasa-power"
            else "era5-hourly-mean-identity-v1"
        ),
        "pressure_hpa": "pressure-kpa-to-hpa-v1" if variant == "nasa-power" else "identity-v1",
        "solar_geometry_midpoint": (
            "interval-start-plus-30m-v1" if variant == "nasa-power" else "identity-v1"
        ),
        "direct_radiation": (
            "normalized-radiation-partition-v1"
            if variant == "nasa-power"
            else "era5-closure-normalized-partition-v1"
        ),
    }[control]
    fields: str | list[str] = {
        "air_temperature_c": "air_temperature_c",
        "dew_point_c": "dew_point_c",
        "wind_speed_10m_m_s": "wind_speed_10m_m_s",
        "solar_radiation_w_m2": "ghi_w_m2",
        "pressure_hpa": "pressure_hpa",
        "solar_geometry_midpoint": (
            "interval_start_utc" if variant == "nasa-power" else "solar_geometry_time_utc"
        ),
        "direct_radiation": ["ghi_w_m2", "normalized_dhi_w_m2"],
    }[control]
    interpretation, unit = {
        "air_temperature_c": ("2 m air temperature", "degC"),
        "dew_point_c": ("2 m dew or frost point", "degC"),
        "wind_speed_10m_m_s": ("10 m wind speed", "m s-1"),
        "solar_radiation_w_m2": ("hourly mean global horizontal irradiance", "W m-2"),
        "pressure_hpa": ("surface pressure", "hPa"),
        "solar_geometry_midpoint": ("solar geometry at hourly interval midpoint", "UTC instant"),
        "direct_radiation": (
            "closure-normalized horizontal direct and diffuse partition",
            "dimensionless fraction and W m-2",
        ),
    }[control]
    return {
        "interpretation": interpretation,
        "kind": "row-varying",
        "source_field": fields,
        "transformation": transformation,
        "unit": unit,
    }


def _realistic_control(variant: str, target: str, control: str) -> dict[str, object]:
    if control == "vertical_temperature_difference_c" and target in {
        "argonne-liljegren-c",
        "heatmetrics",
        "heatstress-jl",
        "kwodzicki-pywbgt",
        "lwbgt",
        "mdljts-wbgt",
    }:
        effective = dict(_LILJEGREN_VERTICAL_TEMPERATURE_CONTROL)
    elif control in _SCALARS:
        interpretation, unit, value = _SCALARS[control]
        if control == "minimum_wind_speed_m_s" and target == "heatstress-jl":
            interpretation = "minimum solver wind speed after height adjustment"
        elif control == "minimum_wind_speed_m_s" and target == "heatmetrics":
            value = "0.5"
        effective: dict[str, object] = {
            "interpretation": interpretation,
            "kind": "scalar",
            "transformation": (
                "ordered-root-residual-dew-v1" if control == "solver_tolerances" else "identity-v1"
            ),
            "unit": unit,
            "value": value,
        }
    else:
        effective = _row_effective(variant, control)
    record: dict[str, object] = {
        "capability_status": "passed",
        "effective": effective,
        "semantic_id": control,
    }
    if control == "direct_radiation":
        record["transport"] = (
            "GHI plus normalized DHI" if target == "heatstress-jl" else "canonical direct fraction"
        )
    elif control == "solar_geometry_midpoint":
        record["transport"] = (
            "interval-end timestamp minus half of 60-minute average"
            if target == "kwodzicki-pywbgt"
            else "midpoint timestamp"
        )
    return record


def _realistic(variant: str, target: str, version: str) -> dict[str, object]:
    source = (
        {"snapshot_id": "hsb-wbgt-nasa-power-hourly-v3"}
        if variant == "nasa-power"
        else {
            "preset_id": "era5-global",
            "schema_id": "hsb-wbgt-era5-global-hourly-monthly-v2",
        }
    )
    return {
        "configuration_id": f"hsb-resolved-wbgt-{variant}-{target}-v4",
        "controls": {
            control: _realistic_control(variant, target, control)
            for control in sorted(_REALISTIC_CONTROLS[target])
        },
        "format_version": TARGET_CONFIGURATION_FORMAT_VERSION,
        "mapping_revision": _MAPPING_REVISIONS[variant][target],
        "mode": "native-use",
        "native_controls": dict(_NATIVE_CONTROLS[target]),
        "operation_id": _OPERATION,
        "source": source,
        "target_id": target,
        "target_version": version,
    }


def _wind_input(variant: str, height_m: int) -> dict[str, object]:
    if height_m == 10:
        transformation = "identity-v1"
        source_field = (
            "wind_speed_10m_m_s" if variant in {"nasa-power", "era5"} else "wind_speed_m_s"
        )
        source_height_m = 10
    elif variant == "nasa-power":
        transformation = "nasa-power-native-ws2m-v1"
        source_field = "wind_speed_2m_m_s"
        source_height_m = 2
    else:
        transformation = "thermofeel-liljegren-urban-v1"
        source_field = "wind_speed_10m_m_s" if variant == "era5" else "wind_speed_m_s"
        source_height_m = 10
    return {
        "height_m": height_m,
        "source_field": source_field,
        "source_height_m": source_height_m,
        "target_field": "wind_speed_m_s",
        "transformation": transformation,
        **(
            {
                "minimum_wind_speed_m_s": "0.13",
                "solar_geometry": "earthkit-meteo-cos-solar-zenith-angle",
                "stability_profile": "pasquill-gifford-urban",
            }
            if transformation == "thermofeel-liljegren-urban-v1"
            else {}
        ),
    }


def _generated(
    target: str,
    version: str,
    capability: dict[str, Any],
    capability_digest: str,
) -> dict[str, object]:
    return {
        "capability": {
            "mapping_revision": capability["mapping_revision"],
            "sha256": capability_digest,
        },
        "configuration_id": f"hsb-resolved-wbgt-generated-{target}-v4",
        "controls": capability["controls"],
        "format_version": TARGET_CONFIGURATION_FORMAT_VERSION,
        "operation_id": _OPERATION,
        "source": {"schema_id": "hsb-wbgt-input-v1"},
        "target_id": target,
        "target_version": version,
    }


def _decomposition(target: str, version: str) -> dict[str, object]:
    return {
        "configuration_id": f"hsb-resolved-wbgt-decomposition-{target}-v4",
        "controls": {
            "direct_fraction": _DECOMPOSITION_DIRECT[target],
            "pressure_hpa": (
                {"kind": "fixed", "value": "1010"}
                if target in {"heatstress", "meteor"}
                else {"kind": "row-varying"}
            ),
            "timestamp_policy": "utc-hour",
        },
        "format_version": TARGET_CONFIGURATION_FORMAT_VERSION,
        "operation_id": _OPERATION,
        "source": {"schema_id": "hsb-wbgt-decomposition-sweep-v2"},
        "target_id": target,
        "target_version": version,
    }


def resolve_target_configuration(
    target: str,
    variant: str,
    version: str | None = None,
    *,
    wind_height_m: int = 10,
    wind_terrain: str | None = None,
    wind_terrain_source: dict[str, object] | None = None,
) -> ResolvedTargetConfiguration:
    """Generate one immutable target-effective configuration without a static matrix."""

    _, recipe_path, _ = load("targets", target)
    capability_path = Path(recipe_path).parent / "capabilities.json"
    capability = read_object(capability_path)
    capability_digest = sha256_file(capability_path)
    from heatstressbench.app.targets.versions import default_version

    resolved_version = version or default_version(target)
    if (
        capability.get("target_id") != target
        or capability.get("operation_id") != _OPERATION
        or not isinstance(capability.get("controls"), dict)
    ):
        raise TargetError(f"target capability is invalid: {target}")
    if (
        isinstance(wind_height_m, bool)
        or wind_height_m not in {2, 10}
        or (target not in CONFIGURABLE_WIND_TARGETS and wind_height_m != 10)
    ):
        raise TargetError(f"target wind height is unavailable: {target}/{wind_height_m}")
    if target in CONFIGURABLE_WIND_TERRAIN_TARGETS:
        wind_terrain = "auto" if wind_terrain is None else wind_terrain
        if not isinstance(wind_terrain, str) or wind_terrain not in ("urban", "rural", "auto"):
            raise TargetError(f"target wind terrain is unavailable: {target}/{wind_terrain}")
        if wind_terrain == "auto" and variant != "era5":
            raise TargetError("wind_terrain: auto requires ERA5; specify urban or rural")
    elif wind_terrain is not None:
        raise TargetError(f"target wind terrain is unavailable: {target}/{wind_terrain}")
    if variant == "generated":
        value = _generated(target, resolved_version, capability, capability_digest)
    elif variant == "decomposition":
        value = _decomposition(target, resolved_version)
    elif variant in {"nasa-power", "era5"}:
        value = _realistic(variant, target, resolved_version)
    else:
        raise TargetError(f"target configuration is unavailable: {target}/{variant}")
    if target in CONFIGURABLE_WIND_TARGETS:
        value["wind_input"] = _wind_input(variant, wind_height_m)
        value["configuration_id"] = f"hsb-resolved-wbgt-{variant}-{target}-wind-{wind_height_m}m-v4"
    if wind_terrain is not None:
        controls = value["controls"]
        assert isinstance(controls, dict)
        controls["wind_terrain"] = (
            {"kind": "column", "value": "urban"}
            if wind_terrain == "auto"
            else {"kind": "scalar", "value": wind_terrain}
        )
        if wind_terrain == "auto" and wind_terrain_source is not None:
            value["wind_terrain_source"] = wind_terrain_source
        native_controls = value.get("native_controls")
        if isinstance(native_controls, dict):
            native_controls["terrain"] = wind_terrain
        value["configuration_id"] = (
            f"hsb-resolved-wbgt-{variant}-{target}-wind-terrain-{wind_terrain}-"
            f"v{5 if wind_terrain == 'auto' else 4}"
        )
    content = canonical_json(value)
    return ResolvedTargetConfiguration(
        str(value["configuration_id"]),
        target,
        variant,
        value,
        content,
        hashlib.sha256(content).hexdigest(),
        capability_digest,
    )
