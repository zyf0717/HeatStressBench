"""Metric-agnostic target contrast analysis for decomposition designs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from typing import Any

from heatstressbench.app.analysis.pairwise import _shard_location
from heatstressbench.app.analysis.results import STATUSES, read_results
from heatstressbench.errors import RunError
from heatstressbench.framework.records import read_object

_RESULT_COLUMNS = ("cycle_ordinal", "row_id", "status", "value")
_MAIN_COLUMNS = (
    "metric",
    "target_a",
    "target_b",
    "cycle_ordinal",
    "case_id",
    "anchor_id",
    "row_id",
    "factor_a",
    "level_a",
    "tier_a",
    "exposure_a",
    "outcome_scope",
    "mechanism",
    "baseline_delta_c",
    "varied_delta_c",
    "effect_on_delta_c",
)
_INTERACTION_COLUMNS = (
    *_MAIN_COLUMNS[:13],
    "factor_b",
    "level_b",
    "tier_b",
    "exposure_b",
    "baseline_delta_c",
    "single_a_delta_c",
    "single_b_delta_c",
    "joint_delta_c",
    "interaction_c",
)
_STATUS_COLUMNS = (
    *_MAIN_COLUMNS[:13],
    "kind",
    "factor_b",
    "level_b",
    "tier_b",
    "exposure_b",
    "required_statuses",
)
_ENVELOPE_COLUMNS = (
    "metric",
    "target_a",
    "target_b",
    "anchor_id",
    "factor",
    "exposure",
    "outcome_scope",
    "mechanism",
    "contrast_count",
    "minimum_effect_c",
    "maximum_effect_c",
    "maximum_absolute_effect_c",
    "rms_effect_c",
)


@dataclass(frozen=True, slots=True)
class MetricContrastAnalysis:
    """Anchor-conditional pairwise contrasts for one scalar metric."""

    metric: str
    main_effects: Any
    interactions: Any
    status_effects: Any
    factor_envelopes: Any
    effective_inputs: Any


def _dependencies() -> tuple[Any, Any]:
    try:
        import numpy as np
        import pandas as pd
    except ImportError as error:
        raise RunError(
            "decomposition analysis requires the 'analysis' optional dependency"
        ) from error
    return np, pd


def _exposure(target: str, factor: str, policies: Mapping[str, object]) -> str:
    if factor not in {"pressure_hpa", "direct_fraction"}:
        return "swept"
    target_policy = policies.get(target)
    if not isinstance(target_policy, dict):
        raise RunError("decomposition target policy is malformed")
    factor_policy = target_policy.get(factor)
    if not isinstance(factor_policy, dict) or not isinstance(factor_policy.get("policy"), str):
        raise RunError("decomposition factor policy is malformed")
    return str(factor_policy["policy"])


def _exposure_class(left: str, right: str) -> str:
    policies = {left, right}
    if "transformed" in policies:
        return "transformed-comparison"
    if "derived" in policies:
        return "derived-comparison"
    if policies == {"fixed"}:
        return "fixed-comparison"
    if "fixed" in policies:
        return "asymmetric-sweep"
    return "symmetric-sweep"


def _validate_result_frames(
    result_frames: Mapping[str, Any], pd: Any, metric: str
) -> tuple[dict[str, dict[tuple[int, str], tuple[str, float | None]]], list[int]]:
    if len(result_frames) < 2:
        raise RunError("decomposition contrast analysis requires at least two targets")
    aligned: dict[str, dict[tuple[int, str], tuple[str, float | None]]] = {}
    expected_identity = None
    cycles: set[int] = set()
    for target, source in result_frames.items():
        if not isinstance(target, str) or not target:
            raise RunError("decomposition target identity is malformed")
        missing = set(_RESULT_COLUMNS) - set(source.columns)
        if missing:
            raise RunError(
                f"decomposition metric frame is missing columns for {target}: {sorted(missing)}"
            )
        frame = source.loc[:, _RESULT_COLUMNS].copy()
        frame["cycle_ordinal"] = pd.to_numeric(frame["cycle_ordinal"], errors="raise").astype(int)
        frame["row_id"] = frame["row_id"].astype(str)
        if frame.duplicated(["cycle_ordinal", "row_id"]).any():
            raise RunError(f"decomposition metric identity is duplicated: {target}")
        if not set(frame["status"]).issubset(STATUSES):
            raise RunError(f"decomposition metric status is unknown: {target}")
        values = pd.to_numeric(frame["value"], errors="coerce")
        ok = frame["status"].eq("ok")
        if values[ok].isna().any() or values[~ok].notna().any():
            raise RunError(f"decomposition metric status/value semantics differ: {metric}:{target}")
        frame["value"] = values
        frame = frame.sort_values(["cycle_ordinal", "row_id"], kind="stable").reset_index(drop=True)
        identity = frame[["cycle_ordinal", "row_id"]]
        if expected_identity is None:
            expected_identity = identity
        elif not identity.equals(expected_identity):
            raise RunError("decomposition metric frames are not aligned")
        records: dict[tuple[int, str], tuple[str, float | None]] = {}
        for row in frame.itertuples(index=False):
            identity_key = (int(row.cycle_ordinal), str(row.row_id))
            records[identity_key] = (
                str(row.status),
                None if pd.isna(row.value) else float(row.value),
            )
            cycles.add(identity_key[0])
        aligned[target] = records
    return aligned, sorted(cycles)


def analyze_scenario_pairs(
    result_frames: Mapping[str, Any],
    design_cases: Any,
) -> Any:
    """Aggregate pairwise WBGT agreement by decomposition anchor scenario."""

    np, pd = _dependencies()
    frames, cycles = _validate_result_frames(result_frames, pd, "wbgt")
    if not {"anchor_id", "row_id"}.issubset(design_cases.columns):
        raise RunError("decomposition design-case scenario metadata is malformed")
    memberships = design_cases[["anchor_id", "row_id"]].astype(str).drop_duplicates()
    if memberships.empty or any(not value for value in memberships["anchor_id"]):
        raise RunError("decomposition scenario membership is malformed")
    targets = list(frames)
    rows: list[dict[str, object]] = []
    for scenario in memberships["anchor_id"].drop_duplicates():
        row_ids = memberships.loc[memberships["anchor_id"].eq(scenario), "row_id"].tolist()
        identities = [(cycle, row_id) for cycle in cycles for row_id in row_ids]
        for target in targets:
            if any(identity not in frames[target] for identity in identities):
                raise RunError("decomposition scenario and result coverage differ")
        for left, right in combinations(targets, 2):
            differences = []
            for identity in identities:
                left_status, left_value = frames[left][identity]
                right_status, right_value = frames[right][identity]
                if left_status == right_status == "ok":
                    assert left_value is not None and right_value is not None
                    differences.append(left_value - right_value)
            values = np.asarray(differences, dtype=float)
            if values.size:
                absolute = np.abs(values)
                mean = float(values.mean())
                mae = float(absolute.mean())
                rmse = float(np.sqrt(np.mean(values * values)))
                within = float(100.0 * np.mean(absolute <= 1.0))
                maximum = float(absolute.max())
            else:
                mean = mae = rmse = within = maximum = float("nan")
            rows.append(
                {
                    "scenario": scenario,
                    "rows_per_cycle": len(row_ids),
                    "cycles": len(cycles),
                    "target_a": left,
                    "target_b": right,
                    "mutually_ok_rows": int(values.size),
                    "mean_delta_a_minus_b_c": mean,
                    "mean_absolute_delta_c": mae,
                    "rmse_c": rmse,
                    "within_1_0_c_percentage": within,
                    "maximum_absolute_delta_c": maximum,
                }
            )
    return pd.DataFrame(rows)


def analyze_metric_contrasts(
    result_frames: Mapping[str, Any],
    design_cases: Any,
    target_policies: Mapping[str, object],
    *,
    metric: str,
    interaction_scopes: set[str] | frozenset[str] | None = None,
) -> MetricContrastAnalysis:
    """Analyze discrete target contrasts for any aligned scalar metric.

    Main effects are always retained. When ``interaction_scopes`` is supplied,
    only v2 interaction cases whose ``outcome_scope`` is in that set are used.
    """

    np, pd = _dependencies()
    if not isinstance(metric, str) or not metric:
        raise RunError("decomposition metric identity is malformed")
    frames, cycles = _validate_result_frames(result_frames, pd, metric)
    required_case_columns = {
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
    }
    if not required_case_columns.issubset(design_cases.columns):
        raise RunError("decomposition design-case metadata is malformed")

    main_rows: list[dict[str, object]] = []
    interaction_rows: list[dict[str, object]] = []
    status_rows: list[dict[str, object]] = []

    def delta(left: str, right: str, cycle: int, row_id: str) -> tuple[float | None, str]:
        identity = (cycle, row_id)
        if identity not in frames[left] or identity not in frames[right]:
            return None, "missing:missing"
        left_status, left_value = frames[left][identity]
        right_status, right_value = frames[right][identity]
        status = f"{left_status}:{right_status}"
        if left_status != "ok" or right_status != "ok":
            return None, status
        assert left_value is not None and right_value is not None
        return left_value - right_value, status

    targets = list(frames)
    for left, right in combinations(targets, 2):
        for case in design_cases.fillna("").itertuples(index=False):
            if case.kind not in {"main", "interaction"}:
                continue
            if (
                case.kind == "interaction"
                and interaction_scopes is not None
                and hasattr(case, "outcome_scope")
                and case.outcome_scope not in interaction_scopes
            ):
                continue
            factor_a_policy = _exposure_class(
                _exposure(left, case.factor_a, target_policies),
                _exposure(right, case.factor_a, target_policies),
            )
            for cycle in cycles:
                current, current_status = delta(left, right, cycle, case.row_id)
                baseline, baseline_status = delta(left, right, cycle, case.baseline_row_id)
                common = {
                    "metric": metric,
                    "target_a": left,
                    "target_b": right,
                    "cycle_ordinal": cycle,
                    "case_id": case.case_id,
                    "anchor_id": case.anchor_id,
                    "row_id": case.row_id,
                    "factor_a": case.factor_a,
                    "level_a": case.level_a,
                    "tier_a": case.tier_a,
                    "exposure_a": factor_a_policy,
                    "outcome_scope": getattr(case, "outcome_scope", "shared"),
                    "mechanism": getattr(case, "mechanism", "unclassified"),
                }
                if case.kind == "main":
                    if current is None or baseline is None:
                        status_rows.append(
                            {
                                **common,
                                "kind": "main",
                                "factor_b": "",
                                "level_b": "",
                                "required_statuses": (
                                    f"current={current_status};baseline={baseline_status}"
                                ),
                            }
                        )
                    else:
                        main_rows.append(
                            {
                                **common,
                                "baseline_delta_c": baseline,
                                "varied_delta_c": current,
                                "effect_on_delta_c": current - baseline,
                            }
                        )
                    continue

                factor_b_policy = _exposure_class(
                    _exposure(left, case.factor_b, target_policies),
                    _exposure(right, case.factor_b, target_policies),
                )
                single_a = single_b = None
                single_a_status = single_b_status = "structurally-unavailable"
                if case.factor_a_row_id:
                    single_a, single_a_status = delta(left, right, cycle, case.factor_a_row_id)
                if case.factor_b_row_id:
                    single_b, single_b_status = delta(left, right, cycle, case.factor_b_row_id)
                interaction_common = {
                    **common,
                    "factor_b": case.factor_b,
                    "level_b": case.level_b,
                    "tier_b": case.tier_b,
                    "exposure_b": factor_b_policy,
                }
                if any(value is None for value in (current, baseline, single_a, single_b)):
                    status_rows.append(
                        {
                            **interaction_common,
                            "kind": "interaction",
                            "required_statuses": (
                                f"joint={current_status};baseline={baseline_status};"
                                f"single_a={single_a_status};single_b={single_b_status}"
                            ),
                        }
                    )
                else:
                    assert current is not None and baseline is not None
                    assert single_a is not None and single_b is not None
                    interaction_rows.append(
                        {
                            **interaction_common,
                            "baseline_delta_c": baseline,
                            "single_a_delta_c": single_a,
                            "single_b_delta_c": single_b,
                            "joint_delta_c": current,
                            "interaction_c": current - single_a - single_b + baseline,
                        }
                    )

    main = pd.DataFrame(main_rows) if main_rows else pd.DataFrame(columns=_MAIN_COLUMNS)
    interactions = (
        pd.DataFrame(interaction_rows)
        if interaction_rows
        else pd.DataFrame(columns=_INTERACTION_COLUMNS)
    )
    statuses = pd.DataFrame(status_rows) if status_rows else pd.DataFrame(columns=_STATUS_COLUMNS)
    envelope_rows: list[dict[str, object]] = []
    if not main.empty:
        group_columns = [
            "metric",
            "target_a",
            "target_b",
            "anchor_id",
            "factor_a",
            "exposure_a",
            "outcome_scope",
            "mechanism",
        ]
        for keys, group in main.groupby(group_columns, sort=True):
            effects = group["effect_on_delta_c"].to_numpy(dtype=float)
            envelope_rows.append(
                {
                    "metric": keys[0],
                    "target_a": keys[1],
                    "target_b": keys[2],
                    "anchor_id": keys[3],
                    "factor": keys[4],
                    "exposure": keys[5],
                    "outcome_scope": keys[6],
                    "mechanism": keys[7],
                    "contrast_count": len(effects),
                    "minimum_effect_c": float(effects.min()),
                    "maximum_effect_c": float(effects.max()),
                    "maximum_absolute_effect_c": float(np.abs(effects).max()),
                    "rms_effect_c": float(np.sqrt(np.mean(effects * effects))),
                }
            )
    effective_rows = []
    factors = sorted(
        set(design_cases["factor_a"].astype(str)) | set(design_cases["factor_b"].astype(str))
    )
    for target in targets:
        for factor in factors:
            if not factor:
                continue
            policy = _exposure(target, factor, target_policies)
            target_record = target_policies.get(target, {})
            record = target_record.get(factor, {}) if isinstance(target_record, dict) else {}
            effective_rows.append(
                {
                    "target": target,
                    "factor": factor,
                    "policy": policy,
                    "declared_value": record.get("value", "") if isinstance(record, dict) else "",
                }
            )
    return MetricContrastAnalysis(
        metric,
        main,
        interactions,
        statuses,
        (pd.DataFrame(envelope_rows) if envelope_rows else pd.DataFrame(columns=_ENVELOPE_COLUMNS)),
        pd.DataFrame(effective_rows),
    )


def _read_run_metric_frames(
    root: Path,
    run: dict[str, object],
    targets: list[str],
    pd: Any,
    pq: Any,
) -> dict[str, Any]:
    execution = run["execution"]
    assert isinstance(execution, dict)
    shards = execution["shard_order"]
    assert isinstance(shards, list)
    parquet = execution.get("result_format") == "parquet"
    result_roots = [(_shard_location(root, record)[3], parquet) for record in shards]
    records: dict[str, list[dict[str, object]]] = {target: [] for target in targets}
    for result_root, parquet in result_roots:
        for target in targets:
            if parquet:
                table = pq.read_table(
                    result_root / target / "results.parquet",
                    columns=["cycle_ordinal", "row_id", "wbgt_status", "wbgt_c"],
                ).to_pydict()
                rows = zip(
                    table["cycle_ordinal"],
                    table["row_id"],
                    table["wbgt_status"],
                    table["wbgt_c"],
                    strict=True,
                )
            else:
                rows = (
                    (row.cycle_ordinal, row.row_id, row.wbgt_status, row.wbgt_c)
                    for row in read_results(result_root / target, evidence=True)
                )
            records[target].extend(
                {
                    "cycle_ordinal": int(cycle),
                    "row_id": str(row_id),
                    "status": str(status),
                    "value": None if value is None else float(value),
                }
                for cycle, row_id, status, value in rows
            )
    return {target: pd.DataFrame(rows) for target, rows in records.items()}


def _decomposition_frames(
    root: Path,
    run: dict[str, object],
    frames: dict[str, Any],
    np: Any,
    pd: Any,
    pq: Any,
) -> None:
    del np
    dataset = run.get("dataset")
    if not isinstance(dataset, dict) or dataset.get("preset") != "decomposition-sweep":
        return
    try:
        design = read_object(root / "dataset" / "design.json")
        cases = pd.read_csv(root / "dataset" / "design-cases.csv", dtype=str).fillna("")
    except Exception as error:
        raise RunError("decomposition run design metadata is unavailable") from error
    policies = design.get("target_policies")
    if not isinstance(policies, dict):
        raise RunError("decomposition run target policies are malformed")
    execution = run["execution"]
    assert isinstance(execution, dict)
    targets = [str(value) for value in execution["target_order"]]
    metric_frames = _read_run_metric_frames(root, run, targets, pd, pq)
    analysis = analyze_metric_contrasts(
        metric_frames,
        cases,
        policies,
        metric="wbgt",
    )
    frames.update(
        {
            "scenario_pairwise_summary": analyze_scenario_pairs(metric_frames, cases),
            "factor_main_effects": analysis.main_effects.drop(columns=["metric"]),
            "factor_interactions": analysis.interactions.drop(columns=["metric"]),
            "factor_status_effects": analysis.status_effects.drop(
                columns=["metric"], errors="ignore"
            ),
            "factor_envelopes": analysis.factor_envelopes.drop(columns=["metric"]),
            "effective_inputs": analysis.effective_inputs,
        }
    )
