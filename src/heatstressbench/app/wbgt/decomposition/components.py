"""Target-native component extraction, validation, and comparable diagnostics."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from heatstressbench.app.wbgt.comparison import STATUSES, read_results
from heatstressbench.errors import CampaignError
from heatstressbench.framework.records import read_object

COMPONENT_HEADER = (
    "cycle_ordinal",
    "row_id",
    "row_ordinal",
    "globe_status",
    "globe_value_c",
    "natural_wet_bulb_status",
    "natural_wet_bulb_value_c",
    "wbgt_status",
    "wbgt_value_c",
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
RAW_PRECOMPONENTS = COMPONENT_HEADER[9:]
PROBE_REPRODUCTION_TOLERANCE_C = 1e-3
COMPONENT_RECOMPOSITION_TOLERANCE_C = 1e-3
PYTHON_THREAD_ENVIRONMENT = {
    "MKL_NUM_THREADS": "1",
    "NUMBA_NUM_THREADS": "1",
    "NUMBA_THREADING_LAYER": "workqueue",
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
}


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
        "globe_status",
        "globe_value_c",
        1.0,
        "target-native/replayed",
    ),
    ComponentMetric(
        "tnwb",
        "Natural wet-bulb temperature (Tnwb)",
        "°C",
        "natural_wet_bulb_status",
        "natural_wet_bulb_value_c",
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
        "natural_wet_bulb_status",
        "wet_bulb_saturation_vapour_pressure_hpa",
        1.0,
        "target-native/replayed",
    ),
    ComponentMetric(
        "wet-bulb-pressure-margin",
        "Wet-bulb pressure margin P-esat(Tnwb)",
        "hPa",
        "natural_wet_bulb_status",
        "wet_bulb_pressure_margin_hpa",
        1.0,
        "derived-comparable-diagnostic",
    ),
    ComponentMetric(
        "wet-bulb-vapour-pressure-ratio",
        "Wet-bulb vapour-pressure ratio",
        "1",
        "natural_wet_bulb_status",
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
        raise CampaignError(
            "component decomposition requires the 'analysis' optional dependency"
        ) from error
    return np, pd


def load_decomposition_campaign(campaign_path: Path) -> tuple[dict[str, Any], list[str], int]:
    """Read the immutable identity and dimensions of one decomposition campaign."""

    try:
        campaign = read_object(campaign_path / "campaign.json")
    except Exception as error:
        raise CampaignError("decomposition campaign record is unavailable") from error
    if campaign.get("dataset", {}).get("profile") != "decomposition-sweep":
        raise CampaignError("campaign is not a decomposition sweep")
    if campaign.get("status") != "succeeded":
        raise CampaignError("decomposition analysis requires a successful campaign")
    execution = campaign.get("execution", {})
    targets = execution.get("target_order")
    cycles = execution.get("cycles")
    if not isinstance(targets, list) or not isinstance(cycles, int) or cycles < 1:
        raise CampaignError("campaign execution dimensions are malformed")
    return campaign, [str(target) for target in targets], cycles


def _docker_path(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit.resolve(strict=True)
    discovered = shutil.which("docker")
    if discovered:
        return Path(discovered)
    desktop = Path(r"C:\Program Files\Docker\Docker\resources\bin\docker.exe")
    if desktop.is_file():
        return desktop
    raise CampaignError("Docker CLI is unavailable for component extraction")


def _run(command: list[str], *, root: Path, environment: dict[str, str] | None = None) -> None:
    subprocess.run(command, cwd=root, env=environment, check=True, text=True)


def _mount(path: Path, target: str, *, read_only: bool = True) -> str:
    return f"{path.resolve()}:{target}{':ro' if read_only else ''}"


def _stage_probe(source: Path, directory: Path) -> Path:
    """Copy a probe to a container-readable immutable staging path."""

    destination = directory / f"probe-{source.name}"
    shutil.copyfile(source, destination)
    destination.chmod(0o444)
    return destination


def _stage_probe_output(path: Path) -> Path:
    """Create one file that the non-root target container may replace."""

    path.touch(exist_ok=False)
    path.chmod(0o666)
    return path


def _docker_run(
    docker: Path,
    image: str,
    entrypoint: str,
    mounts: list[tuple[Path, str, bool]],
    arguments: list[str],
    *,
    root: Path,
    environment: dict[str, str] | None = None,
) -> None:
    command = [str(docker), "run", "--rm", "--network", "none"]
    for name, value in (environment or {}).items():
        command.extend(("--env", f"{name}={value}"))
    for source, target, read_only in mounts:
        command.extend(("--volume", _mount(source, target, read_only=read_only)))
    command.extend(("--entrypoint", entrypoint, image, *arguments))
    _run(command, root=root)


def _verify_images(
    docker: Path, campaign: dict[str, Any], targets: list[str], *, root: Path
) -> dict[str, str]:
    images: dict[str, str] = {}
    records = campaign.get("targets", {})
    for target in targets:
        record = records.get(target, {})
        image = record.get("image", {})
        reference = image.get("reference")
        expected = image.get("resolved_id")
        if not isinstance(reference, str) or not isinstance(expected, str):
            raise CampaignError(f"campaign image record is malformed for {target}")
        actual = subprocess.run(
            [str(docker), "image", "inspect", reference, "--format", "{{.Id}}"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if actual != expected:
            raise CampaignError(f"campaign image identity differs for {target}")
        images[target] = reference
    return images


def extract_components(
    campaign_path: Path,
    output: Path,
    *,
    docker: Path | None = None,
    repository_root: Path | None = None,
) -> None:
    """Invoke mounted target-native probes using the campaign's exact images."""

    campaign_path = campaign_path.resolve(strict=True)
    campaign, targets, cycles = load_decomposition_campaign(campaign_path)
    root = (
        repository_root.resolve(strict=True)
        if repository_root is not None
        else Path(__file__).resolve().parents[5]
    )
    probes = root / "scripts" / "component_probes"
    docker_path = _docker_path(docker)
    images = _verify_images(docker_path, campaign, targets, root=root)
    output.mkdir(parents=True)
    r_probe = _stage_probe(probes / "r_components.R", output)
    julia_probe = _stage_probe(probes / "julia_components.jl", output)
    python_probe = _stage_probe(probes / "python_components.py", output)
    for target in targets:
        workload = campaign_path / "workloads" / f"{target}.csv"
        result = _stage_probe_output(output / f"{target}.csv")
        common_mounts = [(workload, "/input.csv", True), (result, "/output.csv", False)]
        if target in {"heatstress", "heatstress-r"}:
            _docker_run(
                docker_path,
                images[target],
                "Rscript",
                [(r_probe, "/probe.R", True), *common_mounts],
                ["--vanilla", "/probe.R", "/input.csv", "/output.csv", str(cycles), target],
                root=root,
            )
        elif target == "heatstress-jl":
            _docker_run(
                docker_path,
                images[target],
                "julia",
                [(julia_probe, "/probe.jl", True), *common_mounts],
                [
                    "--startup-file=no",
                    "--project=/opt/environment",
                    "/probe.jl",
                    "/input.csv",
                    "/output.csv",
                    str(cycles),
                ],
                root=root,
            )
        elif target in {"thermofeel", "pywbgt"}:
            _docker_run(
                docker_path,
                images[target],
                "/opt/venv/bin/python",
                [(python_probe, "/probe.py", True), *common_mounts],
                ["/probe.py", "/input.csv", "/output.csv", str(cycles), target],
                root=root,
                environment=PYTHON_THREAD_ENVIRONMENT,
            )
        elif target == "liljegren-c":
            probe_image = "hsb/liljegren-c:component-probe"
            _run(
                [
                    str(docker_path),
                    "build",
                    "--file",
                    str(probes / "liljegren-c.Dockerfile"),
                    "--build-arg",
                    f"RUNTIME_IMAGE={images[target]}",
                    "--tag",
                    probe_image,
                    str(root),
                ],
                root=root,
                environment={
                    **os.environ,
                    "PATH": str(docker_path.parent) + os.pathsep + os.environ.get("PATH", ""),
                },
            )
            _docker_run(
                docker_path,
                probe_image,
                "/opt/component-probe",
                common_mounts,
                ["/input.csv", "/output.csv", str(cycles), "decomposition"],
                root=root,
            )
        else:
            raise CampaignError(f"no component probe for target {target}")
        result.chmod(0o444)


