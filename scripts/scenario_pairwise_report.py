"""Generate pairwise WBGT comparisons stratified by decomposition scenario."""

from __future__ import annotations

import argparse
import json
from itertools import combinations
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

RESULT_COLUMNS = ("cycle_ordinal", "row_id", "status", "value_c")


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign", type=Path, help="decomposition campaign directory")
    parser.add_argument("output", type=Path, help="Markdown report path")
    return parser.parse_args()


def _read_campaign(campaign_path: Path) -> tuple[str, list[str]]:
    with (campaign_path / "campaign.json").open(encoding="utf-8") as stream:
        campaign = json.load(stream)
    if campaign.get("dataset", {}).get("profile") != "decomposition-sweep":
        raise ValueError("campaign is not a decomposition sweep")
    targets = campaign.get("execution", {}).get("target_order")
    if not isinstance(targets, list) or len(targets) < 2:
        raise ValueError("campaign target order is missing or malformed")
    return str(campaign["id"]), [str(target) for target in targets]


def _read_memberships(campaign_path: Path) -> pd.DataFrame:
    path = campaign_path / "dataset" / "design-cases.csv"
    cases = pd.read_csv(path, dtype=str, keep_default_na=False)
    required = {"anchor_id", "row_id"}
    if not required.issubset(cases.columns):
        raise ValueError("design-case scenario columns are missing")
    memberships = cases[["anchor_id", "row_id"]].drop_duplicates()
    if memberships.duplicated(["anchor_id", "row_id"]).any():
        raise ValueError("duplicate scenario membership")
    return memberships.rename(columns={"anchor_id": "scenario"})


def _read_results(campaign_path: Path, target: str) -> pd.DataFrame:
    path = campaign_path / "results" / target / "results.csv"
    frame = pd.read_csv(path, usecols=list(RESULT_COLUMNS), dtype={"row_id": str})
    if frame.duplicated(["cycle_ordinal", "row_id"]).any():
        raise ValueError(f"duplicate result identity for target {target}")
    frame["value_c"] = pd.to_numeric(frame["value_c"], errors="coerce")
    ok = frame["status"].eq("ok")
    if not np.isfinite(frame.loc[ok, "value_c"].to_numpy(dtype=float)).all():
        raise ValueError(f"target {target} has a non-finite ok result")
    return frame.rename(columns={"status": f"{target}__status", "value_c": f"{target}__value_c"})


def _scenario_results(
    campaign_path: Path, memberships: pd.DataFrame, targets: list[str]
) -> pd.DataFrame:
    results = [_read_results(campaign_path, target) for target in targets]
    identities = results[0][["cycle_ordinal", "row_id"]]
    expected = pd.MultiIndex.from_frame(identities)
    for target, frame in zip(targets[1:], results[1:], strict=True):
        actual = pd.MultiIndex.from_frame(frame[["cycle_ordinal", "row_id"]])
        if not expected.equals(actual):
            raise ValueError(f"result identity/order differs for target {target}")

    combined = memberships.merge(results[0], on="row_id", how="inner", validate="many_to_many")
    for frame in results[1:]:
        combined = combined.merge(
            frame, on=["cycle_ordinal", "row_id"], how="inner", validate="many_to_one"
        )
    cycles = int(identities["cycle_ordinal"].nunique())
    expected_rows = len(memberships) * cycles
    if len(combined) != expected_rows:
        raise ValueError("scenario membership and target result coverage differ")
    return combined


def _pairwise_table(
    scenario: pd.DataFrame,
    targets: list[str],
    *,
    unit: str = "C",
    threshold: float = 1.0,
) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for left, right in combinations(targets, 2):
        comparable = scenario[f"{left}__status"].eq("ok") & scenario[f"{right}__status"].eq("ok")
        difference = scenario.loc[comparable, f"{left}__value_c"].to_numpy(
            dtype=float
        ) - scenario.loc[comparable, f"{right}__value_c"].to_numpy(dtype=float)
        if difference.size == 0:
            mean = mae = rmse = within = maximum = np.nan
        else:
            absolute = np.abs(difference)
            mean = float(np.mean(difference))
            mae = float(np.mean(absolute))
            rmse = float(np.sqrt(np.mean(np.square(difference))))
            within = float(100.0 * np.mean(absolute <= threshold))
            maximum = float(np.max(absolute))
        rows.append(
            {
                "Target A": left,
                "Target B": right,
                "Mutually ok": int(difference.size),
                f"Mean A-B ({unit})": mean,
                f"MAE ({unit})": mae,
                f"RMSE ({unit})": rmse,
                f"Within {threshold:g} {unit} (%)": within,
                f"Maximum absolute delta ({unit})": maximum,
            }
        )
    return pd.DataFrame(rows)


