from decimal import Decimal
from pathlib import Path

from heatstressbench.app.analysis.consequences import (
    WORK_RATES_W,
    WorkloadIdentity,
    analyze_consequences,
    classify_duty_cycle,
    compare_consequences,
    niosh_threshold_c,
    read_projection_identities,
    summarize_consequences,
)
from heatstressbench.app.analysis.results import ResultRow


def test_projection_identities_use_projected_row_keys(tmp_path: Path) -> None:
    path = tmp_path / "map.csv"
    path.write_text(
        "projected_row_id,source_row_id,location_id,window_id,interval_start_utc\n"
        "wbgt-row-00000001,power-singapore-1,singapore,march,2025-03-15T00:00:00Z\n",
        encoding="ascii",
    )
    assert read_projection_identities(path) == {
        "wbgt-row-00000001": WorkloadIdentity("singapore", "march")
    }


def test_threshold_equality_meets_frozen_duty_cycle() -> None:
    threshold = niosh_threshold_c(
        acclimatization="acclimatized",
        work_rate_w=WORK_RATES_W["heavy"],
        duty_fraction=Decimal("0.5"),
    )
    assert classify_duty_cycle(
        threshold,
        acclimatization="acclimatized",
        work_rate_w=WORK_RATES_W["heavy"],
    ) == ("30-min", 30)
    assert classify_duty_cycle(
        threshold + Decimal("0.000000001"),
        acclimatization="acclimatized",
        work_rate_w=WORK_RATES_W["heavy"],
    ) == ("15-min", 15)


def test_consequences_preserve_unavailable_rows_and_denominators() -> None:
    identities = {
        "row-1": WorkloadIdentity("singapore", "march"),
        "row-2": WorkloadIdentity("singapore", "march"),
    }
    rows = [
        ResultRow(1, "row-1", 1, "ok", Decimal(30)),
        ResultRow(1, "row-2", 2, "non-convergent", None),
    ]
    consequences = analyze_consequences(
        rows,
        identities,
        target_id="left",
        configuration_id="native",
    )
    assert len(consequences) == 12
    assert sum(row.status == "unavailable" for row in consequences) == 6
    summary = summarize_consequences(consequences)
    assert len(summary) == 6
    assert all(item["total_sampled_rows"] == 2 for item in summary)
    assert all(item["target_ok_rows"] == 1 for item in summary)


def test_pairwise_summary_counts_threshold_flips_and_transitions() -> None:
    identities = {"row-1": WorkloadIdentity("singapore", "march")}
    left = analyze_consequences(
        [ResultRow(1, "row-1", 1, "ok", Decimal(20))],
        identities,
        target_id="left",
        configuration_id="native",
    )
    right = analyze_consequences(
        [ResultRow(1, "row-1", 1, "ok", Decimal(35))],
        identities,
        target_id="right",
        configuration_id="native",
    )
    summary = compare_consequences(
        left,
        right,
        left_target_id="left",
        right_target_id="right",
    )
    assert summary.total_rows == 6
    assert summary.comparable_rows == 6
    assert summary.threshold_flips == 6
    assert summary.threshold_flip_pct == 100
    assert summary.duty_category_changes == 6
    assert summary.duty_category_change_pct == 100
    assert summary.total_weather_hours == 1
    assert summary.comparable_weather_hours == 1
    assert summary.weather_hours_with_threshold_flip == 1
    assert summary.weather_hours_with_category_change == 1
    assert summary.work_minute_difference > 0
    assert summary.absolute_work_minute_difference == summary.work_minute_difference


def test_weather_hour_denominator_excludes_unavailable_without_multiplying_scenarios() -> None:
    identities = {
        "row-1": WorkloadIdentity("singapore", "march"),
        "row-2": WorkloadIdentity("singapore", "march"),
    }
    left = analyze_consequences(
        [
            ResultRow(1, "row-1", 1, "ok", Decimal(25)),
            ResultRow(1, "row-2", 2, "target-error", None),
        ],
        identities,
        target_id="left",
        configuration_id="native",
    )
    right = analyze_consequences(
        [
            ResultRow(1, "row-1", 1, "ok", Decimal(30)),
            ResultRow(1, "row-2", 2, "ok", Decimal(30)),
        ],
        identities,
        target_id="right",
        configuration_id="native",
    )
    summary = compare_consequences(left, right, left_target_id="left", right_target_id="right")
    assert summary.total_rows == 12
    assert summary.comparable_rows == 6
    assert summary.unavailable_rows == 6
    assert summary.total_weather_hours == 2
    assert summary.comparable_weather_hours == 1
    assert summary.unavailable_weather_hours == 1
    assert summary.weather_hours_with_threshold_flip <= 1
    assert summary.weather_hours_with_category_change <= 1
