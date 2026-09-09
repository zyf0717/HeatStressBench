"""High-level hierarchical decomposition API and atomic report writer."""

from __future__ import annotations

import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from heatstressbench.app.analysis.decomposition_components import (
    PRECOMPONENT_METRICS,
    derive_precomponents,
    load_decomposition_run,
    validate_components,
)
from heatstressbench.app.analysis.decomposition_contributions import (
    ComponentContributionAnalysis,
    analyze_component_contributions,
)
from heatstressbench.app.analysis.decomposition_mechanisms import (
    MechanismAnalysis,
    analyze_mechanisms,
)
from heatstressbench.errors import RunError
from heatstressbench.framework.records import (
    canonical_json_bytes,
    sha256_file,
)

_STOPPING_RULE = (
    "Decomposition stops once a material discrepancy is attributable to a "
    "cross-target-comparable preprocessing, physical-forcing, component-kernel, "
    "or solver/domain mechanism. Lower-level implementation subterms are investigated "
    "only when needed to resolve an otherwise unexplained material discrepancy."
)


@dataclass(frozen=True, slots=True)
class DecompositionAnalysis:
    """Complete in-memory hierarchical analysis for one immutable run."""

    run: Path
    run_record: dict[str, Any]
    component_validation: Any
    contributions: ComponentContributionAnalysis
    mechanisms: MechanismAnalysis
    component_sha256: dict[str, str] = field(default_factory=dict)


def default_decomposition_output(run: Path) -> Path:
    """Return the run-owned decomposition analysis path."""

    return run.resolve() / "analysis" / "decomposition"


def analyze_decomposition(
    run: Path,
) -> DecompositionAnalysis:
    """Analyze committed target-native Tg/Tnwb decomposition outputs."""

    try:
        import pandas as pd
    except ImportError as error:
        raise RunError(
            "hierarchical decomposition requires the 'analysis' optional dependency"
        ) from error
    run = run.resolve(strict=True)
    run_record, _, _ = load_decomposition_run(run)
    cases = pd.read_csv(run / "dataset" / "design-cases.csv", dtype=str).fillna("")
    component_frames, validation = validate_components(run)
    component_sha256 = {}
    for target in component_frames:
        paths = list((run / "results").glob(f"*/[0-9][0-9][0-9][0-9]/{target}/evidence.csv"))
        if len(paths) != 1:
            raise RunError(f"component result path differs for {target}")
        component_sha256[target] = sha256_file(paths[0])
    derive_precomponents(run, component_frames)
    contributions = analyze_component_contributions(component_frames, cases)
    mechanisms = analyze_mechanisms(run, component_frames, contributions)
    return DecompositionAnalysis(
        run,
        run_record,
        validation,
        contributions,
        mechanisms,
        component_sha256,
    )


def _write_frame(frame: Any, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index=False, lineterminator="\n", float_format="%.9g")


def _write_contrast_analysis(root: Path, analysis: Any) -> None:
    _write_frame(analysis.main_effects, root / "main-effects.csv")
    _write_frame(analysis.interactions, root / "interactions.csv")
    _write_frame(analysis.factor_envelopes, root / "factor-envelopes.csv")
    _write_frame(analysis.status_effects, root / "status-effects.csv")


