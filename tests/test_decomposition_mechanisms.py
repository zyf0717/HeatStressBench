from __future__ import annotations

import pytest

from heatstressbench.app.analysis.decomposition import (
    MetricContrastAnalysis,
    analyze_metric_contrasts,
    analyze_scenario_pairs,
)
from heatstressbench.app.analysis.decomposition_components import PRECOMPONENT_METRICS
from heatstressbench.app.analysis.decomposition_mechanisms import (
    _ranked_findings,
    _status_pathologies,
)
from heatstressbench.errors import RunError

pd = pytest.importorskip("pandas")


def test_scenario_pairwise_summary_preserves_membership_cycles_and_statuses() -> None:
    def frame(target: str):
        values = {
            "target-a": [3.0, 5.0, 7.0, 9.0],
            "target-b": [1.0, 2.0, 4.0, None],
        }[target]
        return pd.DataFrame(
            {
                "cycle_ordinal": [1, 1, 2, 2],
                "row_id": ["shared", "only-a", "shared", "only-a"],
                "status": [
                    "ok",
                    "ok",
                    "ok",
                    "target-error" if target == "target-b" else "ok",
                ],
                "value": values,
            }
        )

    cases = pd.DataFrame(
        {
            "anchor_id": ["scenario-a", "scenario-a", "scenario-b"],
            "row_id": ["shared", "only-a", "shared"],
        }
    )
    summary = analyze_scenario_pairs(
        {"target-a": frame("target-a"), "target-b": frame("target-b")}, cases
    )

    assert list(summary["scenario"]) == ["scenario-a", "scenario-b"]
    first, second = summary.iloc[0], summary.iloc[1]
    assert (first["rows_per_cycle"], first["cycles"], first["mutually_ok_rows"]) == (2, 2, 3)
    assert first["mean_delta_a_minus_b_c"] == pytest.approx(8 / 3)
    assert (second["rows_per_cycle"], second["cycles"], second["mutually_ok_rows"]) == (
        1,
        2,
        2,
    )
    assert second["mean_delta_a_minus_b_c"] == pytest.approx(2.5)


def _cases():
    columns = (
        "case_id",
        "row_id",
        "anchor_id",
        "kind",
        "factor_a",
        "level_a",
        "tier_a",
        "factor_b",
        "level_b",
        "tier_b",
        "baseline_row_id",
        "factor_a_row_id",
        "factor_b_row_id",
        "outcome_scope",
        "mechanism",
        "boundary_id",
    )
    rows = (
        (
            "c0",
            "r0",
            "anchor",
            "baseline",
            "",
            "",
            "",
            "",
            "",
            "",
            "r0",
            "",
            "",
            "shared",
            "reference",
            "",
        ),
        (
            "c1",
            "r1",
            "anchor",
            "main",
            "air_temperature_c",
            "30",
            "reference",
            "",
            "",
            "",
            "r0",
            "r1",
            "",
            "shared",
            "humidity-vapour-pressure",
            "",
        ),
        (
            "c2",
            "r2",
            "anchor",
            "main",
            "wind_speed_m_s",
            "2",
            "reference",
            "",
            "",
            "",
            "r0",
            "r2",
            "",
            "shared",
            "wind-processing",
            "",
        ),
        (
            "c3",
            "r3",
            "anchor",
            "interaction",
            "air_temperature_c",
            "30",
            "reference",
            "wind_speed_m_s",
            "2",
            "reference",
            "r0",
            "r1",
            "r2",
            "tg",
            "wind-processing",
            "",
        ),
        (
            "c4",
            "r4",
            "anchor",
            "main",
            "pressure_hpa",
            "900",
            "reference",
            "",
            "",
            "",
            "r0",
            "r4",
            "",
            "shared",
            "pressure",
            "",
        ),
        (
            "c5",
            "r5",
            "anchor",
            "interaction",
            "air_temperature_c",
            "30",
            "reference",
            "pressure_hpa",
            "900",
            "reference",
            "r0",
            "r1",
            "r4",
            "tnwb",
            "pressure",
            "",
        ),
    )
    return pd.DataFrame(rows, columns=columns)


def _frames(*, fail_tg_joint: bool = False):
    frames = {}
    for target, offset in (("a", 0.0), ("b", 1.0)):
        statuses = ["ok"] * 6
        values = [
            0.0 + offset,
            2.0 + offset,
            3.0 + offset,
            8.0 + offset,
            4.0 + offset,
            10.0 + offset,
        ]
        if fail_tg_joint and target == "b":
            statuses[3] = "non-convergent"
            values[3] = None
        frames[target] = pd.DataFrame(
            {
                "cycle_ordinal": [1] * 6,
                "row_id": [f"r{index}" for index in range(6)],
                "status": statuses,
                "value": values,
            }
        )
    return frames


def _policies():
    return {
        target: {
            "pressure_hpa": {"policy": "swept"},
            "direct_fraction": {"policy": "swept"},
        }
        for target in ("a", "b")
    }


