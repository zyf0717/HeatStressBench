from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from heatstressbench.app.analysis import decomposition_components as components
from heatstressbench.app.analysis.decomposition_components import (
    COMPONENT_HEADER,
    read_component_frame,
)
from heatstressbench.app.analysis.decomposition_contributions import (
    CONTRIBUTION_COLUMNS,
    SUMMARY_COLUMNS,
    analyze_component_contributions,
    design_row_metadata,
)
from heatstressbench.app.results import _component_identity
from heatstressbench.errors import RunError

pd = pytest.importorskip("pandas")


def _frame(offset_tg: float = 0.0, offset_tnwb: float = 0.0):
    rows = []
    for ordinal, (tg, tnwb) in enumerate(((30.0, 20.0), (40.0, 25.0)), 1):
        rows.append(
            {
                "cycle_ordinal": 1,
                "row_id": f"row-{ordinal}",
                "row_ordinal": ordinal,
                "tg_status": "ok",
                "tg_c": tg + offset_tg,
                "tnwb_status": "ok",
                "tnwb_c": tnwb + offset_tnwb,
                "wbgt_status": "ok",
                "wbgt_c": 0.1 * 25 + 0.2 * (tg + offset_tg) + 0.7 * (tnwb + offset_tnwb),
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
    broken.loc[0, "wbgt_c"] += 0.01
    with pytest.raises(RunError, match="component identity differs"):
        analyze_component_contributions({"target-a": _frame(), "target-b": broken}, _design())


def test_empty_component_contributions_retain_schemas_and_zero_support() -> None:
    left = _frame()
    right = _frame(2.0, -1.0)
    left[["wbgt_status", "tg_status", "tnwb_status"]] = "non-convergent"
    left[["wbgt_c", "tg_c", "tnwb_c"]] = None

    analysis = analyze_component_contributions({"target-a": left, "target-b": right}, _design())

    assert analysis.contributions.empty
    assert tuple(analysis.contributions.columns) == CONTRIBUTION_COLUMNS
    assert tuple(analysis.summary.columns) == SUMMARY_COLUMNS
    assert len(analysis.summary) == 5
    assert analysis.summary["mutually_ok_rows"].eq(0).all()
    assert analysis.summary[list(SUMMARY_COLUMNS[5:])].isna().all().all()


def test_mixed_supported_and_unsupported_contribution_pairs_are_retained() -> None:
    unsupported = _frame()
    unsupported[["wbgt_status", "tg_status", "tnwb_status"]] = "non-convergent"
    unsupported[["wbgt_c", "tg_c", "tnwb_c"]] = None

    analysis = analyze_component_contributions(
        {
            "target-a": _frame(),
            "target-b": _frame(2.0, -1.0),
            "target-c": unsupported,
        },
        _design(),
    )

    assert set(
        zip(
            analysis.contributions["target_a"],
            analysis.contributions["target_b"],
            strict=True,
        )
    ) == {("target-a", "target-b")}
    assert len(analysis.summary) == 15
    aggregates = analysis.summary[analysis.summary["design_tier"].eq("all-designed-cases")]
    assert aggregates["mutually_ok_rows"].tolist() == [2, 0, 0]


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


def _validate_frame(wbgt: list[float | None], wbgt_status: list[str]):
    size = len(wbgt)
    return pd.DataFrame(
        {
            "cycle_ordinal": [1] * size,
            "row_id": [f"row-{ordinal}" for ordinal in range(1, size + 1)],
            "row_ordinal": list(range(1, size + 1)),
            "tg_status": ["ok"] * size,
            "tg_c": [20.0] * size,
            "tnwb_status": ["ok"] * size,
            "tnwb_c": [20.0] * size,
            "wbgt_status": wbgt_status,
            "wbgt_c": wbgt,
        }
    )


def _mock_component_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, frame) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    pd.DataFrame(
        {
            "row_id": frame["row_id"],
            "air_temperature_c": [20.0] * len(frame),
        }
    ).to_csv(dataset / "workload.csv", index=False)
    recorded = frame[["cycle_ordinal", "row_id", "row_ordinal", "wbgt_status", "wbgt_c"]]
    monkeypatch.setattr(components, "load_decomposition_run", lambda _path: ({}, ["a"], 1))
    monkeypatch.setattr(components, "_result_root", lambda *_args: tmp_path)
    monkeypatch.setattr(components, "read_component_frame", lambda _path: frame.copy())
    monkeypatch.setattr(components, "_recorded_frame", lambda *_args: recorded.copy())


@pytest.mark.parametrize(
    ("wbgt", "status"),
    [([21.0], ["ok"]), ([21.0, None], ["ok", "non-convergent"])],
)
def test_component_validation_rejects_supported_recomposition_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wbgt: list[float | None],
    status: list[str],
) -> None:
    _mock_component_validation(tmp_path, monkeypatch, _validate_frame(wbgt, status))

    with pytest.raises(RunError, match="recomposition differs"):
        components.validate_components(tmp_path)