def _report(analysis: DecompositionAnalysis) -> str:
    import pandas as pd

    component_summary = analysis.contributions.summary.to_markdown(index=False, floatfmt=".6g")
    validation = analysis.component_validation.to_markdown(index=False, floatfmt=".6g")
    target_rows = []
    targets = analysis.run_record.get("targets", {})
    if isinstance(targets, dict):
        for target, record in targets.items():
            image = record.get("image", {}) if isinstance(record, dict) else {}
            target_rows.append(
                {
                    "target": target,
                    "image": image.get("reference", "") if isinstance(image, dict) else "",
                    "resolved_id": image.get("resolved_id", "") if isinstance(image, dict) else "",
                }
            )
    identities = pd.DataFrame(target_rows).to_markdown(index=False)
    tg_findings = analysis.mechanisms.tg_findings.head(10).to_markdown(index=False, floatfmt=".6g")
    tnwb_findings = analysis.mechanisms.tnwb_findings.head(10).to_markdown(
        index=False, floatfmt=".6g"
    )
    pathology_summary = analysis.mechanisms.pathology_summary.to_markdown(index=False)
    tnwb_pathologies = analysis.mechanisms.pathology_breakdown
    if not tnwb_pathologies.empty:
        tnwb_pathologies = (
            tnwb_pathologies[tnwb_pathologies["component"].eq("tnwb")]
            .sort_values(
                ["unique_source_rows", "status", "mechanism"],
                ascending=[False, True, True],
                kind="stable",
            )
            .head(10)
        )
    tnwb_pathology_table = tnwb_pathologies.to_markdown(index=False)
    pressure_poles = analysis.mechanisms.pathology_breakdown
    if not pressure_poles.empty:
        pressure_poles = pressure_poles[
            pressure_poles["status"].eq("wet-bulb-pressure-pole")
        ].sort_values(
            ["unique_source_rows", "target"],
            ascending=[False, True],
            kind="stable",
        )
    pressure_pole_table = pressure_poles.to_markdown(index=False)
    return (
        "# WBGT decomposition analysis\n\n"
        f"Run: `{analysis.run_record['id']}`. Actual run target WBGT values "
        "remain the authoritative Level-0 outputs. Signed differences are Target A minus "
        "Target B.\n\n"
        "## 1. Target identities and component validation\n\n"
        f"{identities}\n\n"
        "Target-native decomposition adapters run inside the exact recorded images. Their "
        "WBGT and component "
        "recomposition must each agree within `1e-3 °C` when evaluated. Undefined maxima "
        "with zero evaluated rows mean the check was unavailable, not passed.\n\n"
        f"{validation}\n\n"
        "## 2. Exact WBGT component contributions\n\n"
        "For every mutually successful row, `ΔWBGT = 0.2 ΔTg + 0.7 ΔTnwb` within "
        "`1e-3 °C`. Results are stratified engineering probes. `all-designed-cases` is an "
        "engineering-design aggregate, not a climatic expectation. No percentage is assigned "
        "when contributions oppose. Undefined statistics with zero mutually-ok rows mean "
        "the comparison was unavailable.\n\n"
        f"{component_summary}\n\n"
        "## 3. Tg mechanism diagnostics\n\n"
        "The deterministic top findings below summarize all one-factor probes and only `tg` "
        "or `shared` declared interactions. Full tables remain under `tg/`.\n\n"
        f"{tg_findings}\n\n"
        "## 4. Tnwb mechanism and solver-domain diagnostics\n\n"
        "The deterministic top findings contain all one-factor probes and only `tnwb` or "
        "`shared` declared interactions. Full tables remain under `tnwb/`.\n\n"
        f"{tnwb_findings}\n\n"
        "Distinct pathology counts:\n\n"
        f"{pathology_summary}\n\n"
        "Tnwb pressure-pole diagnostics (`P - esat(Tnwb) <= 0`):\n\n"
        f"{pressure_pole_table}\n\n"
        "Largest remaining Tnwb pathology groups:\n\n"
        f"{tnwb_pathology_table}\n\n"
        "Precomponent quantities labelled `target-native/replayed` reproduce target formulas "
        "or effective state; quantities labelled `derived-comparable-diagnostic` are "
        "reconstructed diagnostics, not direct target internals. These unweighted contrasts "
        "are anchor-conditional engineering probes, not frequency-weighted or global factor "
        "importance estimates. Mechanism-group pathology counts can overlap when one source "
        "row participates in multiple declared cases.\n\n"
        "## Stopping rule\n\n"
        f"{_STOPPING_RULE}\n\n"
        "Synthetic decomposition is an engineering mechanism analysis, not an estimate of "
        "real-world occurrence. Separate ERA5/NASA analyses provide realistic prevalence and "
        "magnitude; performance analysis covers computational implications.\n"
    )


