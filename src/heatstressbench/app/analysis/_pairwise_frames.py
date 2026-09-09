"""Streaming pairwise frames and reports for run analysis."""

from __future__ import annotations

import math
from collections import Counter
from datetime import datetime
from itertools import combinations
from pathlib import Path
from typing import Any

from heatstressbench.app.analysis.pairwise import (
    _OUTLIERS_PER_PAIR,
    _THRESHOLDS,
    STATUSES,
    _Moments,
    _PairStats,
)
from heatstressbench.app.analysis.results import COMPONENTS
from heatstressbench.errors import RunError

_TARGET_STATUS_COLUMNS = ("target", "component", "status", "count", "percentage")
_PAIR_STATUS_COLUMNS = (
    "target_a",
    "target_b",
    "component",
    "target_a_status",
    "target_b_status",
    "count",
    "percentage",
)
_OUTLIER_COLUMNS = (
    "target_a",
    "target_b",
    "component",
    "rank",
    "shard_id",
    "cycle_ordinal",
    "row_id",
    "row_ordinal",
    "target_a_value_c",
    "target_b_value_c",
    "signed_delta_c",
    "absolute_delta_c",
)


def _status_codes(statuses: Any, np: Any) -> tuple[Any, Counter[str]]:
    unique, inverse, counts = np.unique(statuses, return_inverse=True, return_counts=True)
    names = [str(value) for value in unique.tolist()]
    if any(name not in STATUSES for name in names):
        raise RunError("run analysis encountered an unknown result status")
    ordered = sorted(STATUSES)
    mapping = {name: index for index, name in enumerate(ordered)}
    translated = np.asarray([mapping[name] for name in names], dtype=np.int16)[inverse]
    return translated, Counter(dict(zip(names, (int(value) for value in counts), strict=True)))


def _top_batch_outliers(
    absolute: Any,
    differences: Any,
    comparable_indices: Any,
    cycles: Any,
    row_ids: Any,
    ordinals: Any,
    *,
    shard_id: str,
    shard_index: int,
    left_values: Any,
    right_values: Any,
    np: Any,
) -> list[dict[str, object]]:
    size = int(absolute.size)
    if size == 0:
        return []
    wanted = min(_OUTLIERS_PER_PAIR, size)
    threshold = float(np.partition(absolute, size - wanted)[size - wanted])
    greater = np.flatnonzero(absolute > threshold)
    equal = np.flatnonzero(absolute == threshold)[: wanted - int(greater.size)]
    selected = np.concatenate((greater, equal))
    rows: list[dict[str, object]] = []
    for local in selected.tolist():
        source = int(comparable_indices[local])
        rows.append(
            {
                "_order": (shard_index, int(cycles[source]), int(ordinals[source])),
                "shard_id": shard_id,
                "cycle_ordinal": int(cycles[source]),
                "row_id": str(row_ids[source]),
                "row_ordinal": int(ordinals[source]),
                "target_a_value_c": float(left_values[local]),
                "target_b_value_c": float(right_values[local]),
                "signed_delta_c": float(differences[local]),
                "absolute_delta_c": float(absolute[local]),
            }
        )
    return rows


def _retain_outliers(current: list[dict[str, object]], candidates: list[dict[str, object]]) -> None:
    current.extend(candidates)
    current.sort(key=lambda row: (-float(row["absolute_delta_c"]), row["_order"]))
    del current[_OUTLIERS_PER_PAIR:]


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise RunError("run timestamps are malformed")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise RunError("run timestamps are malformed") from error


