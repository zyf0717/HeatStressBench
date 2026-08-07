"""Extract and decompose Tg, Tnwb, and sound cross-target precursor metrics."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import scenario_pairwise_report

from heatstressbench.app.campaigns.analysis import analyze_campaign, write_campaign_analysis
from heatstressbench.app.wbgt.comparison import STATUSES

ROOT = Path(__file__).resolve().parents[1]
PROBES = ROOT / "scripts" / "component_probes"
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


@dataclass(frozen=True, slots=True)
class Metric:
    slug: str
    label: str
    unit: str
    status_column: str
    value_column: str
    within: float


COMPONENT_METRICS = (
    Metric("tg", "Globe temperature (Tg)", "°C", "globe_status", "globe_value_c", 1.0),
    Metric(
        "tnwb",
        "Natural wet-bulb temperature (Tnwb)",
        "°C",
        "natural_wet_bulb_status",
        "natural_wet_bulb_value_c",
        1.0,
    ),
)
PRECOMPONENT_METRICS = (
    Metric(
        "effective-pressure",
        "Effective pressure",
        "hPa",
        "effective_pressure_hpa__status",
        "effective_pressure_hpa",
        1.0,
    ),
    Metric(
        "relative-humidity",
        "Relative humidity",
        "percentage points",
        "relative_humidity_percent__status",
        "relative_humidity_percent",
        1.0,
    ),
    Metric(
        "air-vapour-pressure",
        "Air vapour pressure",
        "hPa",
        "air_vapour_pressure_hpa__status",
        "air_vapour_pressure_hpa",
        0.5,
    ),
    Metric(
        "cosine-solar-zenith",
        "Cosine of solar zenith",
        "1",
        "cosine_solar_zenith__status",
        "cosine_solar_zenith",
        0.1,
    ),
    Metric(
        "effective-solar-radiation",
        "Effective solar radiation",
        "W m^-2",
        "effective_solar_radiation_w_m2__status",
        "effective_solar_radiation_w_m2",
        1.0,
    ),
    Metric(
        "effective-direct-fraction",
        "Effective direct fraction",
        "1",
        "effective_direct_fraction__status",
        "effective_direct_fraction",
        0.1,
    ),
    Metric(
        "effective-wind-speed",
        "Effective wind speed",
        "m s^-1",
        "effective_wind_speed_m_s__status",
        "effective_wind_speed_m_s",
        0.5,
    ),
    Metric(
        "atmospheric-emissivity",
        "Atmospheric emissivity",
        "1",
        "atmospheric_emissivity__status",
        "atmospheric_emissivity",
        0.1,
    ),
    Metric(
        "incoming-longwave-flux",
        "Incoming sensor longwave flux",
        "W m^-2",
        "incoming_longwave_flux_w_m2__status",
        "incoming_longwave_flux_w_m2",
        1.0,
    ),
    Metric(
        "globe-absorbed-shortwave",
        "Globe absorbed shortwave flux",
        "W m^-2",
        "globe_absorbed_shortwave_w_m2__status",
        "globe_absorbed_shortwave_w_m2",
        1.0,
    ),
    Metric(
        "wick-absorbed-shortwave",
        "Wick absorbed shortwave flux",
        "W m^-2",
        "wick_absorbed_shortwave_w_m2__status",
        "wick_absorbed_shortwave_w_m2",
        1.0,
    ),
    Metric(
        "wet-bulb-saturation-vapour-pressure",
        "Wet-bulb saturation vapour pressure",
        "hPa",
        "natural_wet_bulb_status",
        "wet_bulb_saturation_vapour_pressure_hpa",
        1.0,
    ),
    Metric(
        "wet-bulb-pressure-margin",
        "Wet-bulb pressure margin P-esat(Tnwb)",
        "hPa",
        "natural_wet_bulb_status",
        "wet_bulb_pressure_margin_hpa",
        1.0,
    ),
    Metric(
        "wet-bulb-vapour-pressure-ratio",
        "Wet-bulb vapour-pressure ratio",
        "1",
        "natural_wet_bulb_status",
        "wet_bulb_vapour_pressure_ratio",
        0.1,
    ),
)
PYTHON_THREAD_ENVIRONMENT = {
    "MKL_NUM_THREADS": "1",
    "NUMBA_NUM_THREADS": "1",
    "NUMBA_THREADING_LAYER": "workqueue",
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
}


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign", type=Path, help="decomposition campaign directory")
    parser.add_argument("output", type=Path, help="component analysis directory")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--docker", type=Path, help="Docker CLI path")
    return parser.parse_args()


def _docker_path(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit.resolve(strict=True)
    discovered = shutil.which("docker")
    if discovered:
        return Path(discovered)
    desktop = Path(r"C:\Program Files\Docker\Docker\resources\bin\docker.exe")
    if desktop.is_file():
        return desktop
    raise RuntimeError("Docker CLI is unavailable")


def _run(command: list[str], *, environment: dict[str, str] | None = None) -> None:
    subprocess.run(
        command,
        cwd=ROOT,
        env=environment,
        check=True,
        text=True,
    )


def _mount(path: Path, target: str, *, read_only: bool = True) -> str:
    suffix = ":ro" if read_only else ""
    return f"{path.resolve()}:{target}{suffix}"


def _campaign(campaign_path: Path) -> tuple[dict[str, Any], list[str], int]:
    with (campaign_path / "campaign.json").open(encoding="utf-8") as stream:
        campaign = json.load(stream)
    if campaign.get("dataset", {}).get("profile") != "decomposition-sweep":
        raise ValueError("campaign is not a decomposition sweep")
    execution = campaign.get("execution", {})
    targets = execution.get("target_order")
    cycles = execution.get("cycles")
    if not isinstance(targets, list) or not isinstance(cycles, int) or cycles < 1:
        raise ValueError("campaign execution dimensions are malformed")
    return campaign, [str(target) for target in targets], cycles


def _verify_images(docker: Path, campaign: dict[str, Any], targets: list[str]) -> dict[str, str]:
    images: dict[str, str] = {}
    records = campaign.get("targets", {})
    for target in targets:
        record = records.get(target, {})
        image = record.get("image", {})
        reference = image.get("reference")
        expected = image.get("resolved_id")
        if not isinstance(reference, str) or not isinstance(expected, str):
            raise ValueError(f"campaign image record is malformed for {target}")
        actual = subprocess.run(
            [str(docker), "image", "inspect", reference, "--format", "{{.Id}}"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if actual != expected:
            raise RuntimeError(f"campaign image identity differs for {target}")
        images[target] = reference
    return images


def _docker_run(
    docker: Path,
    image: str,
    entrypoint: str,
    mounts: list[tuple[Path, str, bool]],
    arguments: list[str],
    *,
    environment: dict[str, str] | None = None,
) -> None:
    command = [str(docker), "run", "--rm", "--network", "none"]
    for name, value in (environment or {}).items():
        command.extend(("--env", f"{name}={value}"))
    for source, target, read_only in mounts:
        command.extend(("--volume", _mount(source, target, read_only=read_only)))
    command.extend(("--entrypoint", entrypoint, image, *arguments))
    _run(command)


def _extract_components(
    docker: Path,
    campaign_path: Path,
    campaign: dict[str, Any],
    targets: list[str],
    cycles: int,
    output: Path,
) -> None:
    images = _verify_images(docker, campaign, targets)
    output.mkdir(parents=True)
    for target in targets:
        workload = campaign_path / "workloads" / f"{target}.csv"
        result = output / f"{target}.csv"
        common_mounts = [(workload, "/input.csv", True), (output, "/output", False)]
        if target in {"heatstress", "heatstress-r"}:
            _docker_run(
                docker,
                images[target],
                "Rscript",
                [
                    (PROBES / "r_components.R", "/probe.R", True),
                    *common_mounts,
                ],
                [
                    "--vanilla",
                    "/probe.R",
                    "/input.csv",
                    f"/output/{result.name}",
                    str(cycles),
                    target,
                ],
            )
        elif target == "heatstress-jl":
            _docker_run(
                docker,
                images[target],
                "julia",
                [
                    (PROBES / "julia_components.jl", "/probe.jl", True),
                    *common_mounts,
                ],
                [
                    "--startup-file=no",
                    "--project=/opt/environment",
                    "/probe.jl",
                    "/input.csv",
                    f"/output/{result.name}",
                    str(cycles),
                ],
            )
        elif target in {"thermofeel", "pywbgt"}:
            _docker_run(
                docker,
                images[target],
                "/opt/venv/bin/python",
                [
                    (PROBES / "python_components.py", "/probe.py", True),
                    *common_mounts,
                ],
                ["/probe.py", "/input.csv", f"/output/{result.name}", str(cycles), target],
                environment=PYTHON_THREAD_ENVIRONMENT,
            )
        elif target == "liljegren-c":
            probe_image = "hsb/liljegren-c:component-probe"
            _run(
                [
                    str(docker),
                    "build",
                    "--file",
                    str(PROBES / "liljegren-c.Dockerfile"),
                    "--build-arg",
                    f"RUNTIME_IMAGE={images[target]}",
                    "--tag",
                    probe_image,
                    str(ROOT),
                ],
                environment={
                    **os.environ,
                    "PATH": str(docker.parent) + os.pathsep + os.environ.get("PATH", ""),
                },
            )
            _docker_run(
                docker,
                probe_image,
                "/opt/component-probe",
                common_mounts,
                ["/input.csv", f"/output/{result.name}", str(cycles), "decomposition"],
            )
        else:
            raise ValueError(f"no component probe for target {target}")


def _read_component(path: Path) -> pd.DataFrame:
    frame = pd.read_csv(path, dtype={"row_id": str}, keep_default_na=False)
    if tuple(frame.columns) != COMPONENT_HEADER:
        raise ValueError(f"component header differs: {path}")
    if frame.duplicated(["cycle_ordinal", "row_id"]).any():
        raise ValueError(f"component identity is duplicated: {path}")
    for status_column, value_column in (
        ("globe_status", "globe_value_c"),
        ("natural_wet_bulb_status", "natural_wet_bulb_value_c"),
        ("wbgt_status", "wbgt_value_c"),
    ):
        if not set(frame[status_column]).issubset(STATUSES):
            raise ValueError(f"unknown component status: {path}")
        values = pd.to_numeric(frame[value_column], errors="coerce")
        ok = frame[status_column].eq("ok")
        if values[ok].isna().any() or frame.loc[~ok, value_column].ne("").any():
            raise ValueError(f"component status/value semantics differ: {path}")
        frame[value_column] = values
    wet_ok = frame["natural_wet_bulb_status"].eq("ok")
    for column in RAW_PRECOMPONENTS:
        values = pd.to_numeric(frame[column], errors="coerce")
        if column == "wet_bulb_saturation_vapour_pressure_hpa":
            if values[wet_ok].isna().any() or frame.loc[~wet_ok, column].ne("").any():
                raise ValueError(f"wet-bulb diagnostic semantics differ: {path}")
        elif np.isinf(values.to_numpy(dtype=float)).any():
            raise ValueError(f"precomponent is infinite: {path}/{column}")
        frame[column] = values
    return frame


def _validation(
    campaign_path: Path,
    targets: list[str],
    component_root: Path,
) -> tuple[dict[str, pd.DataFrame], pd.DataFrame]:
    frames: dict[str, pd.DataFrame] = {}
    rows = []
    for target in targets:
        component = _read_component(component_root / f"{target}.csv")
        recorded = pd.read_csv(
            campaign_path / "results" / target / "results.csv",
            dtype={"row_id": str},
        )
        identities = ["cycle_ordinal", "row_id", "row_ordinal"]
        if not component[identities].equals(recorded[identities]):
            raise ValueError(f"component identity/order differs for {target}")
        status_match = component["wbgt_status"].eq(recorded["status"])
        if not status_match.all():
            raise ValueError(f"component probe WBGT statuses differ for {target}")
        mutually_ok = component["wbgt_status"].eq("ok")
        recorded_values = pd.to_numeric(recorded["value_c"], errors="coerce")
        probe_delta = np.abs(
            component.loc[mutually_ok, "wbgt_value_c"].to_numpy(dtype=float)
            - recorded_values[mutually_ok].to_numpy(dtype=float)
        )
        probe_max = float(probe_delta.max(initial=0.0))
        if probe_max > 1e-3:
            raise ValueError(f"component probe does not reproduce recorded WBGT for {target}")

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
        if recomposition_max > 1e-3:
            raise ValueError(f"component recomposition differs for {target}")
        rows.append(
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
    return frames, pd.DataFrame(rows)


def _derive_precomponents(
    campaign_path: Path,
    frames: dict[str, pd.DataFrame],
) -> None:
    for target, frame in frames.items():
        workload = pd.read_csv(
            campaign_path / "workloads" / f"{target}.csv",
            usecols=["row_id", "air_temperature_c"],
            dtype={"row_id": str},
        ).set_index("row_id")
        air_c = frame["row_id"].map(workload["air_temperature_c"]).to_numpy(dtype=float)
        if not np.isfinite(air_c).all():
            raise ValueError(f"precomponent air-temperature coverage differs for {target}")

        for column in RAW_PRECOMPONENTS:
            if column != "wet_bulb_saturation_vapour_pressure_hpa":
                frame[f"{column}__status"] = np.where(
                    np.isfinite(frame[column]), "ok", "non-convergent"
                )

        solar = frame["effective_solar_radiation_w_m2"].to_numpy(dtype=float)
        direct = frame["effective_direct_fraction"].to_numpy(dtype=float)
        cosine = frame["cosine_solar_zenith"].to_numpy(dtype=float)
        surface_albedo = (
            0.4
            if target
            in {
                "heatstress",
                "heatstress-r",
                "heatstress-jl",
            }
            else 0.45
        )

        globe_projection = np.zeros(len(frame), dtype=float)
        wick_projection = np.zeros(len(frame), dtype=float)
        usable = cosine >= np.sin(np.pi / 180.0) if target == "heatstress-jl" else direct > 0.0
        globe_projection[usable] = 1.0 / (2.0 * cosine[usable])
        zenith = np.arccos(np.clip(cosine[usable], -1.0, 1.0))
        wick_projection[usable] = np.tan(zenith) / np.pi

        globe_forcing = 1.0 - direct + direct * globe_projection + surface_albedo
        wick_geometry = 0.25 * 0.007 / 0.0254
        wick_forcing = (
            (1.0 - direct) * (1.0 + wick_geometry)
            + direct * (wick_projection + wick_geometry)
            + surface_albedo
        )
        frame["globe_absorbed_shortwave_w_m2"] = 0.5 * solar * (1.0 - 0.05) * globe_forcing
        frame["wick_absorbed_shortwave_w_m2"] = solar * (1.0 - 0.4) * wick_forcing
        frame["globe_absorbed_shortwave_w_m2__status"] = "ok"
        frame["wick_absorbed_shortwave_w_m2__status"] = "ok"

        stefan_boltzmann = 5.670374419e-8 if target == "heatstress-jl" else 5.6696e-8
        frame["incoming_longwave_flux_w_m2"] = (
            0.95
            * stefan_boltzmann
            * 0.5
            * (frame["atmospheric_emissivity"].to_numpy(dtype=float) + 0.999)
            * (air_c + 273.15) ** 4
        )
        frame["incoming_longwave_flux_w_m2__status"] = "ok"

        wet_saturation = frame["wet_bulb_saturation_vapour_pressure_hpa"].to_numpy(dtype=float)
        pressure = frame["effective_pressure_hpa"].to_numpy(dtype=float)
        air_vapour = frame["air_vapour_pressure_hpa"].to_numpy(dtype=float)
        wet_ok = frame["natural_wet_bulb_status"].eq("ok").to_numpy()
        margin = pressure - wet_saturation
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = (wet_saturation - air_vapour) / margin
        if not np.isfinite(margin[wet_ok]).all() or not np.isfinite(ratio[wet_ok]).all():
            raise ValueError(f"wet-bulb pole diagnostics are non-finite for {target}")
        frame["wet_bulb_pressure_margin_hpa"] = margin
        frame["wet_bulb_vapour_pressure_ratio"] = ratio


def _write_result_bundle(
    root: Path,
    target: str,
    frame: pd.DataFrame,
    status_column: str,
    value_column: str,
) -> None:
    directory = root / "results" / target
    directory.mkdir(parents=True)
    result = frame[["cycle_ordinal", "row_id", "row_ordinal", status_column, value_column]].rename(
        columns={status_column: "status", value_column: "value_c"}
    )
    path = directory / "results.csv"
    result.to_csv(path, index=False, lineterminator="\n", na_rep="")
    content = path.read_bytes()
    manifest = {
        "format_version": 1,
        "result_rows": len(result),
        "results_sha256": hashlib.sha256(content).hexdigest(),
        "target_id": target,
    }
    (directory / "result-manifest.json").write_text(
        json.dumps(manifest, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="ascii",
        newline="\n",
    )


def _analyze_metric(
    campaign_path: Path,
    campaign: dict[str, Any],
    targets: list[str],
    frames: dict[str, pd.DataFrame],
    output: Path,
    metric: Metric,
    *,
    compact: bool = False,
) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix=f"hsb-{metric.slug}-") as temporary_text:
        temporary = Path(temporary_text)
        (temporary / "campaign.json").write_text(
            json.dumps(campaign, separators=(",", ":"), sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        dataset = temporary / "dataset"
        dataset.mkdir()
        shutil.copy2(campaign_path / "dataset" / "design.json", dataset / "design.json")
        shutil.copy2(campaign_path / "dataset" / "design-cases.csv", dataset / "design-cases.csv")
        for target in targets:
            _write_result_bundle(
                temporary,
                target,
                frames[target],
                metric.status_column,
                metric.value_column,
            )

        analysis = analyze_campaign(temporary)
        analysis.frames["campaign_summary"].loc[:, "campaign_path"] = str(campaign_path)
        if compact:
            _write_compact_analysis(output, analysis.frames, metric)
        else:
            analysis = type(analysis)(analysis.campaign, analysis.frames, analysis.markdown)
            write_campaign_analysis(analysis, output)
            report_path = output / "report.md"
            report = report_path.read_text(encoding="utf-8")
            report = report.replace(
                "# Exploratory campaign comparison\n",
                f"# {metric.label} decomposition analysis\n\n"
                f"Metric: `{metric.slug}` ({metric.label}).\n",
                1,
            )
            report_path.write_text(report, encoding="utf-8", newline="\n")

        scenario = scenario_pairwise_report.generate_report(
            temporary,
            metric_label=metric.label,
            unit=metric.unit,
            threshold=metric.within,
        )
        (output / "scenario-pairwise.md").write_text(scenario, encoding="utf-8", newline="\n")
        pairs = analysis.frames["pairwise_summary"].sort_values(
            "maximum_absolute_delta_c", ascending=False
        )
        envelopes = analysis.frames["factor_envelopes"].sort_values(
            ["maximum_absolute_effect_c", "rms_effect_c"], ascending=False
        )
        worst = pairs.iloc[0]
        top = envelopes.iloc[0]
        return {
            "metric": metric.label,
            "unit": metric.unit,
            "worst_pair": f"{worst['target_a']} vs {worst['target_b']}",
            "maximum_absolute_delta": worst["maximum_absolute_delta_c"],
            "top_anchor": top["anchor_id"],
            "top_factor": top["factor"],
            "maximum_absolute_factor_effect": top["maximum_absolute_effect_c"],
        }


def _generic_columns(frame: pd.DataFrame) -> pd.DataFrame:
    def generic(column: str) -> str:
        column = column.replace("_c_", "_")
        return column[:-2] if column.endswith("_c") else column

    return frame.rename(columns={column: generic(str(column)) for column in frame.columns})


def _write_compact_analysis(
    output: Path,
    frames: dict[str, pd.DataFrame],
    metric: Metric,
) -> None:
    output.mkdir(parents=True)
    selected = {
        "target-summary.csv": frames["target_summary"].drop(
            columns=["operational_execution_seconds"]
        ),
        "target-status-counts.csv": frames["target_status_counts"],
        "pairwise-summary.csv": frames["pairwise_summary"],
        "pairwise-outliers.csv": frames["pairwise_outliers"],
        "factor-envelopes.csv": frames["factor_envelopes"],
    }
    for name, frame in selected.items():
        _generic_columns(frame).to_csv(output / name, index=False, lineterminator="\n")

    target = frames["target_summary"][
        ["target", "total_rows", "ok_rows", "non_ok_rows", "ok_percentage", "mean_value_c"]
    ].rename(
        columns={
            "target": "Target",
            "total_rows": "Rows",
            "ok_rows": "Ok",
            "non_ok_rows": "Non-ok",
            "ok_percentage": "Ok (%)",
            "mean_value_c": f"Mean ({metric.unit})",
        }
    )
    threshold_key = str(metric.within).replace(".", "_")
    pairs = frames["pairwise_summary"][
        [
            "target_a",
            "target_b",
            "mutually_ok_rows",
            "mean_delta_a_minus_b_c",
            "mean_absolute_delta_c",
            "rmse_c",
            f"within_{threshold_key}_c_percentage",
            "maximum_absolute_delta_c",
        ]
    ].rename(
        columns={
            "target_a": "Target A",
            "target_b": "Target B",
            "mutually_ok_rows": "Mutually ok",
            "mean_delta_a_minus_b_c": f"Mean A-B ({metric.unit})",
            "mean_absolute_delta_c": f"MAE ({metric.unit})",
            "rmse_c": f"RMSE ({metric.unit})",
            f"within_{threshold_key}_c_percentage": (f"Within {metric.within:g} {metric.unit} (%)"),
            "maximum_absolute_delta_c": f"Maximum absolute delta ({metric.unit})",
        }
    )
    envelopes = _generic_columns(
        frames["factor_envelopes"]
        .sort_values(["maximum_absolute_effect_c", "rms_effect_c"], ascending=False)
        .head(30)
    )
    report = (
        f"# {metric.label} decomposition analysis\n\n"
        f"- Metric: `{metric.slug}`\n"
        f"- Unit: `{metric.unit}`\n"
        "- Scope: target-native effective state; pairwise values are compared only where "
        "both targets returned `ok`.\n\n"
        "## Target outcomes\n\n"
        f"{target.to_markdown(index=False, floatfmt='.6g')}\n\n"
        "## Pairwise comparison\n\n"
        f"{pairs.to_markdown(index=False, floatfmt='.6g')}\n\n"
        "## Decomposition contrast envelopes\n\n"
        "These are unweighted, anchor-conditional discrete contrasts, not global factor "
        "importance estimates. Values use the metric unit shown above.\n\n"
        f"{envelopes.to_markdown(index=False, floatfmt='.6g')}\n"
    )
    (output / "report.md").write_text(report, encoding="utf-8", newline="\n")


def _readme(campaign: dict[str, Any], validation: pd.DataFrame) -> str:
    table = validation.to_markdown(index=False, floatfmt=".9g")
    return (
        "# Liljegren component decomposition analyses\n\n"
        f"- Campaign: `{campaign['id']}`\n"
        "- Extraction: exact recorded target images and campaign-projected workloads\n"
        "- Analysis: the repository's standard pairwise and decomposition-contrast engine\n\n"
        "## Reports\n\n"
        "- [Tg overall decomposition](tg/report.md)\n"
        "- [Tg pairwise by scenario](tg/scenario-pairwise.md)\n"
        "- [Tnwb overall decomposition](tnwb/report.md)\n"
        "- [Tnwb pairwise by scenario](tnwb/scenario-pairwise.md)\n"
        "- [Pre-Tg/Tnwb component summary](precomponents/report.md)\n\n"
        "## Extraction validation\n\n"
        "The probe-returned WBGT is compared with the immutable campaign result, and "
        "the extracted components are independently recomposed as "
        "`0.1 Tair + 0.2 Tg + 0.7 Tnwb`.\n\n"
        f"{table}\n"
    )


def _runaway_diagnostics(frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    rows = []
    for target, frame in frames.items():
        globe_ok = frame["globe_status"].eq("ok")
        wet_ok = frame["natural_wet_bulb_status"].eq("ok")
        globe = frame["globe_value_c"].abs()
        wet = frame["natural_wet_bulb_value_c"].abs()
        margin = frame["wet_bulb_pressure_margin_hpa"]
        wet_runaway = wet_ok & wet.gt(100.0)
        rows.append(
            {
                "target": target,
                "Tg abs > 100 C": int((globe_ok & globe.gt(100.0)).sum()),
                "Tnwb abs > 100 C": int(wet_runaway.sum()),
                "Tnwb P-esat <= 0": int((wet_ok & margin.le(0.0)).sum()),
                "runaway with P-esat <= 0": int((wet_runaway & margin.le(0.0)).sum()),
                "maximum abs Tnwb C": wet[wet_ok].max(),
                "maximum esat(Tnwb) hPa": frame.loc[
                    wet_ok, "wet_bulb_saturation_vapour_pressure_hpa"
                ].max(),
            }
        )
    return pd.DataFrame(rows)


def _precomponent_report(
    summaries: list[dict[str, object]],
    diagnostics: pd.DataFrame,
) -> str:
    summary = pd.DataFrame(summaries)
    runaway = int(diagnostics["Tnwb abs > 100 C"].sum())
    runaway_beyond_pole = int(diagnostics["runaway with P-esat <= 0"].sum())
    return (
        "# Pre-Tg and pre-Tnwb component decomposition\n\n"
        "Included quantities have stable physical semantics across all six targets: effective "
        "meteorological state, radiative forcing, and the wet-bulb vapor-pressure pole terms. "
        "Each linked directory contains overall pairwise statistics, largest outliers, "
        "anchor-conditional factor envelopes, and pairwise tables by scenario.\n\n"
        "Iteration counts, convergence-path values, and viscosity/conductivity/diffusivity/"
        "latent-heat subterms are excluded. HeatStress.jl deliberately uses different physical "
        "kernels and property-evaluation temperatures, so those quantities are not sound "
        "like-for-like decomposition operands.\n\n"
        "## Convergence-path diagnosis\n\n"
        "The natural-wet-bulb latent term contains "
        "`(esat(Tnwb) - eair) / (P - esat(Tnwb))`. The returned-component "
        "diagnostic below shows when a solution crossed that pressure pole. "
        f"There are {runaway} returned `ok` Tnwb values with magnitude above 100 °C; "
        f"{runaway_beyond_pole} of them have `P - esat(Tnwb) <= 0`.\n\n"
        f"{diagnostics.to_markdown(index=False, floatfmt='.6g')}\n\n"
        "This pole metric is a consequence diagnostic, not an independent input. The "
        "legacy C kernel used directly by liljegren-c and through pywbgt, plus "
        "thermofeel's vectorized translation, use fixed-point iteration that can cross "
        "the pole and settle on a high-temperature branch. HeatStress minimizes the "
        "fixed-point change only within `[Tdew - 1 K, Tair + 1 K]`; HeatStressR and "
        "HeatStress.jl use bounded, residual-validated root solvers. Those solver domains "
        "prevent the thousand-degree branch even when other forcing terms are extreme.\n\n"
        "## Strongest discrepancy by component\n\n"
        f"{summary.to_markdown(index=False, floatfmt='.6g')}\n\n"
        "## Component reports\n\n"
        + "\n".join(
            f"- [{metric.label}]({metric.slug}/report.md) "
            f"([by scenario]({metric.slug}/scenario-pairwise.md))"
            for metric in PRECOMPONENT_METRICS
        )
        + "\n"
    )


def main() -> None:
    arguments = _arguments()
    campaign_path = arguments.campaign.resolve(strict=True)
    output = arguments.output.absolute()
    if output.exists() and not arguments.overwrite:
        raise FileExistsError(f"output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    docker = _docker_path(arguments.docker)
    campaign, targets, cycles = _campaign(campaign_path)

    with tempfile.TemporaryDirectory(
        dir=output.parent, prefix=f".{output.name}.tmp-"
    ) as staging_text:
        staging = Path(staging_text)
        component_root = staging / "component-results"
        _extract_components(docker, campaign_path, campaign, targets, cycles, component_root)
        frames, validation = _validation(campaign_path, targets, component_root)
        _derive_precomponents(campaign_path, frames)
        validation.to_csv(staging / "component-validation.csv", index=False, lineterminator="\n")
        for metric in COMPONENT_METRICS:
            _analyze_metric(campaign_path, campaign, targets, frames, staging / metric.slug, metric)
        precomponent_root = staging / "precomponents"
        summaries = [
            _analyze_metric(
                campaign_path,
                campaign,
                targets,
                frames,
                precomponent_root / metric.slug,
                metric,
                compact=True,
            )
            for metric in PRECOMPONENT_METRICS
        ]
        (precomponent_root / "report.md").write_text(
            _precomponent_report(summaries, _runaway_diagnostics(frames)),
            encoding="utf-8",
            newline="\n",
        )
        (staging / "README.md").write_text(
            _readme(campaign, validation), encoding="utf-8", newline="\n"
        )
        if output.exists():
            shutil.rmtree(output)
        staging.rename(output)


if __name__ == "__main__":
    main()