def _manifest(analysis: DecompositionAnalysis, root: Path) -> dict[str, object]:
    dataset = analysis.run_record.get("dataset", {})
    targets = analysis.run_record.get("targets", {})
    output_hashes = {
        path.relative_to(root).as_posix(): sha256_file(path)
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.name != "analysis-manifest.json"
    }
    target_images = {}
    target_input_hashes = {}
    if isinstance(targets, dict):
        for target, record in targets.items():
            image = record.get("image", {}) if isinstance(record, dict) else {}
            target_images[str(target)] = {
                "reference": image.get("reference") if isinstance(image, dict) else None,
                "resolved_id": image.get("resolved_id") if isinstance(image, dict) else None,
            }
            if isinstance(record, dict):
                configuration = record.get("configuration", {})
                projection = record.get("projection", {})
                result = record.get("result", {})
                artifacts = result.get("artifacts", []) if isinstance(result, dict) else []
                result_digest = next(
                    (
                        artifact.get("sha256")
                        for artifact in artifacts
                        if isinstance(artifact, dict) and artifact.get("role") == "evidence"
                    ),
                    None,
                )
                target_input_hashes[str(target)] = {
                    "configuration": configuration.get("sha256")
                    if isinstance(configuration, dict)
                    else None,
                    "map": projection.get("map_sha256") if isinstance(projection, dict) else None,
                    "results": result_digest,
                    "workload": projection.get("workload_sha256")
                    if isinstance(projection, dict)
                    else None,
                }
    dataset_input_hashes = {}
    if isinstance(dataset, dict):
        executable = dataset.get("executable_artifact", {})
        if isinstance(executable, dict) and executable.get("path"):
            dataset_input_hashes[str(executable["path"])] = executable.get("sha256")
        artifacts = dataset.get("analysis_artifacts", [])
        if isinstance(artifacts, list):
            for artifact in artifacts:
                if isinstance(artifact, dict) and artifact.get("path"):
                    dataset_input_hashes[str(artifact["path"])] = artifact.get("sha256")
    run_manifest = analysis.run / "run-manifest.json"
    return {
        "run_id": analysis.run_record.get("id"),
        "run_path": str(analysis.run),
        "run_manifest_sha256": sha256_file(run_manifest),
        "component_sha256": analysis.component_sha256,
        "dataset_input_sha256": dataset_input_hashes,
        "component_composition_tolerance_c": "0.001",
        "component_result_tolerance_c": "0.001",
        "design_schema_id": dataset.get("schema_id") if isinstance(dataset, dict) else None,
        "analysis_schema_id": "hsb-wbgt-decomposition-run-analysis-v1",
        "format_version": 1,
        "interaction_registry_revision": "decomposition-sweep-v2",
        "output_sha256": output_hashes,
        "target_images": target_images,
        "target_input_sha256": target_input_hashes,
    }


def write_decomposition_analysis(
    analysis: DecompositionAnalysis,
    output: Path,
    *,
    overwrite: bool = False,
) -> dict[str, object]:
    """Atomically persist one hierarchical decomposition directory."""

    output = output.absolute()
    run = analysis.run.resolve()
    if output.is_symlink():
        raise RunError(f"decomposition analysis output is unsafe: {output}")
    output = output.resolve()
    expected_output = default_decomposition_output(run)
    if output != expected_output:
        raise RunError("decomposition analysis output must be RUN/analysis/decomposition")
    if output.exists() and not output.is_dir():
        raise RunError(f"decomposition analysis output is unsafe: {output}")
    if output.exists() and not overwrite:
        raise RunError(f"decomposition analysis output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    backup: Path | None = None
    try:
        _write_frame(analysis.component_validation, temporary / "component-validation.csv")
        _write_frame(
            analysis.contributions.contributions,
            temporary / "wbgt-component-contributions.csv",
        )
        _write_frame(analysis.contributions.summary, temporary / "wbgt-component-summary.csv")
        _write_contrast_analysis(temporary / "tg", analysis.mechanisms.tg)
        _write_contrast_analysis(temporary / "tnwb", analysis.mechanisms.tnwb)
        _write_frame(analysis.mechanisms.tg_findings, temporary / "tg" / "mechanism-findings.csv")
        _write_frame(
            analysis.mechanisms.tnwb_findings,
            temporary / "tnwb" / "mechanism-findings.csv",
        )
        provenance = {metric.slug: metric.provenance for metric in PRECOMPONENT_METRICS}
        for slug, metric_analysis in analysis.mechanisms.precomponents.items():
            metric_root = temporary / "precomponents" / slug
            _write_contrast_analysis(metric_root, metric_analysis)
            (metric_root / "metric.json").write_bytes(
                canonical_json_bytes({"metric": slug, "provenance": provenance[slug]})
            )
        _write_frame(analysis.mechanisms.mechanism_summary, temporary / "mechanism-summary.csv")
        _write_frame(analysis.mechanisms.status_pathologies, temporary / "status-pathologies.csv")
        _write_frame(analysis.mechanisms.pathology_summary, temporary / "pathology-summary.csv")
        _write_frame(
            analysis.mechanisms.pathology_breakdown,
            temporary / "pathology-breakdown.csv",
        )
        (temporary / "report.md").write_text(_report(analysis), encoding="utf-8", newline="\n")
        (temporary / "analysis-manifest.json").write_bytes(
            canonical_json_bytes(_manifest(analysis, temporary))
        )
        if output.exists():
            backup = output.with_name(f".{output.name}.old-{uuid.uuid4().hex}")
            output.replace(backup)
        temporary.replace(output)
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
        return {
            "run": str(run),
            "output": str(output),
            "pairs": len(
                analysis.contributions.summary[["target_a", "target_b"]].drop_duplicates()
            ),
            "tiers": 5,
            "targets": len(analysis.component_validation),
        }
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        if backup is not None and backup.exists() and not output.exists():
            backup.replace(output)
        raise
