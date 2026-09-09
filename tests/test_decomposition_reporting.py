from __future__ import annotations

import json
from pathlib import Path

import pytest

from heatstressbench.app.analysis import decomposition_reporting as reporting
from heatstressbench.app.analysis.decomposition import (
    MetricContrastAnalysis,
)
from heatstressbench.app.analysis.decomposition_components import PRECOMPONENT_METRICS
from heatstressbench.app.analysis.decomposition_contributions import (
    CONTRIBUTION_COLUMNS,
    ComponentContributionAnalysis,
)
from heatstressbench.app.analysis.decomposition_mechanisms import MechanismAnalysis
from heatstressbench.app.analysis.decomposition_reporting import (
    DecompositionAnalysis,
    analyze_decomposition,
    write_decomposition_analysis,
)
from heatstressbench.errors import RunError
from heatstressbench.framework.records import canonical_json, sha256_file

pd = pytest.importorskip("pandas")


def _contrast(metric: str) -> MetricContrastAnalysis:
    empty = pd.DataFrame()
    return MetricContrastAnalysis(metric, empty, empty, empty, empty, empty)


def _analysis(tmp_path: Path) -> DecompositionAnalysis:
    run = tmp_path / "run"
    run.mkdir()
    contribution_rows = pd.DataFrame(
        [
            {
                "target_a": "a",
                "target_b": "b",
                "cycle_ordinal": 1,
                "row_id": "r1",
                "delta_wbgt_c": 0.3,
                "delta_tg_c": -2.0,
                "delta_tnwb_c": 1.0,
                "tg_contribution_c": -0.4,
                "tnwb_contribution_c": 0.7,
                "recomposed_delta_c": 0.3,
                "composition_residual_c": 0.0,
            }
        ]
    )
    contribution_summary = pd.DataFrame(
        [
            {
                "target_a": "a",
                "target_b": "b",
                "mutually_ok_rows": 1,
                "mean_delta_wbgt_c": 0.3,
                "maximum_absolute_composition_residual_c": 0.0,
            }
        ]
    )
    contributions = ComponentContributionAnalysis(contribution_rows, contribution_summary)
    tg = _contrast("tg")
    tnwb = _contrast("tnwb")
    findings = pd.DataFrame(
        [
            {
                "target_a": "a",
                "target_b": "b",
                "mechanism": "solar-geometry",
                "anchor_id": "anchor",
                "factor_a": "solar",
                "factor_b": "latitude",
                "contrast_type": "interaction",
                "maximum_absolute_effect_c": 2.0,
                "rms_effect_c": 1.0,
                "status_count": 0,
            }
        ]
    )
    mechanisms = MechanismAnalysis(
        tg,
        tnwb,
        {metric.slug: _contrast(metric.slug) for metric in PRECOMPONENT_METRICS},
        findings,
        findings,
        pd.DataFrame(),
        pd.DataFrame(),
        pd.DataFrame(
            [
                {
                    "unique_source_rows_with_pathology": 0,
                    "target_component_pathology_records": 0,
                    "pairwise_unavailable_rows": 0,
                }
            ]
        ),
        pd.DataFrame(
            [
                {
                    "record_type": "solver-domain-diagnostic",
                    "target": "a",
                    "target_a": "",
                    "target_b": "",
                    "component": "tnwb",
                    "status": "wet-bulb-pressure-pole",
                    "mechanism": "solver-domain",
                    "design_tier": "solver-pathology",
                    "unique_source_rows": 1,
                    "target_component_pathology_records": 0,
                    "pairwise_unavailable_rows": 0,
                }
            ]
        ),
    )
    validation = pd.DataFrame(
        [
            {
                "target": "a",
                "rows": 1,
                "maximum_probe_vs_recorded_wbgt_c": 0.0,
                "maximum_component_recomposition_error_c": 0.0,
            }
        ]
    )
    record = {
        "id": "run-test",
        "dataset": {"schema_id": "hsb-wbgt-decomposition-sweep-v2"},
        "targets": {"a": {"image": {"reference": "target:a", "resolved_id": "sha256:a"}}},
    }
    (run / "run-manifest.json").write_bytes(canonical_json(record))
    return DecompositionAnalysis(run, record, validation, contributions, mechanisms)


