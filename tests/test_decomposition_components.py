from __future__ import annotations

from pathlib import Path

import pytest

from heatstressbench.app.wbgt.decomposition.components import (
    COMPONENT_HEADER,
    read_component_frame,
)
from heatstressbench.app.wbgt.decomposition.contributions import (
    analyze_component_contributions,
    design_row_metadata,
)
from heatstressbench.errors import CampaignError

pd = pytest.importorskip("pandas")


def _frame(offset_tg: float = 0.0, offset_tnwb: float = 0.0):
    rows = []
    for ordinal, (tg, tnwb) in enumerate(((30.0, 20.0), (40.0, 25.0)), 1):
        rows.append(
            {
                "cycle_ordinal": 1,
                "row_id": f"row-{ordinal}",
                "row_ordinal": ordinal,
                "globe_status": "ok",
                "globe_value_c": tg + offset_tg,
                "natural_wet_bulb_status": "ok",
                "natural_wet_bulb_value_c": tnwb + offset_tnwb,
                "wbgt_status": "ok",
                "wbgt_value_c": 0.1 * 25 + 0.2 * (tg + offset_tg) + 0.7 * (tnwb + offset_tnwb),
            }
        )
    return pd.DataFrame(rows)


def _design():
    return pd.DataFrame(
        [
            {
                "case_id": f"case-{ordinal}",
                "row_id": f"row-{ordinal}",
                "kind": "baseline",
                "tier_a": "",
                "tier_b": "",
                "mechanism": "reference",
            }
            for ordinal in (1, 2)
        ]
    )


def test_exact_component_contributions_and_signed_summary() -> None:
    analysis = analyze_component_contributions(
        {"target-a": _frame(), "target-b": _frame(2.0, -1.0)}, _design()
    )

    assert len(analysis.contributions) == 2
    row = analysis.contributions.iloc[0]
    assert row["delta_wbgt_c"] == pytest.approx(0.3)
    assert row["tg_contribution_c"] == pytest.approx(-0.4)
    assert row["tnwb_contribution_c"] == pytest.approx(0.7)
    assert row["composition_residual_c"] == pytest.approx(0)
    aggregate = analysis.summary[analysis.summary["design_tier"].eq("all-designed-cases")].iloc[0]
    assert aggregate["aggregate_kind"] == "engineering-design aggregate"
    assert aggregate["mutually_ok_rows"] == 2
    assert "percentage" not in " ".join(analysis.summary.columns)


def test_component_contribution_identity_violation_fails() -> None:
    broken = _frame(2.0, -1.0)
    broken.loc[0, "wbgt_value_c"] += 0.01
    with pytest.raises(CampaignError, match="component identity differs"):
        analyze_component_contributions({"target-a": _frame(), "target-b": broken}, _design())


def test_design_tier_precedence_is_exclusive_and_zero_strata_are_retained() -> None:
    design = pd.DataFrame(
        [
            {
                "case_id": "c1",
                "row_id": "row-1",
                "kind": "baseline",
                "tier_a": "",
                "tier_b": "",
                "mechanism": "reference",
            },
            {
                "case_id": "c2",
                "row_id": "row-1",
                "kind": "main",
                "tier_a": "implementation-boundary",
                "tier_b": "",
                "mechanism": "wind-processing",
            },
            {
                "case_id": "c3",
                "row_id": "row-2",
                "kind": "boundary",
                "tier_a": "physical-stress",
                "tier_b": "",
                "mechanism": "solver-domain",
            },
        ]
    )
    metadata = design_row_metadata(design, pd)
    assert metadata.loc["row-1", "design_tier"] == "implementation-boundary"
    assert metadata.loc["row-2", "design_tier"] == "solver-pathology"

    analysis = analyze_component_contributions(
        {"target-a": _frame(), "target-b": _frame(2.0, -1.0)}, design
    )
    assert list(analysis.summary["design_tier"]) == [
        "reference",
        "implementation-boundary",
        "physical-stress",
        "solver-pathology",
        "all-designed-cases",
    ]
    assert (
        analysis.summary.loc[
            analysis.summary["design_tier"].eq("physical-stress"), "mutually_ok_rows"
        ].item()
        == 0
    )


@pytest.mark.parametrize("defect", ["duplicate", "status", "missing"])
def test_component_reader_rejects_identity_and_status_value_defects(
    tmp_path: Path, defect: str
) -> None:
    values = {
        "cycle_ordinal": [1],
        "row_id": ["row-1"],
        "row_ordinal": [1],
        "globe_status": ["ok"],
        "globe_value_c": [30.0],
        "natural_wet_bulb_status": ["ok"],
        "natural_wet_bulb_value_c": [20.0],
        "wbgt_status": ["ok"],
        "wbgt_value_c": [22.5],
        "relative_humidity_percent": [50.0],
        "air_vapour_pressure_hpa": [15.0],
        "cosine_solar_zenith": [0.8],
        "effective_solar_radiation_w_m2": [500.0],
        "effective_direct_fraction": [0.8],
        "effective_wind_speed_m_s": [1.0],
        "effective_pressure_hpa": [1010.0],
        "atmospheric_emissivity": [0.8],
        "wet_bulb_saturation_vapour_pressure_hpa": [23.0],
    }
    frame = pd.DataFrame(values, columns=COMPONENT_HEADER)
    if defect == "duplicate":
        frame = pd.concat([frame, frame], ignore_index=True)
    elif defect == "status":
        frame.loc[0, "globe_status"] = "unknown"
    else:
        frame.loc[0, "globe_value_c"] = None
    path = tmp_path / "components.csv"
    frame.to_csv(path, index=False, lineterminator="\n", na_rep="")
    with pytest.raises(CampaignError):
        read_component_frame(path)