def read_component_frame(path: Path) -> Any:
    """Read one strict target component frame."""

    np, pd = _dependencies()
    frame = pd.read_csv(path, dtype={"row_id": str}, keep_default_na=False)
    if tuple(frame.columns) != COMPONENT_HEADER:
        raise CampaignError(f"component header differs: {path}")
    if frame.duplicated(["cycle_ordinal", "row_id"]).any():
        raise CampaignError(f"component identity is duplicated: {path}")
    for status_column, value_column in (
        ("globe_status", "globe_value_c"),
        ("natural_wet_bulb_status", "natural_wet_bulb_value_c"),
        ("wbgt_status", "wbgt_value_c"),
    ):
        if not set(frame[status_column]).issubset(STATUSES):
            raise CampaignError(f"unknown component status: {path}")
        values = pd.to_numeric(frame[value_column], errors="coerce")
        ok = frame[status_column].eq("ok")
        if values[ok].isna().any() or frame.loc[~ok, value_column].ne("").any():
            raise CampaignError(f"component status/value semantics differ: {path}")
        frame[value_column] = values
    wet_ok = frame["natural_wet_bulb_status"].eq("ok")
    for column in RAW_PRECOMPONENTS:
        values = pd.to_numeric(frame[column], errors="coerce")
        if column == "wet_bulb_saturation_vapour_pressure_hpa":
            if values[wet_ok].isna().any() or frame.loc[~wet_ok, column].ne("").any():
                raise CampaignError(f"wet-bulb diagnostic semantics differ: {path}")
        elif np.isinf(values.to_numpy(dtype=float)).any():
            raise CampaignError(f"precomponent is infinite: {path}/{column}")
        frame[column] = values
    return frame