def test_component_scopes_filter_interactions_but_retain_all_main_effects() -> None:
    policies = _policies()
    tg = analyze_metric_contrasts(
        _frames(), _cases(), policies, metric="tg", interaction_scopes={"tg", "shared"}
    )
    tnwb = analyze_metric_contrasts(
        _frames(), _cases(), policies, metric="tnwb", interaction_scopes={"tnwb", "shared"}
    )

    assert set(tg.main_effects["factor_a"]) == {
        "air_temperature_c",
        "wind_speed_m_s",
        "pressure_hpa",
    }
    assert set(tg.interactions["outcome_scope"]) == {"tg"}
    assert set(tnwb.interactions["outcome_scope"]) == {"tnwb"}


def test_contrast_status_failure_is_retained() -> None:
    analysis = analyze_metric_contrasts(
        _frames(fail_tg_joint=True),
        _cases(),
        _policies(),
        metric="tg",
        interaction_scopes={"tg", "shared"},
    )
    assert analysis.interactions.empty
    assert len(analysis.status_effects) == 1
    assert "non-convergent" in analysis.status_effects.iloc[0]["required_statuses"]


def test_generic_contrast_rejects_duplicate_metric_identity() -> None:
    frames = _frames()
    frames["a"] = pd.concat([frames["a"], frames["a"].iloc[[0]]], ignore_index=True)
    with pytest.raises(RunError, match="duplicated"):
        analyze_metric_contrasts(frames, _cases(), _policies(), metric="tg")


def test_precomponent_provenance_is_explicit() -> None:
    provenance = {metric.slug: metric.provenance for metric in PRECOMPONENT_METRICS}
    assert provenance["air-vapour-pressure"] == "target-native/replayed"
    assert provenance["incoming-longwave-flux"] == "derived-comparable-diagnostic"
    assert provenance["wet-bulb-pressure-margin"] == "derived-comparable-diagnostic"


def test_ranked_findings_include_main_interaction_and_status_counts() -> None:
    main = pd.DataFrame(
        [
            {
                "target_a": "a",
                "target_b": "b",
                "mechanism": "wind-processing",
                "anchor_id": "anchor",
                "factor_a": "wind",
                "effect_on_delta_c": 2.0,
            }
        ]
    )
    interactions = pd.DataFrame(
        [
            {
                "target_a": "a",
                "target_b": "b",
                "mechanism": "shortwave",
                "anchor_id": "anchor",
                "factor_a": "wind",
                "factor_b": "solar",
                "interaction_c": -3.0,
            }
        ]
    )
    statuses = pd.DataFrame(
        [
            {
                "target_a": "a",
                "target_b": "b",
                "mechanism": "shortwave",
                "anchor_id": "anchor",
                "factor_a": "wind",
                "factor_b": "solar",
                "kind": "interaction",
            }
        ]
    )
    analysis = MetricContrastAnalysis(
        "tg", main, interactions, statuses, pd.DataFrame(), pd.DataFrame()
    )
    findings = _ranked_findings(analysis, pd)
    assert list(findings["contrast_type"]) == ["interaction", "main-effect"]
    assert findings.iloc[0]["maximum_absolute_effect_c"] == 3.0
    assert findings.iloc[0]["status_count"] == 1


def test_pathology_counts_deduplicate_pairwise_records_and_keep_pressure_pole() -> None:
    design = pd.DataFrame(
        [
            {
                "case_id": "c1",
                "row_id": "r1",
                "kind": "boundary",
                "tier_a": "physical-stress",
                "tier_b": "",
                "mechanism": "solver-domain",
            }
        ]
    )
    frame = pd.DataFrame(
        [
            {
                "cycle_ordinal": 1,
                "row_id": "r1",
                "globe_status": "non-convergent",
                "natural_wet_bulb_status": "target-error",
                "wet_bulb_pressure_margin_hpa": -2.0,
            }
        ]
    )
    statuses = pd.DataFrame(
        [
            {
                "target_a": "a",
                "target_b": "b",
                "cycle_ordinal": 1,
                "row_id": "r1",
                "case_id": case_id,
                "mechanism": "solver-domain",
                "required_statuses": "current=target-error",
                "kind": "main",
            }
            for case_id in ("c1", "c2")
        ]
    )
    contrast = MetricContrastAnalysis(
        "tg", pd.DataFrame(), pd.DataFrame(), statuses, pd.DataFrame(), pd.DataFrame()
    )
    tnwb = MetricContrastAnalysis(
        "tnwb", pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
    )
    detail, summary, _ = _status_pathologies({"a": frame}, contrast, tnwb, design, pd)
    counts = summary.iloc[0]
    assert counts["unique_source_rows_with_pathology"] == 1
    assert counts["target_component_pathology_records"] == 2
    assert counts["pairwise_unavailable_rows"] == 1
    assert "wet-bulb-pressure-pole" in set(detail["status"])