def _markdown_table(frame: pd.DataFrame, *, float_digits: int | None = None) -> str:
    def render(value: Any) -> str:
        if pd.isna(value):
            return "NaN"
        if isinstance(value, (float, np.floating)) and float_digits is not None:
            return f"{value:.{float_digits}f}"
        return str(value)

    headers = [str(column) for column in frame.columns]
    rows = [[render(value) for value in row] for row in frame.itertuples(index=False, name=None)]
    numeric = [pd.api.types.is_numeric_dtype(frame[column]) for column in frame.columns]
    widths = [
        max(len(headers[index]), *(len(row[index]) for row in rows))
        for index in range(len(headers))
    ]

    def line(values: list[str]) -> str:
        cells = []
        for index, value in enumerate(values):
            cells.append(
                value.rjust(widths[index]) if numeric[index] else value.ljust(widths[index])
            )
        return "| " + " | ".join(cells) + " |"

    separator = [
        "-" * (width - 1) + ":" if is_numeric else ":" + "-" * (width - 1)
        for width, is_numeric in zip(widths, numeric, strict=True)
    ]
    return "\n".join([line(headers), line(separator), *(line(row) for row in rows)])


def _markdown(
    campaign_id: str,
    memberships: pd.DataFrame,
    results: pd.DataFrame,
    targets: list[str],
    *,
    metric_label: str = "WBGT",
    unit: str = "C",
    threshold: float = 1.0,
) -> str:
    scenario_order = memberships["scenario"].drop_duplicates().tolist()
    counts = (
        results.groupby("scenario", sort=False)
        .size()
        .reindex(scenario_order)
        .rename("Rows per cycle")
        .reset_index()
        .rename(columns={"scenario": "Scenario"})
    )
    cycles = int(results["cycle_ordinal"].nunique())
    if cycles > 1:
        counts["Rows per cycle"] //= cycles

    sections = [
        (
            "# Pairwise comparison by decomposition scenario"
            if metric_label == "WBGT"
            else f"# {metric_label} pairwise comparison by decomposition scenario"
        ),
        "",
        f"- Campaign: `{campaign_id}`",
        f"- Cycles: {cycles}",
        f"- Targets: {len(targets)}",
        "",
        "`Scenario` is the decomposition design's `anchor_id`. Signed differences are "
        "Target A minus Target B. Numerical metrics use only rows where both targets "
        "returned `ok`. A canonical row shared by scenarios is included once in each "
        "scenario to which the design assigns it.",
        "",
        "## Scenario coverage",
        "",
        _markdown_table(counts),
    ]
    for scenario_name in scenario_order:
        scenario = results[results["scenario"].eq(scenario_name)]
        table = _pairwise_table(scenario, targets, unit=unit, threshold=threshold)
        sections.extend(
            [
                "",
                f"## {scenario_name}",
                "",
                _markdown_table(table, float_digits=3),
            ]
        )
    return "\n".join(sections) + "\n"


def generate_report(
    campaign_path: Path,
    *,
    metric_label: str = "WBGT",
    unit: str = "C",
    threshold: float = 1.0,
) -> str:
    """Generate the scenario-stratified report for one decomposition campaign."""

    campaign_id, targets = _read_campaign(campaign_path)
    memberships = _read_memberships(campaign_path)
    results = _scenario_results(campaign_path, memberships, targets)
    return _markdown(
        campaign_id,
        memberships,
        results,
        targets,
        metric_label=metric_label,
        unit=unit,
        threshold=threshold,
    )


def main() -> None:
    arguments = _arguments()
    campaign_path = arguments.campaign.resolve(strict=True)
    report = generate_report(campaign_path)
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    arguments.output.write_text(report, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