def test_hierarchical_writer_inventory_manifest_and_stopping_rule(tmp_path: Path) -> None:
    analysis = _analysis(tmp_path)
    output = analysis.run / "analysis" / "decomposition"
    result = write_decomposition_analysis(analysis, output)

    assert result["output"] == str(output)
    assert {path.name for path in output.iterdir()} == {
        "analysis-manifest.json",
        "component-validation.csv",
        "mechanism-summary.csv",
        "pathology-breakdown.csv",
        "pathology-summary.csv",
        "precomponents",
        "report.md",
        "status-pathologies.csv",
        "tg",
        "tnwb",
        "wbgt-component-contributions.csv",
        "wbgt-component-summary.csv",
    }
    manifest = json.loads((output / "analysis-manifest.json").read_text())
    assert manifest["design_schema_id"] == "hsb-wbgt-decomposition-sweep-v2"
    assert manifest["analysis_schema_id"] == "hsb-wbgt-decomposition-run-analysis-v1"
    assert manifest["format_version"] == 1
    assert manifest["run_manifest_sha256"] == sha256_file(analysis.run / "run-manifest.json")
    assert "run_sha256" not in manifest
    assert "component_sha256" in manifest
    assert "dataset_input_sha256" in manifest
    assert "target_input_sha256" in manifest
    assert "report.md" in manifest["output_sha256"]
    assert not any("matched" in key for key in manifest)
    assert (output / "tg" / "mechanism-findings.csv").is_file()
    assert (output / "tnwb" / "mechanism-findings.csv").is_file()
    report = (output / "report.md").read_text()
    assert "Actual run target WBGT values remain the authoritative" in report
    assert "not frequency-weighted or global factor importance" in report
    assert "Decomposition stops once a material discrepancy" in report
    assert "solar-geometry" in report
    assert "wet-bulb-pressure-pole" in report
    assert "engineering-design aggregate, not a climatic expectation" in report
    assert "matched-state" not in report
    with pytest.raises(RunError, match="already exists"):
        write_decomposition_analysis(analysis, output)
    write_decomposition_analysis(analysis, output, overwrite=True)


def test_empty_contributions_flow_through_analysis_reporting_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = tmp_path / "run"
    dataset = run / "dataset"
    dataset.mkdir(parents=True)
    pd.DataFrame({"row_id": ["r1"], "air_temperature_c": [20.0]}).to_csv(
        dataset / "workload.csv", index=False
    )
    cases = pd.DataFrame(
        [
            {
                "case_id": "baseline",
                "row_id": "r1",
                "anchor_id": "anchor",
                "kind": "baseline",
                "factor_a": "",
                "level_a": "",
                "tier_a": "",
                "factor_b": "",
                "level_b": "",
                "tier_b": "",
                "baseline_row_id": "r1",
                "factor_a_row_id": "",
                "factor_b_row_id": "",
                "mechanism": "reference",
            }
        ]
    )
    cases.to_csv(dataset / "design-cases.csv", index=False)
    (dataset / "design.json").write_bytes(canonical_json({"target_policies": {"a": {}, "b": {}}}))
    record = {
        "id": "empty-contributions",
        "dataset": {"schema_id": "hsb-wbgt-decomposition-sweep-v2"},
        "targets": {
            target: {"image": {"reference": f"target:{target}", "resolved_id": f"sha256:{target}"}}
            for target in ("a", "b")
        },
    }
    (run / "run-manifest.json").write_bytes(canonical_json(record))

    frames = {}
    for target in ("a", "b"):
        evidence = run / "results" / "all" / "0001" / target / "evidence.csv"
        evidence.parent.mkdir(parents=True)
        evidence.write_text("evidence\n", encoding="ascii")
        frames[target] = pd.DataFrame(
            [
                {
                    "cycle_ordinal": 1,
                    "row_id": "r1",
                    "row_ordinal": 1,
                    "tg_status": "ok",
                    "tg_c": 20.0,
                    "tnwb_status": "ok",
                    "tnwb_c": 20.0,
                    "wbgt_status": "non-convergent",
                    "wbgt_c": None,
                    "relative_humidity_percent": 50.0,
                    "air_vapour_pressure_hpa": 15.0,
                    "cosine_solar_zenith": 0.8,
                    "effective_solar_radiation_w_m2": 500.0,
                    "effective_direct_fraction": 0.8,
                    "effective_wind_speed_m_s": 1.0,
                    "effective_pressure_hpa": 1010.0,
                    "atmospheric_emissivity": 0.8,
                    "wet_bulb_saturation_vapour_pressure_hpa": 23.0,
                }
            ]
        )
    validation = pd.DataFrame(
        [
            {
                "target": target,
                "rows": 1,
                "probe_vs_recorded_wbgt_evaluated_rows": 0,
                "probe_vs_recorded_wbgt_unavailable_rows": 1,
                "maximum_probe_vs_recorded_wbgt_c": float("nan"),
                "component_recomposition_evaluated_rows": 0,
                "component_recomposition_unavailable_rows": 1,
                "maximum_component_recomposition_error_c": float("nan"),
            }
            for target in ("a", "b")
        ]
    )
    monkeypatch.setattr(reporting, "load_decomposition_run", lambda _run: (record, ["a", "b"], 1))
    monkeypatch.setattr(reporting, "validate_components", lambda _run: (frames, validation))

    analysis = analyze_decomposition(run)
    output = reporting.default_decomposition_output(run)
    write_decomposition_analysis(analysis, output)

    assert analysis.contributions.contributions.empty
    contribution_csv = output / "wbgt-component-contributions.csv"
    assert contribution_csv.read_text().splitlines() == [",".join(CONTRIBUTION_COLUMNS)]
    assert (output / "status-pathologies.csv").read_text().startswith("record_type,target,")
    assert "zero mutually-ok rows" in (output / "report.md").read_text()
    manifest = json.loads((output / "analysis-manifest.json").read_text())
    assert "wbgt-component-contributions.csv" in manifest["output_sha256"]