def _frames(
    root: Path,
    run: dict[str, object],
    target_moments: dict[tuple[str, str], _Moments],
    target_statuses: dict[tuple[str, str], Counter[str]],
    target_durations: dict[str, float],
    pair_stats: dict[tuple[str, str, str], _PairStats],
    pd: Any,
) -> dict[str, Any]:
    execution = run["execution"]
    assert isinstance(execution, dict)
    targets = [str(value) for value in execution["target_order"]]
    scheduler = run.get("scheduler")
    shards = execution.get("shard_order")
    assert isinstance(scheduler, dict) and isinstance(shards, list)
    created = _parse_time(run.get("created_at_utc"))
    completed = _parse_time(run.get("completed_at_utc"))
    candidate_rows = (
        sum(int(shard.get("candidate_rows", 0)) for shard in shards if isinstance(shard, dict))
        if isinstance(shards, list)
        else 0
    )
    date_range = execution.get("date_range")
    start = date_range.get("start") if isinstance(date_range, dict) else None
    end = date_range.get("end") if isinstance(date_range, dict) else None
    cycles = execution.get("cycles")
    if not isinstance(cycles, int) or isinstance(cycles, bool) or cycles < 1:
        raise RunError("run cycles are malformed")
    projected_rows = sum(target_statuses[targets[0], "wbgt"].values()) // cycles
    if projected_rows * cycles != sum(target_statuses[targets[0], "wbgt"].values()):
        raise RunError("run result cycle coverage differs")
    run_summary = pd.DataFrame(
        [
            {
                "run_id": run.get("id"),
                "run_path": str(root),
                "date_from": start,
                "date_to": end,
                "cycles": cycles,
                "shards": len(shards) if isinstance(shards, list) else 0,
                "targets": len(targets),
                "candidate_rows_per_target": candidate_rows,
                "projected_rows_per_target": projected_rows,
                "rejected_rows_per_target": candidate_rows - projected_rows,
                "maximum_rows_per_shard": execution.get("maximum_rows_per_shard"),
                "maximum_materializers": (
                    scheduler.get("maximum_materializers", 1) if isinstance(scheduler, dict) else 1
                ),
                "maximum_workers": (
                    scheduler.get("maximum_workers") if isinstance(scheduler, dict) else 1
                ),
                "wall_seconds": (completed - created).total_seconds(),
            }
        ]
    )
    target_rows = []
    status_rows = []
    for target in targets:
        for component in COMPONENTS:
            moments = target_moments[target, component]
            statuses = target_statuses[target, component]
            total = sum(statuses.values())
            ok = statuses.get("ok", 0)
            supported = moments.count > 0
            target_rows.append(
                {
                    "target": target,
                    "component": component,
                    "total_rows": total,
                    "ok_rows": ok,
                    "non_ok_rows": total - ok,
                    "ok_percentage": 100.0 * ok / total if total else float("nan"),
                    "mean_value_c": moments.mean if supported else float("nan"),
                    "stddev_value_c": (
                        math.sqrt(moments.m2 / moments.count) if supported else float("nan")
                    ),
                    "minimum_value_c": moments.minimum if supported else float("nan"),
                    "maximum_value_c": moments.maximum if supported else float("nan"),
                    "operational_execution_seconds": target_durations[target],
                }
            )
            for status, count in sorted(statuses.items()):
                status_rows.append(
                    {
                        "target": target,
                        "component": component,
                        "status": status,
                        "count": count,
                        "percentage": 100.0 * count / total if total else float("nan"),
                    }
                )
    pair_rows = []
    pair_status_rows = []
    outlier_rows = []
    for left, right in combinations(targets, 2):
        for component in COMPONENTS:
            stats = pair_stats[left, right, component]
            comparable = stats.differences.count
            supported = comparable > 0
            row = {
                "target_a": left,
                "target_b": right,
                "component": component,
                "total_rows": stats.total_rows,
                "mutually_ok_rows": comparable,
                "matched_success_percentage": (
                    100.0 * comparable / stats.total_rows if stats.total_rows else float("nan")
                ),
                "mean_delta_a_minus_b_c": (stats.differences.mean if supported else float("nan")),
                "mean_absolute_delta_c": (
                    stats.absolute_sum / comparable if supported else float("nan")
                ),
                "rmse_c": (
                    math.sqrt(stats.squared_sum / comparable) if supported else float("nan")
                ),
                "maximum_absolute_delta_c": (
                    float(stats.outliers[0]["absolute_delta_c"]) if supported else float("nan")
                ),
            }
            for threshold in _THRESHOLDS:
                label = str(threshold).replace(".", "_")
                row[f"within_{label}_c_count"] = stats.within[threshold]
                row[f"within_{label}_c_percentage"] = (
                    100.0 * stats.within[threshold] / comparable if supported else float("nan")
                )
            pair_rows.append(row)
            for (left_status, right_status), count in sorted(stats.statuses.items()):
                pair_status_rows.append(
                    {
                        "target_a": left,
                        "target_b": right,
                        "component": component,
                        "target_a_status": left_status,
                        "target_b_status": right_status,
                        "count": count,
                        "percentage": (
                            100.0 * count / stats.total_rows if stats.total_rows else float("nan")
                        ),
                    }
                )
            for rank, outlier in enumerate(stats.outliers, 1):
                outlier_rows.append(
                    {
                        "target_a": left,
                        "target_b": right,
                        "component": component,
                        "rank": rank,
                        **{key: value for key, value in outlier.items() if key != "_order"},
                    }
                )
    return {
        "run_summary": run_summary,
        "target_summary": pd.DataFrame(target_rows),
        "target_status_counts": pd.DataFrame(status_rows, columns=_TARGET_STATUS_COLUMNS),
        "pairwise_summary": pd.DataFrame(pair_rows),
        "pairwise_status_counts": pd.DataFrame(pair_status_rows, columns=_PAIR_STATUS_COLUMNS),
        "pairwise_outliers": pd.DataFrame(outlier_rows, columns=_OUTLIER_COLUMNS),
    }


