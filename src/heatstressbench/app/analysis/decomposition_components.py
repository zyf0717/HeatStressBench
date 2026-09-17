"""Validation and comparable diagnostics for committed decomposition evidence."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from heatstressbench.app.analysis.results import STATUSES, read_results
from heatstressbench.app.results import COMPONENT_HEADER
from heatstressbench.app.run.manifests import load_run
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.records import safe_relative

RAW_PRECOMPONENTS = COMPONENT_HEADER[9:]
PROBE_REPRODUCTION_TOLERANCE_C = 1e-3
COMPONENT_RECOMPOSITION_TOLERANCE_C = 1e-3


@dataclass(frozen=True, slots=True)
class ComponentMetric:
    slug: str
    label: str
    unit: str
    status_column: str
    value_column: str
    within: float
    provenance: str


COMPONENT_METRICS = (
    ComponentMetric(
        "tg",
        "Globe temperature (Tg)",
        "°C",
        "tg_status",
        "tg_c",
        1.0,
        "target-native/replayed",
    ),
    ComponentMetric(
        "tnwb",
        "Natural wet-bulb temperature (Tnwb)",
        "°C",
        "tnwb_status",
        "tnwb_c",
        1.0,
        "target-native/replayed",
    ),
)
PRECOMPONENT_METRICS = (
    ComponentMetric(
        "effective-pressure",
        "Effective pressure",
        "hPa",
        "effective_pressure_hpa__status",
        "effective_pressure_hpa",
        1.0,
        "target-native/replayed",
    ),
    ComponentMetric(
        "relative-humidity",
        "Relative humidity",
        "percentage points",
        "relative_humidity_percent__status",
        "relative_humidity_percent",
        1.0,
        "target-native/replayed",
    ),
    ComponentMetric(
        "air-vapour-pressure",
        "Air vapour pressure",
        "hPa",
        "air_vapour_pressure_hpa__status",
        "air_vapour_pressure_hpa",
        0.5,
        "target-native/replayed",
    ),
    ComponentMetric(
        "cosine-solar-zenith",
        "Cosine of solar zenith",
        "1",
        "cosine_solar_zenith__status",
        "cosine_solar_zenith",
        0.1,
        "target-native/replayed",
    ),
    ComponentMetric(
        "effective-solar-radiation",
        "Effective solar radiation",
        "W m^-2",
        "effective_solar_radiation_w_m2__status",
        "effective_solar_radiation_w_m2",
        1.0,
        "target-native/replayed",
    ),
    ComponentMetric(
        "effective-direct-fraction",
        "Effective direct fraction",
        "1",
        "effective_direct_fraction__status",
        "effective_direct_fraction",
        0.1,
        "target-native/replayed",
    ),
    ComponentMetric(
        "effective-wind-speed",
        "Effective wind speed",
        "m s^-1",
        "effective_wind_speed_m_s__status",
        "effective_wind_speed_m_s",
        0.5,
        "target-native/replayed",
    ),
    ComponentMetric(
        "atmospheric-emissivity",
        "Atmospheric emissivity",
        "1",
        "atmospheric_emissivity__status",
        "atmospheric_emissivity",
        0.1,
        "target-native/replayed",
    ),
    ComponentMetric(
        "incoming-longwave-flux",
        "Incoming sensor longwave flux",
        "W m^-2",
        "incoming_longwave_flux_w_m2__status",
        "incoming_longwave_flux_w_m2",
        1.0,
        "derived-comparable-diagnostic",
    ),
    ComponentMetric(
        "globe-absorbed-shortwave",
        "Globe absorbed shortwave flux",
        "W m^-2",
        "globe_absorbed_shortwave_w_m2__status",
        "globe_absorbed_shortwave_w_m2",
        1.0,
        "derived-comparable-diagnostic",
    ),
    ComponentMetric(
        "wick-absorbed-shortwave",
        "Wick absorbed shortwave flux",
        "W m^-2",
        "wick_absorbed_shortwave_w_m2__status",
        "wick_absorbed_shortwave_w_m2",
        1.0,
        "derived-comparable-diagnostic",
    ),
    ComponentMetric(
        "wet-bulb-saturation-vapour-pressure",
        "Wet-bulb saturation vapour pressure",
        "hPa",
        "wet_bulb_saturation_vapour_pressure_hpa__status",
        "wet_bulb_saturation_vapour_pressure_hpa",
        1.0,
        "target-native/replayed",
    ),
    ComponentMetric(
        "wet-bulb-pressure-margin",
        "Wet-bulb pressure margin P-esat(Tnwb)",
        "hPa",
        "wet_bulb_pressure_margin_hpa__status",
        "wet_bulb_pressure_margin_hpa",
        1.0,
        "derived-comparable-diagnostic",
    ),
    ComponentMetric(
        "wet-bulb-vapour-pressure-ratio",
        "Wet-bulb vapour-pressure ratio",
        "1",
        "wet_bulb_vapour_pressure_ratio__status",
        "wet_bulb_vapour_pressure_ratio",
        0.1,
        "derived-comparable-diagnostic",
    ),
)


def _dependencies() -> tuple[Any, Any]:
    try:
        import numpy as np
        import pandas as pd
    except ImportError as error:
        raise RunError(
            "component decomposition requires the 'analysis' optional dependency"
        ) from error
    return np, pd


def load_decomposition_run(run_path: Path) -> tuple[dict[str, Any], list[str], int]:
    """Read the immutable identity and dimensions of one decomposition run."""

    loaded = load_run(
        run_path,
        require_execution_succeeded=True,
        require_verification_succeeded=True,
    )
    run = loaded.manifest
    dataset = run.get("dataset")
    if (
        run.get("purpose") != "decomposition"
        or not isinstance(dataset, dict)
        or dataset.get("preset") != "decomposition-sweep"
    ):
        raise RunError("run is not a decomposition sweep")
    execution = run.get("execution", {})
    targets = execution.get("target_order")
    cycles = execution.get("cycles")
    if (
        not isinstance(targets, list)
        or len(targets) < 2
        or any(not isinstance(target, str) or not target for target in targets)
        or len(set(targets)) != len(targets)
        or not isinstance(cycles, int)
        or isinstance(cycles, bool)
        or cycles < 1
    ):
        raise RunError("run execution dimensions are malformed")
    return run, targets, cycles


def read_component_frame(path: Path) -> Any:
    """Read one strict target component frame."""

    np, pd = _dependencies()
    frame = pd.read_csv(path, dtype={"row_id": str}, keep_default_na=False)
    if tuple(frame.columns) != COMPONENT_HEADER:
        raise RunError(f"component header differs: {path}")
    if frame.duplicated(["cycle_ordinal", "row_id"]).any():
        raise RunError(f"component identity is duplicated: {path}")
    for status_column, value_column in (
        ("tg_status", "tg_c"),
        ("tnwb_status", "tnwb_c"),
        ("wbgt_status", "wbgt_c"),
    ):
        if not set(frame[status_column]).issubset(STATUSES):
            raise RunError(f"unknown component status: {path}")
        values = pd.to_numeric(frame[value_column], errors="coerce")
        ok = frame[status_column].eq("ok")
        if (
            not np.isfinite(values[ok].to_numpy(dtype=float)).all()
            or frame.loc[~ok, value_column].ne("").any()
        ):
            raise RunError(f"component status/value semantics differ: {path}")
        frame[value_column] = values
    wet_ok = frame["tnwb_status"].eq("ok")
    for column in RAW_PRECOMPONENTS:
        values = pd.to_numeric(frame[column], errors="coerce")
        present = frame[column].ne("")
        if not np.isfinite(values[present].to_numpy(dtype=float)).all():
            raise RunError(f"precomponent is malformed or non-finite: {path}/{column}")
        if column == "wet_bulb_saturation_vapour_pressure_hpa" and (present & ~wet_ok).any():
            raise RunError(f"wet-bulb diagnostic semantics differ: {path}")
        frame[column] = values
    return frame


def _result_root(run_path: Path, run: dict[str, Any], target: str) -> Path:
    execution = run.get("execution")
    shards = execution.get("shard_order") if isinstance(execution, dict) else None
    if not isinstance(shards, list) or len(shards) != 1 or not isinstance(shards[0], dict):
        raise RunError("decomposition run shard identity differs")
    partition = shards[0].get("partition")
    ordinal = shards[0].get("ordinal")
    if (
        not isinstance(partition, str)
        or not isinstance(ordinal, int)
        or isinstance(ordinal, bool)
        or ordinal < 1
    ):
        raise RunError("decomposition run shard identity differs")
    try:
        relative = safe_relative(partition)
    except RecordError as error:
        raise RunError("decomposition run shard identity differs") from error
    return run_path / "results" / relative / f"{ordinal:04d}" / target


def _recorded_frame(run_path: Path, run: dict[str, Any], target: str, pd: Any) -> Any:
    rows = list(read_results(_result_root(run_path, run, target), evidence=True))
    return pd.DataFrame(
        {
            "cycle_ordinal": [row.cycle_ordinal for row in rows],
            "row_id": [row.row_id for row in rows],
            "row_ordinal": [row.row_ordinal for row in rows],
            "wbgt_status": [row.wbgt_status for row in rows],
            "wbgt_c": [row.wbgt_c for row in rows],
        }
    )


def validate_components(
    run_path: Path,
) -> tuple[dict[str, Any], Any]:
    """Validate committed target components against authoritative run WBGT."""

    np, pd = _dependencies()
    run, targets, _ = load_decomposition_run(run_path)
    frames: dict[str, Any] = {}
    validation_rows: list[dict[str, object]] = []
    reference_air = None
    for target in targets:
        result_root = _result_root(run_path, run, target)
        component = read_component_frame(result_root / "evidence.csv")
        recorded = _recorded_frame(run_path, run, target, pd)
        identities = ["cycle_ordinal", "row_id", "row_ordinal"]
        if not component[identities].equals(recorded[identities]):
            raise RunError(f"component identity/order differs for {target}")
        if not component["wbgt_status"].eq(recorded["wbgt_status"]).all():
            raise RunError(f"component probe WBGT statuses differ for {target}")
        mutually_ok = component["wbgt_status"].eq("ok")
        recorded_values = pd.to_numeric(recorded["wbgt_c"], errors="coerce")
        probe_evaluated = int(mutually_ok.sum())
        probe_delta = np.abs(
            component.loc[mutually_ok, "wbgt_c"].to_numpy(dtype=float)
            - recorded_values[mutually_ok].to_numpy(dtype=float)
        )
        if not np.isfinite(probe_delta).all():
            raise RunError(f"component probe comparison is non-finite for {target}")
        probe_max = float(probe_delta.max()) if probe_evaluated else float("nan")
        if probe_max > PROBE_REPRODUCTION_TOLERANCE_C:
            raise RunError(f"component probe does not reproduce recorded WBGT for {target}")
        workload = pd.read_csv(
            run_path / "dataset" / "workload.csv",
            usecols=["row_id", "air_temperature_c"],
            dtype={"row_id": str},
        )
        air = (
            component[["cycle_ordinal", "row_id"]]
            .merge(workload, on="row_id", how="left", validate="many_to_one")["air_temperature_c"]
            .to_numpy(dtype=float)
        )
        if reference_air is None:
            reference_air = air
        elif not np.array_equal(reference_air, air, equal_nan=True):
            raise RunError("cross-target air temperature differs")
        components_ok = (
            component["wbgt_status"].eq("ok")
            & component["tg_status"].eq("ok")
            & component["tnwb_status"].eq("ok")
        )
        recomposition_evaluated = int(components_ok.sum())
        evaluated_air = air[components_ok]
        if not np.isfinite(evaluated_air).all():
            raise RunError(f"component recomposition air temperature is non-finite for {target}")
        recomposed = (
            0.1 * evaluated_air
            + 0.2 * component.loc[components_ok, "tg_c"].to_numpy(dtype=float)
            + 0.7 * component.loc[components_ok, "tnwb_c"].to_numpy(dtype=float)
        )
        recomposition_delta = np.abs(
            recomposed - component.loc[components_ok, "wbgt_c"].to_numpy(dtype=float)
        )
        if not np.isfinite(recomposed).all() or not np.isfinite(recomposition_delta).all():
            raise RunError(f"component recomposition is non-finite for {target}")
        recomposition_max = (
            float(recomposition_delta.max()) if recomposition_evaluated else float("nan")
        )
        if recomposition_max > COMPONENT_RECOMPOSITION_TOLERANCE_C:
            raise RunError(f"component recomposition differs for {target}")
        validation_rows.append(
            {
                "target": target,
                "rows": len(component),
                "globe_ok": int(component["tg_status"].eq("ok").sum()),
                "natural_wet_bulb_ok": int(component["tnwb_status"].eq("ok").sum()),
                "wbgt_ok": int(mutually_ok.sum()),
                "probe_vs_recorded_wbgt_evaluated_rows": probe_evaluated,
                "probe_vs_recorded_wbgt_unavailable_rows": len(component) - probe_evaluated,
                "maximum_probe_vs_recorded_wbgt_c": probe_max,
                "component_recomposition_evaluated_rows": recomposition_evaluated,
                "component_recomposition_unavailable_rows": (
                    len(component) - recomposition_evaluated
                ),
                "maximum_component_recomposition_error_c": recomposition_max,
            }
        )
        frames[target] = component
    return frames, pd.DataFrame(validation_rows)


def derive_precomponents(run_path: Path, frames: dict[str, Any]) -> None:
    """Add only explicitly classified cross-target-comparable diagnostics."""

    np, pd = _dependencies()
    for target, frame in frames.items():
        workload = pd.read_csv(
            run_path / "dataset" / "workload.csv",
            usecols=["row_id", "air_temperature_c"],
            dtype={"row_id": str},
        ).set_index("row_id")
        air_c = frame["row_id"].map(workload["air_temperature_c"]).to_numpy(dtype=float)
        if not np.isfinite(air_c).all():
            raise RunError(f"precomponent air-temperature coverage differs for {target}")
        for column in RAW_PRECOMPONENTS:
            frame[f"{column}__status"] = np.where(
                np.isfinite(frame[column]), "ok", "non-convergent"
            )
        solar = frame["effective_solar_radiation_w_m2"].to_numpy(dtype=float)
        direct = frame["effective_direct_fraction"].to_numpy(dtype=float)
        cosine = frame["cosine_solar_zenith"].to_numpy(dtype=float)
        surface_albedo = (
            0.4 if target in {"heatstress", "heatstress-r", "heatstress-jl", "meteor"} else 0.45
        )
        globe_projection = np.zeros(len(frame), dtype=float)
        wick_projection = np.zeros(len(frame), dtype=float)
        usable = cosine >= np.sin(np.pi / 180.0) if target == "heatstress-jl" else direct > 0.0
        globe_projection[usable] = 1.0 / (2.0 * cosine[usable])
        zenith = np.arccos(np.clip(cosine[usable], -1.0, 1.0))
        wick_projection[usable] = np.tan(zenith) / np.pi
        frame["globe_absorbed_shortwave_w_m2"] = (
            0.5 * solar * (1.0 - 0.05) * (1.0 - direct + direct * globe_projection + surface_albedo)
        )
        wick_geometry = 0.25 * 0.007 / 0.0254
        frame["wick_absorbed_shortwave_w_m2"] = (
            solar
            * (1.0 - 0.4)
            * (
                (1.0 - direct) * (1.0 + wick_geometry)
                + direct * (wick_projection + wick_geometry)
                + surface_albedo
            )
        )
        for column in (
            "globe_absorbed_shortwave_w_m2",
            "wick_absorbed_shortwave_w_m2",
        ):
            frame[f"{column}__status"] = np.where(
                np.isfinite(frame[column]), "ok", "non-convergent"
            )
        stefan_boltzmann = 5.670374419e-8 if target == "heatstress-jl" else 5.6696e-8
        frame["incoming_longwave_flux_w_m2"] = (
            0.95
            * stefan_boltzmann
            * 0.5
            * (frame["atmospheric_emissivity"].to_numpy(dtype=float) + 0.999)
            * (air_c + 273.15) ** 4
        )
        frame["incoming_longwave_flux_w_m2__status"] = np.where(
            np.isfinite(frame["incoming_longwave_flux_w_m2"]),
            "ok",
            "non-convergent",
        )
        wet_saturation = frame["wet_bulb_saturation_vapour_pressure_hpa"].to_numpy(dtype=float)
        pressure = frame["effective_pressure_hpa"].to_numpy(dtype=float)
        air_vapour = frame["air_vapour_pressure_hpa"].to_numpy(dtype=float)
        margin = pressure - wet_saturation
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = (wet_saturation - air_vapour) / margin
        # Finite target results do not guarantee finite derived diagnostics.
        # Track each diagnostic independently without reclassifying the target.
        for column, values in (
            ("wet_bulb_pressure_margin_hpa", margin),
            ("wet_bulb_vapour_pressure_ratio", ratio),
        ):
            frame[f"{column}__status"] = np.where(
                np.isnan(values),
                "non-convergent",
                np.where(np.isfinite(values), "ok", "non-finite"),
            )
            frame[column] = np.where(np.isfinite(values), values, np.nan)