def test_component_validation_reports_support_and_unavailable_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_component_validation(
        tmp_path,
        monkeypatch,
        _validate_frame([20.0, None], ["ok", "non-convergent"]),
    )

    _, validation = components.validate_components(tmp_path)
    row = validation.iloc[0]
    assert row["component_recomposition_evaluated_rows"] == 1
    assert row["component_recomposition_unavailable_rows"] == 1
    assert row["maximum_component_recomposition_error_c"] == pytest.approx(0)


def test_component_validation_reports_undefined_maxima_for_zero_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_component_validation(
        tmp_path,
        monkeypatch,
        _validate_frame([None], ["non-convergent"]),
    )

    _, validation = components.validate_components(tmp_path)
    row = validation.iloc[0]
    assert row["probe_vs_recorded_wbgt_evaluated_rows"] == 0
    assert row["component_recomposition_evaluated_rows"] == 0
    assert pd.isna(row["maximum_probe_vs_recorded_wbgt_c"])
    assert pd.isna(row["maximum_component_recomposition_error_c"])


def _evidence_frame():
    values = {
        "cycle_ordinal": [1],
        "row_id": ["row-1"],
        "row_ordinal": [1],
        "tg_status": ["ok"],
        "tg_c": [30.0],
        "tnwb_status": ["ok"],
        "tnwb_c": [20.0],
        "wbgt_status": ["ok"],
        "wbgt_c": [22.5],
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
    return pd.DataFrame(values, columns=COMPONENT_HEADER)


@pytest.mark.parametrize("defect", ["duplicate", "status", "missing", "infinite"])
def test_component_reader_rejects_identity_and_status_value_defects(
    tmp_path: Path, defect: str
) -> None:
    frame = _evidence_frame()
    if defect == "duplicate":
        frame = pd.concat([frame, frame], ignore_index=True)
    elif defect == "status":
        frame.loc[0, "tg_status"] = "unknown"
    elif defect == "missing":
        frame.loc[0, "tg_c"] = None
    else:
        frame.loc[0, "tg_c"] = float("inf")
    path = tmp_path / "components.csv"
    frame.to_csv(path, index=False, lineterminator="\n", na_rep="")
    with pytest.raises(RunError):
        read_component_frame(path)


@pytest.mark.parametrize("column", components.RAW_PRECOMPONENTS)
def test_missing_evidence_preserves_finite_target_outputs(tmp_path: Path, column: str) -> None:
    frame = _evidence_frame()
    frame.loc[0, "tnwb_c"] = -273.15
    frame.loc[0, "wbgt_c"] = 0.1 * 25 + 0.2 * 30 + 0.7 * -273.15
    result = SimpleNamespace(**frame.iloc[0].to_dict())
    frame.loc[0, column] = None
    path = tmp_path / "evidence.csv"
    frame.to_csv(path, index=False, lineterminator="\n", na_rep="")

    count, _ = _component_identity(
        tmp_path,
        [{"row_id": "row-1", "air_temperature_c": "25"}],
        [result],
        target="kong-huber-pywbgt",
        cycles=1,
    )
    read = read_component_frame(path)

    assert count == 1
    assert pd.isna(read.loc[0, column])
    assert read.loc[0, "tnwb_c"] == -273.15
    assert read.loc[0, "wbgt_c"] == pytest.approx(result.wbgt_c)
    assert read.loc[0, ["tnwb_status", "tg_status", "wbgt_status"]].eq("ok").all()


@pytest.mark.parametrize("value", ["NaN", "inf", "-inf", "malformed"])
def test_nonblank_evidence_must_be_finite_numeric(tmp_path: Path, value: str) -> None:
    frame = _evidence_frame()
    frame["wet_bulb_saturation_vapour_pressure_hpa"] = value
    path = tmp_path / "evidence.csv"
    frame.to_csv(path, index=False, lineterminator="\n")
    with pytest.raises(RunError, match="precomponent"):
        read_component_frame(path)
    with pytest.raises(RunError, match=r"malformed|non-finite"):
        _component_identity(
            tmp_path,
            [{"row_id": "row-1", "air_temperature_c": "25"}],
            [SimpleNamespace(**frame.iloc[0].to_dict())],
            target="test",
            cycles=1,
        )


@pytest.mark.parametrize("saturation", [None, 1010.0, 23.0])
def test_wet_bulb_diagnostics_have_independent_statuses(tmp_path: Path, saturation) -> None:
    (tmp_path / "dataset").mkdir()
    (tmp_path / "dataset" / "workload.csv").write_text(
        "row_id,air_temperature_c\nrow-1,25\n", encoding="ascii"
    )
    frame = _evidence_frame()
    frame.loc[0, "wet_bulb_saturation_vapour_pressure_hpa"] = saturation
    original = frame[list(COMPONENT_HEADER[:9])].copy()

    components.derive_precomponents(tmp_path, {"kong-huber-pywbgt": frame})

    pd.testing.assert_frame_equal(frame[list(COMPONENT_HEADER[:9])], original)
    ratio = "wet_bulb_vapour_pressure_ratio"
    expected = (
        "non-convergent" if saturation is None else "non-finite" if saturation == 1010 else "ok"
    )
    assert frame.loc[0, f"{ratio}__status"] == expected
    assert pd.isna(frame.loc[0, ratio]) == (expected != "ok")
    for metric in components.PRECOMPONENT_METRICS:
        assert metric.status_column in frame