def _markdown(frames: dict[str, Any]) -> str:
    run = frames["run_summary"].iloc[0]
    pairwise = frames["pairwise_summary"]
    display_pairs = pairwise[
        [
            "target_a",
            "target_b",
            "component",
            "mutually_ok_rows",
            "mean_delta_a_minus_b_c",
            "mean_absolute_delta_c",
            "rmse_c",
            "within_1_0_c_percentage",
            "maximum_absolute_delta_c",
        ]
    ].rename(
        columns={
            "target_a": "Target A",
            "target_b": "Target B",
            "component": "Component",
            "mutually_ok_rows": "Mutually ok",
            "mean_delta_a_minus_b_c": "Mean A-B (C)",
            "mean_absolute_delta_c": "MAE (C)",
            "rmse_c": "RMSE (C)",
            "within_1_0_c_percentage": "Within 1 C (%)",
            "maximum_absolute_delta_c": "Maximum absolute delta (C)",
        }
    )
    target = frames["target_summary"][
        [
            "target",
            "component",
            "total_rows",
            "ok_rows",
            "non_ok_rows",
            "ok_percentage",
            "mean_value_c",
        ]
    ].rename(
        columns={
            "target": "Target",
            "component": "Component",
            "total_rows": "Rows",
            "ok_rows": "Ok",
            "non_ok_rows": "Non-ok",
            "ok_percentage": "Ok (%)",
            "mean_value_c": "Mean value (C)",
        }
    )
    worst = frames["pairwise_outliers"]
    worst = worst[worst["rank"] == 1][
        [
            "target_a",
            "target_b",
            "component",
            "row_id",
            "target_a_value_c",
            "target_b_value_c",
            "absolute_delta_c",
        ]
    ].rename(
        columns={
            "target_a": "Target A",
            "target_b": "Target B",
            "component": "Component",
            "row_id": "Row ID",
            "target_a_value_c": "A (C)",
            "target_b_value_c": "B (C)",
            "absolute_delta_c": "Absolute delta (C)",
        }
    )
    status_overlap = frames["pairwise_status_counts"]
    status_overlap = status_overlap[
        ~((status_overlap["target_a_status"] == "ok") & (status_overlap["target_b_status"] == "ok"))
    ][
        [
            "target_a",
            "target_b",
            "component",
            "target_a_status",
            "target_b_status",
            "count",
            "percentage",
        ]
    ].rename(
        columns={
            "target_a": "Target A",
            "target_b": "Target B",
            "component": "Component",
            "target_a_status": "A status",
            "target_b_status": "B status",
            "count": "Rows",
            "percentage": "Rows (%)",
        }
    )
    status_section = (
        status_overlap.to_markdown(index=False, floatfmt=".3f")
        if not status_overlap.empty
        else "All target pairs returned `ok` for every projected row."
    )
    report = (
        "# Run comparison\n\n"
        "Computational status and numerical agreement are reported separately. "
        "An `ok` status denotes computational completion, not scientific validity.\n\n"
        "## Run\n\n"
        f"- Run: `{run['run_id']}`\n"
        f"- Date range: {run['date_from']} through {run['date_to']}\n"
        f"- Shards: {run['shards']}\n"
        f"- Targets: {run['targets']}\n"
        f"- Candidate rows per target: {run['candidate_rows_per_target']}\n"
        f"- Projected rows per target and cycle: {run['projected_rows_per_target']}\n"
        f"- Rejected rows per target and cycle: {run['rejected_rows_per_target']}\n"
        f"- Wall time: {run['wall_seconds']:.0f} seconds\n\n"
        "Recorded durations are operational metadata, not benchmark evidence.\n\n"
        "## Target outcomes\n\n"
        f"{target.to_markdown(index=False, floatfmt='.3f')}\n\n"
        "## Pairwise comparison\n\n"
        "Signed differences are Target A minus Target B and numerical metrics use only rows "
        "where both targets returned `ok`. Undefined statistics indicate zero comparable "
        "rows; zero support is not a successful numerical comparison.\n\n"
        f"{display_pairs.to_markdown(index=False, floatfmt='.3f')}\n\n"
        "## Non-success status overlap\n\n"
        f"{status_section}\n\n"
        "## Largest discrepancy per pair\n\n"
        f"{worst.to_markdown(index=False, floatfmt='.3f') if not worst.empty else 'No supported pairwise comparisons.'}\n"
    )
    if "factor_envelopes" in frames:
        envelopes = frames["factor_envelopes"]
        display = (
            envelopes.sort_values(
                ["maximum_absolute_effect_c", "rms_effect_c"], ascending=False
            ).head(30)
            if not envelopes.empty
            else envelopes
        )
        report += (
            "\n## Pairwise comparison by decomposition scenario\n\n"
            "A canonical row shared by scenarios is included once in each scenario to which "
            "the design assigns it. Numerical metrics use only mutually `ok` rows.\n\n"
        )
        scenarios = frames["scenario_pairwise_summary"]
        for scenario in scenarios["scenario"].drop_duplicates():
            display_scenario = scenarios[scenarios["scenario"].eq(scenario)].drop(
                columns=["scenario"]
            )
            report += (
                f"### {scenario}\n\n{display_scenario.to_markdown(index=False, floatfmt='.3f')}\n\n"
            )
        report += (
            "\n## Decomposition contrast envelopes\n\n"
            "These are unweighted, anchor-conditional discrete contrasts, not global factor "
            "importance estimates.\n\n"
            f"{display.to_markdown(index=False, floatfmt='.6f')}\n"
        )
    return report