def _recorded_frame(campaign_path: Path, target: str, pd: Any) -> Any:
    rows = list(read_results(campaign_path / "results" / target))
    return pd.DataFrame(
        {
            "cycle_ordinal": [row.cycle_ordinal for row in rows],
            "row_id": [row.row_id for row in rows],
            "row_ordinal": [row.row_ordinal for row in rows],
            "status": [row.status for row in rows],
            "value_c": [row.value_c for row in rows],
        }
    )


def validate_components(
    campaign_path: Path,
    component_root: Path,
) -> tuple[dict[str, Any], Any]:
    """Validate component probes against authoritative campaign WBGT."""

    np, pd = _dependencies()
    _, targets, _ = load_decomposition_campaign(campaign_path)
    frames: dict[str, Any] = {}
    validation_rows: list[dict[str, object]] = []
    reference_air = None
    for target in targets:
        component = read_component_frame(component_root / f"{target}.csv")
        recorded = _recorded_frame(campaign_path, target, pd)
        identities = ["cycle_ordinal", "row_id", "row_ordinal"]
        if not component[identities].equals(recorded[identities]):
            raise CampaignError(f"component identity/order differs for {target}")
        if not component["wbgt_status"].eq(recorded["status"]).all():
            raise CampaignError(f"component probe WBGT statuses differ for {target}")
        mutually_ok = component["wbgt_status"].eq("ok")
        recorded_values = pd.to_numeric(recorded["value_c"], errors="coerce")
        probe_delta = np.abs(
            component.loc[mutually_ok, "wbgt_value_c"].to_numpy(dtype=float)
            - recorded_values[mutually_ok].to_numpy(dtype=float)
        )
        probe_max = float(probe_delta.max(initial=0.0))
        if probe_max > PROBE_REPRODUCTION_TOLERANCE_C:
            raise CampaignError(f"component probe does not reproduce recorded WBGT for {target}")
        workload = pd.read_csv(
            campaign_path / "workloads" / f"{target}.csv",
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
        elif not np.array_equal(reference_air, air):
            raise CampaignError("cross-target air temperature differs")
        components_ok = component["globe_status"].eq("ok") & component[
            "natural_wet_bulb_status"
        ].eq("ok")
        recomposed = (
            0.1 * air[components_ok]
            + 0.2 * component.loc[components_ok, "globe_value_c"].to_numpy(dtype=float)
            + 0.7 * component.loc[components_ok, "natural_wet_bulb_value_c"].to_numpy(dtype=float)
        )
        recomposition_delta = np.abs(
            recomposed - component.loc[components_ok, "wbgt_value_c"].to_numpy(dtype=float)
        )
        recomposition_max = float(recomposition_delta.max(initial=0.0))
        if recomposition_max > COMPONENT_RECOMPOSITION_TOLERANCE_C:
            raise CampaignError(f"component recomposition differs for {target}")
        validation_rows.append(
            {
                "target": target,
                "rows": len(component),
                "globe_ok": int(component["globe_status"].eq("ok").sum()),
                "natural_wet_bulb_ok": int(component["natural_wet_bulb_status"].eq("ok").sum()),
                "wbgt_ok": int(mutually_ok.sum()),
                "maximum_probe_vs_recorded_wbgt_c": probe_max,
                "maximum_component_recomposition_error_c": recomposition_max,
            }
        )
        frames[target] = component
    return frames, pd.DataFrame(validation_rows)


def derive_precomponents(campaign_path: Path, frames: dict[str, Any]) -> None:
    """Add only explicitly classified cross-target-comparable diagnostics."""

    np, pd = _dependencies()
    for target, frame in frames.items():
        workload = pd.read_csv(
            campaign_path / "workloads" / f"{target}.csv",
            usecols=["row_id", "air_temperature_c"],
            dtype={"row_id": str},
        ).set_index("row_id")
        air_c = frame["row_id"].map(workload["air_temperature_c"]).to_numpy(dtype=float)
        if not np.isfinite(air_c).all():
            raise CampaignError(f"precomponent air-temperature coverage differs for {target}")
        for column in RAW_PRECOMPONENTS:
            if column != "wet_bulb_saturation_vapour_pressure_hpa":
                frame[f"{column}__status"] = np.where(
                    np.isfinite(frame[column]), "ok", "non-convergent"
                )
        solar = frame["effective_solar_radiation_w_m2"].to_numpy(dtype=float)
        direct = frame["effective_direct_fraction"].to_numpy(dtype=float)
        cosine = frame["cosine_solar_zenith"].to_numpy(dtype=float)
        surface_albedo = 0.4 if target in {"heatstress", "heatstress-r", "heatstress-jl"} else 0.45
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
        wet_ok = frame["natural_wet_bulb_status"].eq("ok").to_numpy()
        margin = pressure - wet_saturation
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = (wet_saturation - air_vapour) / margin
        if not np.isfinite(margin[wet_ok]).all() or not np.isfinite(ratio[wet_ok]).all():
            raise CampaignError(f"wet-bulb pole diagnostics are non-finite for {target}")
        frame["wet_bulb_pressure_margin_hpa"] = margin
        frame["wet_bulb_vapour_pressure_ratio"] = ratio
