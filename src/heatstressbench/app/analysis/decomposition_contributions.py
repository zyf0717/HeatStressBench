"""Exact Tg and Tnwb contributions to pairwise outdoor WBGT disagreement."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import combinations
from typing import Any

from heatstressbench.app.analysis.results import STATUSES
from heatstressbench.errors import RunError

COMPOSITION_TOLERANCE_C = 1e-3
DESIGN_TIERS = (
    "reference",
    "implementation-boundary",
    "physical-stress",
    "solver-pathology",
)
_TIER_PRECEDENCE = {tier: ordinal for ordinal, tier in enumerate(DESIGN_TIERS)}
CONTRIBUTION_COLUMNS = (
    "target_a",
    "target_b",
    "cycle_ordinal",
    "row_id",
    "design_tier",
    "case_ids",
    "mechanisms",
    "delta_wbgt_c",
    "delta_tg_c",
    "delta_tnwb_c",
    "tg_contribution_c",
    "tnwb_contribution_c",
    "recomposed_delta_c",
    "composition_residual_c",
)
SUMMARY_COLUMNS = (
    "target_a",
    "target_b",
    "design_tier",
    "aggregate_kind",
    "mutually_ok_rows",
    "median_delta_wbgt_c",
    "mean_absolute_delta_wbgt_c",
    "rmse_delta_wbgt_c",
    "maximum_absolute_delta_wbgt_c",
    "mean_absolute_tg_contribution_c",
    "mean_absolute_tnwb_contribution_c",
    "maximum_absolute_composition_residual_c",
)


@dataclass(frozen=True, slots=True)
class ComponentContributionAnalysis:
    """Row-level exact contributions and pair-level descriptive summaries."""

    contributions: Any
    summary: Any


def _dependencies() -> tuple[Any, Any]:
    try:
        import numpy as np
        import pandas as pd
    except ImportError as error:
        raise RunError(
            "component contribution analysis requires the 'analysis' optional dependency"
        ) from error
    return np, pd


def design_row_metadata(design_cases: Any, pd: Any) -> Any:
    required = {"case_id", "row_id", "kind", "tier_a", "tier_b"}
    if not required.issubset(design_cases.columns):
        raise RunError("component contribution design metadata is malformed")
    records: dict[str, dict[str, set[str]]] = {}
    for case in design_cases.fillna("").itertuples(index=False):
        mechanism = str(getattr(case, "mechanism", "unclassified"))
        if case.kind == "boundary":
            tier = "solver-pathology" if mechanism == "solver-domain" else "implementation-boundary"
        elif "implementation-boundary" in {case.tier_a, case.tier_b}:
            tier = "implementation-boundary"
        elif "physical-stress" in {case.tier_a, case.tier_b}:
            tier = "physical-stress"
        else:
            tier = "reference"
        record = records.setdefault(
            str(case.row_id),
            {"tiers": set(), "case_ids": set(), "mechanisms": set()},
        )
        record["tiers"].add(tier)
        record["case_ids"].add(str(case.case_id))
        record["mechanisms"].add(mechanism)
    rows = []
    for row_id, record in sorted(records.items()):
        tier = max(record["tiers"], key=_TIER_PRECEDENCE.__getitem__)
        rows.append(
            {
                "row_id": row_id,
                "design_tier": tier,
                "case_ids": ";".join(sorted(record["case_ids"])),
                "mechanisms": ";".join(sorted(record["mechanisms"])),
            }
        )
    return pd.DataFrame(
        rows, columns=("row_id", "design_tier", "case_ids", "mechanisms")
    ).set_index("row_id", verify_integrity=True)


def analyze_component_contributions(
    component_frames: Mapping[str, Any],
    design_cases: Any,
    *,
    tolerance_c: float = COMPOSITION_TOLERANCE_C,
) -> ComponentContributionAnalysis:
    """Reproduce every mutually-ok pairwise WBGT delta from Tg and Tnwb."""

    np, pd = _dependencies()
    if tolerance_c < 0:
        raise RunError("component composition tolerance must be non-negative")
    metadata = design_row_metadata(design_cases, pd)
    required = {
        "cycle_ordinal",
        "row_id",
        "tg_status",
        "tg_c",
        "tnwb_status",
        "tnwb_c",
        "wbgt_status",
        "wbgt_c",
    }
    indexed: dict[str, Any] = {}
    identity = None
    for target, source in component_frames.items():
        if not required.issubset(source.columns):
            raise RunError(f"component frame columns differ for {target}")
        if source.duplicated(["cycle_ordinal", "row_id"]).any():
            raise RunError(f"component identity is duplicated: {target}")
        frame = source.sort_values(["cycle_ordinal", "row_id"], kind="stable").reset_index(
            drop=True
        )
        for status_column, value_column in (
            ("tg_status", "tg_c"),
            ("tnwb_status", "tnwb_c"),
            ("wbgt_status", "wbgt_c"),
        ):
            if not set(frame[status_column]).issubset(STATUSES):
                raise RunError(f"component contribution status is unknown: {target}")
            values = pd.to_numeric(frame[value_column], errors="coerce")
            ok = frame[status_column].eq("ok")
            non_ok_values = frame.loc[~ok, value_column].replace("", None)
            if (
                not np.isfinite(values[ok].to_numpy(dtype=float)).all()
                or non_ok_values.notna().any()
            ):
                raise RunError(f"component contribution status/value semantics differ: {target}")
            frame[value_column] = values
        current_identity = frame[["cycle_ordinal", "row_id"]]
        if identity is None:
            identity = current_identity
        elif not current_identity.equals(identity):
            raise RunError("component frames are not aligned")
        indexed[target] = frame.set_index(["cycle_ordinal", "row_id"])
    if identity is None or not set(identity["row_id"]).issubset(metadata.index):
        raise RunError("component contribution design coverage differs")

    rows: list[dict[str, object]] = []
    for left, right in combinations(indexed, 2):
        left_frame = indexed[left]
        right_frame = indexed[right]
        mutually_ok = (
            left_frame["wbgt_status"].eq("ok")
            & right_frame["wbgt_status"].eq("ok")
            & left_frame["tg_status"].eq("ok")
            & right_frame["tg_status"].eq("ok")
            & left_frame["tnwb_status"].eq("ok")
            & right_frame["tnwb_status"].eq("ok")
        )
        for cycle, row_id in left_frame.index[mutually_ok]:
            left_row = left_frame.loc[(cycle, row_id)]
            right_row = right_frame.loc[(cycle, row_id)]
            delta_wbgt = float(left_row["wbgt_c"]) - float(right_row["wbgt_c"])
            delta_tg = float(left_row["tg_c"]) - float(right_row["tg_c"])
            delta_tnwb = float(left_row["tnwb_c"]) - float(right_row["tnwb_c"])
            tg_contribution = 0.2 * delta_tg
            tnwb_contribution = 0.7 * delta_tnwb
            recomposed = tg_contribution + tnwb_contribution
            residual = delta_wbgt - recomposed
            if abs(residual) > tolerance_c:
                raise RunError(
                    "pairwise WBGT component identity differs: "
                    f"{left}/{right}/{cycle}/{row_id} residual={residual:.9g} C"
                )
            rows.append(
                {
                    "target_a": left,
                    "target_b": right,
                    "cycle_ordinal": int(cycle),
                    "row_id": str(row_id),
                    "design_tier": str(metadata.loc[str(row_id), "design_tier"]),
                    "case_ids": str(metadata.loc[str(row_id), "case_ids"]),
                    "mechanisms": str(metadata.loc[str(row_id), "mechanisms"]),
                    "delta_wbgt_c": delta_wbgt,
                    "delta_tg_c": delta_tg,
                    "delta_tnwb_c": delta_tnwb,
                    "tg_contribution_c": tg_contribution,
                    "tnwb_contribution_c": tnwb_contribution,
                    "recomposed_delta_c": recomposed,
                    "composition_residual_c": residual,
                }
            )
    contributions = pd.DataFrame(rows, columns=CONTRIBUTION_COLUMNS)
    summary_rows: list[dict[str, object]] = []
    for left, right in combinations(indexed, 2):
        pair = contributions[
            contributions["target_a"].eq(left) & contributions["target_b"].eq(right)
        ]
        for tier in (*DESIGN_TIERS, "all-designed-cases"):
            group = pair if tier == "all-designed-cases" else pair[pair["design_tier"].eq(tier)]
            row: dict[str, object] = {
                "target_a": left,
                "target_b": right,
                "design_tier": tier,
                "aggregate_kind": (
                    "engineering-design aggregate"
                    if tier == "all-designed-cases"
                    else "engineering-design stratum"
                ),
                "mutually_ok_rows": len(group),
                "median_delta_wbgt_c": float("nan"),
                "mean_absolute_delta_wbgt_c": float("nan"),
                "rmse_delta_wbgt_c": float("nan"),
                "maximum_absolute_delta_wbgt_c": float("nan"),
                "mean_absolute_tg_contribution_c": float("nan"),
                "mean_absolute_tnwb_contribution_c": float("nan"),
                "maximum_absolute_composition_residual_c": float("nan"),
            }
            if not group.empty:
                delta = group["delta_wbgt_c"].to_numpy(dtype=float)
                row.update(
                    {
                        "median_delta_wbgt_c": float(np.median(delta)),
                        "mean_absolute_delta_wbgt_c": float(np.abs(delta).mean()),
                        "rmse_delta_wbgt_c": float(np.sqrt(np.mean(delta * delta))),
                        "maximum_absolute_delta_wbgt_c": float(np.abs(delta).max()),
                        "mean_absolute_tg_contribution_c": float(
                            group["tg_contribution_c"].abs().mean()
                        ),
                        "mean_absolute_tnwb_contribution_c": float(
                            group["tnwb_contribution_c"].abs().mean()
                        ),
                        "maximum_absolute_composition_residual_c": float(
                            group["composition_residual_c"].abs().max()
                        ),
                    }
                )
            summary_rows.append(row)
    return ComponentContributionAnalysis(
        contributions, pd.DataFrame(summary_rows, columns=SUMMARY_COLUMNS)
    )
