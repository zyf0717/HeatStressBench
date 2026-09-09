"""Tg/Tnwb mechanism decomposition over target-native component states."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from heatstressbench.app.analysis.decomposition import (
    MetricContrastAnalysis,
    analyze_metric_contrasts,
)
from heatstressbench.app.analysis.decomposition_components import (
    COMPONENT_METRICS,
    PRECOMPONENT_METRICS,
    ComponentMetric,
)
from heatstressbench.app.analysis.decomposition_contributions import (
    ComponentContributionAnalysis,
    design_row_metadata,
)
from heatstressbench.errors import RunError
from heatstressbench.framework.records import read_object

TG_SCOPES = frozenset({"tg", "shared"})
TNWB_SCOPES = frozenset({"tnwb", "shared"})

_PRECOMPONENT_COMPONENT: dict[str, str] = {
    "effective-pressure": "shared",
    "relative-humidity": "shared",
    "air-vapour-pressure": "shared",
    "cosine-solar-zenith": "shared",
    "effective-solar-radiation": "shared",
    "effective-direct-fraction": "tg",
    "effective-wind-speed": "shared",
    "atmospheric-emissivity": "tg",
    "incoming-longwave-flux": "tg",
    "globe-absorbed-shortwave": "tg",
    "wick-absorbed-shortwave": "tnwb",
    "wet-bulb-saturation-vapour-pressure": "tnwb",
    "wet-bulb-pressure-margin": "tnwb",
    "wet-bulb-vapour-pressure-ratio": "tnwb",
}

_MECHANISM_DIAGNOSTICS: dict[tuple[str, str], tuple[str, str]] = {
    ("tg", "solar-geometry"): ("cosine-solar-zenith", "globe-absorbed-shortwave"),
    ("tnwb", "solar-geometry"): ("cosine-solar-zenith", "wick-absorbed-shortwave"),
    ("tg", "radiation-partition"): (
        "effective-direct-fraction",
        "globe-absorbed-shortwave",
    ),
    ("tg", "wind-processing"): ("effective-wind-speed", ""),
    ("tnwb", "wind-processing"): ("effective-wind-speed", ""),
    ("tg", "humidity-vapour-pressure"): (
        "air-vapour-pressure",
        "incoming-longwave-flux",
    ),
    ("tnwb", "humidity-vapour-pressure"): (
        "air-vapour-pressure",
        "wet-bulb-vapour-pressure-ratio",
    ),
    ("tg", "pressure"): ("effective-pressure", ""),
    ("tnwb", "pressure"): ("effective-pressure", "wet-bulb-pressure-margin"),
    ("tg", "shortwave"): (
        "effective-solar-radiation",
        "globe-absorbed-shortwave",
    ),
    ("tnwb", "shortwave"): (
        "effective-solar-radiation",
        "wick-absorbed-shortwave",
    ),
    ("tnwb", "solver-domain"): (
        "wet-bulb-pressure-margin",
        "wet-bulb-vapour-pressure-ratio",
    ),
}
_MECHANISM_SUMMARY_COLUMNS = (
    "target_a",
    "target_b",
    "anchor_id",
    "factor",
    "mechanism",
    "component",
    "contrast_count",
    "effective_state_metric",
    "maximum_absolute_effective_state_contrast",
    "forcing_metric",
    "maximum_absolute_forcing_contrast",
    "maximum_absolute_component_contrast_c",
    "component_wbgt_weight",
    "pair_mean_absolute_weighted_contribution_c",
)
_PATHOLOGY_COLUMNS = (
    "record_type",
    "target",
    "target_a",
    "target_b",
    "cycle_ordinal",
    "row_id",
    "component",
    "status",
    "case_ids",
    "mechanism",
    "design_tier",
    "required_statuses",
)
_PATHOLOGY_BREAKDOWN_COLUMNS = (
    "record_type",
    "target",
    "target_a",
    "target_b",
    "component",
    "status",
    "mechanism",
    "design_tier",
    "unique_source_rows",
    "target_component_pathology_records",
    "pairwise_unavailable_rows",
)


@dataclass(frozen=True, slots=True)
class MechanismAnalysis:
    """Component contrasts, precursor contrasts, traces, and retained pathologies."""

    tg: MetricContrastAnalysis
    tnwb: MetricContrastAnalysis
    precomponents: Mapping[str, MetricContrastAnalysis]
    tg_findings: Any
    tnwb_findings: Any
    mechanism_summary: Any
    status_pathologies: Any
    pathology_summary: Any
    pathology_breakdown: Any


def _dependencies() -> Any:
    try:
        import pandas as pd
    except ImportError as error:
        raise RunError(
            "mechanism decomposition requires the 'analysis' optional dependency"
        ) from error
    return pd


def _result_frames(
    component_frames: Mapping[str, Any], metric: ComponentMetric, pd: Any
) -> dict[str, Any]:
    result = {}
    for target, frame in component_frames.items():
        status = frame[metric.status_column]
        result[target] = pd.DataFrame(
            {
                "cycle_ordinal": frame["cycle_ordinal"],
                "row_id": frame["row_id"],
                "status": status,
                "value": frame[metric.value_column].where(status.eq("ok")),
            }
        )
    return result


def _envelope_value(
    analysis: MetricContrastAnalysis,
    target_a: str,
    target_b: str,
    anchor: str,
    factor: str,
    mechanism: str,
) -> float | None:
    frame = analysis.factor_envelopes
    if frame.empty:
        return None
    rows = frame[
        frame["target_a"].eq(target_a)
        & frame["target_b"].eq(target_b)
        & frame["anchor_id"].eq(anchor)
        & frame["factor"].eq(factor)
        & frame["mechanism"].eq(mechanism)
    ]
    if rows.empty:
        return None
    return float(rows["maximum_absolute_effect_c"].max())


def _mechanism_summary(
    components: Mapping[str, MetricContrastAnalysis],
    precomponents: Mapping[str, MetricContrastAnalysis],
    contributions: ComponentContributionAnalysis,
    pd: Any,
) -> Any:
    contribution_summary = contributions.summary[
        contributions.summary["design_tier"].eq("all-designed-cases")
    ].set_index(["target_a", "target_b"])
    rows: list[dict[str, object]] = []
    for component, analysis in components.items():
        weight = 0.2 if component == "tg" else 0.7
        contribution_column = (
            "mean_absolute_tg_contribution_c"
            if component == "tg"
            else "mean_absolute_tnwb_contribution_c"
        )
        for envelope in analysis.factor_envelopes.itertuples(index=False):
            effective_metric, forcing_metric = _MECHANISM_DIAGNOSTICS.get(
                (component, envelope.mechanism), ("", "")
            )
            pair = (envelope.target_a, envelope.target_b)
            weighted = None
            if pair in contribution_summary.index and contribution_column in contribution_summary:
                value = contribution_summary.loc[pair, contribution_column]
                weighted = None if pd.isna(value) else float(value)
            rows.append(
                {
                    "target_a": envelope.target_a,
                    "target_b": envelope.target_b,
                    "anchor_id": envelope.anchor_id,
                    "factor": envelope.factor,
                    "mechanism": envelope.mechanism,
                    "component": component,
                    "contrast_count": envelope.contrast_count,
                    "effective_state_metric": effective_metric,
                    "maximum_absolute_effective_state_contrast": (
                        _envelope_value(
                            precomponents[effective_metric],
                            envelope.target_a,
                            envelope.target_b,
                            envelope.anchor_id,
                            envelope.factor,
                            envelope.mechanism,
                        )
                        if effective_metric in precomponents
                        else None
                    ),
                    "forcing_metric": forcing_metric,
                    "maximum_absolute_forcing_contrast": (
                        _envelope_value(
                            precomponents[forcing_metric],
                            envelope.target_a,
                            envelope.target_b,
                            envelope.anchor_id,
                            envelope.factor,
                            envelope.mechanism,
                        )
                        if forcing_metric in precomponents
                        else None
                    ),
                    "maximum_absolute_component_contrast_c": (envelope.maximum_absolute_effect_c),
                    "component_wbgt_weight": weight,
                    "pair_mean_absolute_weighted_contribution_c": weighted,
                }
            )
    return pd.DataFrame(rows, columns=_MECHANISM_SUMMARY_COLUMNS)


def _ranked_findings(analysis: MetricContrastAnalysis, pd: Any) -> Any:
    rows: list[dict[str, object]] = []
    definitions = (
        (analysis.main_effects, "main-effect", "effect_on_delta_c", False),
        (analysis.interactions, "interaction", "interaction_c", True),
    )
    for frame, contrast_type, value_column, has_factor_b in definitions:
        if frame.empty:
            continue
        group_columns = [
            "target_a",
            "target_b",
            "mechanism",
            "anchor_id",
            "factor_a",
        ]
        if has_factor_b:
            group_columns.append("factor_b")
        for keys, group in frame.groupby(group_columns, sort=True):
            identity = dict(zip(group_columns, keys, strict=True))
            statuses = analysis.status_effects
            if not statuses.empty:
                mask = statuses["kind"].eq("interaction" if has_factor_b else "main")
                for column, value in identity.items():
                    mask &= statuses[column].eq(value)
                status_count = int(mask.sum())
            else:
                status_count = 0
            values = group[value_column].to_numpy(dtype=float)
            rows.append(
                {
                    **identity,
                    "factor_b": identity.get("factor_b", ""),
                    "contrast_type": contrast_type,
                    "maximum_absolute_effect_c": float(abs(values).max()),
                    "rms_effect_c": float((values.dot(values) / len(values)) ** 0.5),
                    "status_count": status_count,
                }
            )
    if not rows:
        return pd.DataFrame(
            columns=(
                "target_a",
                "target_b",
                "mechanism",
                "anchor_id",
                "factor_a",
                "factor_b",
                "contrast_type",
                "maximum_absolute_effect_c",
                "rms_effect_c",
                "status_count",
            )
        )
    return (
        pd.DataFrame(rows)
        .sort_values(
            [
                "maximum_absolute_effect_c",
                "rms_effect_c",
                "target_a",
                "target_b",
                "mechanism",
                "anchor_id",
                "factor_a",
                "factor_b",
                "contrast_type",
            ],
            ascending=[False, False, True, True, True, True, True, True, True],
            kind="stable",
        )
        .reset_index(drop=True)
    )


def _status_pathologies(
    component_frames: Mapping[str, Any],
    tg: MetricContrastAnalysis,
    tnwb: MetricContrastAnalysis,
    design_cases: Any,
    pd: Any,
) -> tuple[Any, Any, Any]:
    metadata = design_row_metadata(design_cases, pd)
    rows: list[dict[str, object]] = []
    for target, frame in component_frames.items():
        for component, status_column in (
            ("tg", "tg_status"),
            ("tnwb", "tnwb_status"),
        ):
            failed = frame[~frame[status_column].eq("ok")]
            for record in failed.itertuples(index=False):
                design = metadata.loc[str(record.row_id)]
                mechanisms = str(design["mechanisms"]).split(";")
                rows.extend(
                    {
                        "record_type": "target-component",
                        "target": target,
                        "target_a": "",
                        "target_b": "",
                        "cycle_ordinal": int(record.cycle_ordinal),
                        "row_id": str(record.row_id),
                        "component": component,
                        "status": str(getattr(record, status_column)),
                        "case_ids": str(design["case_ids"]),
                        "mechanism": mechanism,
                        "design_tier": str(design["design_tier"]),
                        "required_statuses": "",
                    }
                    for mechanism in mechanisms
                )
        margin = pd.to_numeric(frame["wet_bulb_pressure_margin_hpa"], errors="coerce")
        for record in frame[margin.notna() & margin.le(0)].itertuples(index=False):
            design = metadata.loc[str(record.row_id)]
            rows.append(
                {
                    "record_type": "solver-domain-diagnostic",
                    "target": target,
                    "target_a": "",
                    "target_b": "",
                    "cycle_ordinal": int(record.cycle_ordinal),
                    "row_id": str(record.row_id),
                    "component": "tnwb",
                    "status": "wet-bulb-pressure-pole",
                    "case_ids": str(design["case_ids"]),
                    "mechanism": "solver-domain",
                    "design_tier": str(design["design_tier"]),
                    "required_statuses": "",
                }
            )
    for analysis in (tg, tnwb):
        for record in analysis.status_effects.itertuples(index=False):
            design = metadata.loc[str(record.row_id)]
            rows.append(
                {
                    "record_type": "contrast",
                    "target": "",
                    "target_a": record.target_a,
                    "target_b": record.target_b,
                    "cycle_ordinal": int(record.cycle_ordinal),
                    "row_id": str(record.row_id),
                    "component": analysis.metric,
                    "status": "contrast-unavailable",
                    "case_ids": record.case_id,
                    "mechanism": record.mechanism,
                    "design_tier": str(design["design_tier"]),
                    "required_statuses": record.required_statuses,
                }
            )
    detail = pd.DataFrame(rows, columns=_PATHOLOGY_COLUMNS)
    if detail.empty:
        empty_summary = pd.DataFrame(
            [
                {
                    "unique_source_rows_with_pathology": 0,
                    "target_component_pathology_records": 0,
                    "pairwise_unavailable_rows": 0,
                }
            ]
        )
        return detail, empty_summary, pd.DataFrame(columns=_PATHOLOGY_BREAKDOWN_COLUMNS)
    target_records = detail[detail["record_type"].eq("target-component")]
    pair_records = detail[detail["record_type"].eq("contrast")]
    target_identity = ["target", "component", "cycle_ordinal", "row_id", "status"]
    pair_identity = [
        "target_a",
        "target_b",
        "component",
        "cycle_ordinal",
        "row_id",
    ]
    summary = pd.DataFrame(
        [
            {
                "unique_source_rows_with_pathology": detail["row_id"].nunique(),
                "target_component_pathology_records": len(
                    target_records.drop_duplicates(target_identity)
                ),
                "pairwise_unavailable_rows": len(pair_records.drop_duplicates(pair_identity)),
            }
        ]
    )
    breakdown_rows = []
    group_columns = [
        "record_type",
        "target",
        "target_a",
        "target_b",
        "component",
        "status",
        "mechanism",
        "design_tier",
    ]
    for keys, group in detail.groupby(group_columns, sort=True, dropna=False):
        target_group = group[group["record_type"].eq("target-component")]
        pair_group = group[group["record_type"].eq("contrast")]
        breakdown_rows.append(
            {
                **dict(zip(group_columns, keys, strict=True)),
                "unique_source_rows": group["row_id"].nunique(),
                "target_component_pathology_records": len(
                    target_group.drop_duplicates(target_identity)
                ),
                "pairwise_unavailable_rows": len(pair_group.drop_duplicates(pair_identity)),
            }
        )
    return detail, summary, pd.DataFrame(breakdown_rows, columns=_PATHOLOGY_BREAKDOWN_COLUMNS)


def analyze_mechanisms(
    run_path: Path,
    component_frames: Mapping[str, Any],
    contributions: ComponentContributionAnalysis,
) -> MechanismAnalysis:
    """Analyze Tg, Tnwb, and classified precursor metrics for one run."""

    pd = _dependencies()
    try:
        design = read_object(run_path / "dataset" / "design.json")
        cases = pd.read_csv(run_path / "dataset" / "design-cases.csv", dtype=str).fillna("")
    except Exception as error:
        raise RunError("decomposition design metadata is unavailable") from error
    policies = design.get("target_policies")
    if not isinstance(policies, dict):
        raise RunError("decomposition target policies are malformed")
    tg_metric, tnwb_metric = COMPONENT_METRICS
    tg = analyze_metric_contrasts(
        _result_frames(component_frames, tg_metric, pd),
        cases,
        policies,
        metric="tg",
        interaction_scopes=set(TG_SCOPES),
    )
    tnwb = analyze_metric_contrasts(
        _result_frames(component_frames, tnwb_metric, pd),
        cases,
        policies,
        metric="tnwb",
        interaction_scopes=set(TNWB_SCOPES),
    )
    precomponents: dict[str, MetricContrastAnalysis] = {}
    for metric in PRECOMPONENT_METRICS:
        component = _PRECOMPONENT_COMPONENT[metric.slug]
        scopes = TG_SCOPES if component == "tg" else TNWB_SCOPES if component == "tnwb" else None
        precomponents[metric.slug] = analyze_metric_contrasts(
            _result_frames(component_frames, metric, pd),
            cases,
            policies,
            metric=metric.slug,
            interaction_scopes=None if scopes is None else set(scopes),
        )
    components = {"tg": tg, "tnwb": tnwb}
    pathologies, pathology_summary, pathology_breakdown = _status_pathologies(
        component_frames, tg, tnwb, cases, pd
    )
    return MechanismAnalysis(
        tg,
        tnwb,
        precomponents,
        _ranked_findings(tg, pd),
        _ranked_findings(tnwb, pd),
        _mechanism_summary(components, precomponents, contributions, pd),
        pathologies,
        pathology_summary,
        pathology_breakdown,
    )
