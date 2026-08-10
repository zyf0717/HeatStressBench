"""Target-aware decomposition frames for campaign analysis."""

from __future__ import annotations

from itertools import combinations
from pathlib import Path
from typing import Any

from heatstressbench.app.campaigns.analysis import _shard_location
from heatstressbench.app.wbgt.comparison import read_results
from heatstressbench.errors import CampaignError
from heatstressbench.framework.records import read_object


def _exposure(target: str, factor: str, policies: dict[str, object]) -> str:
    if factor not in {"pressure_hpa", "direct_fraction"}:
        return "swept"
    target_policy = policies.get(target)
    if not isinstance(target_policy, dict):
        raise CampaignError("decomposition target policy is malformed")
    factor_policy = target_policy.get(factor)
    if not isinstance(factor_policy, dict) or not isinstance(factor_policy.get("policy"), str):
        raise CampaignError("decomposition factor policy is malformed")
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


def _decomposition_frames(
    root: Path,
    campaign: dict[str, object],
    frames: dict[str, Any],
    np: Any,
    pd: Any,
    pq: Any,
) -> None:
    dataset = campaign.get("dataset")
    if not isinstance(dataset, dict) or dataset.get("profile") != "decomposition-sweep":
        return
    try:
        design = read_object(root / "dataset" / "design.json")
        cases = pd.read_csv(root / "dataset" / "design-cases.csv", dtype=str).fillna("")
    except Exception as error:
        raise CampaignError("decomposition campaign design metadata is unavailable") from error
    policies = design.get("target_policies")
    if not isinstance(policies, dict):
        raise CampaignError("decomposition campaign target policies are malformed")
    execution = campaign["execution"]
    assert isinstance(execution, dict)
    targets = [str(value) for value in execution["target_order"]]
    results: dict[str, dict[tuple[int, str], tuple[str, float | None]]] = {
        target: {} for target in targets
    }
    if campaign.get("format_version") == 2:
        shards = execution["shard_order"]
        assert isinstance(shards, list)
        result_roots = [(_shard_location(root, record)[3], True) for record in shards]
    else:
        result_roots = [(root / "results", False)]
    for result_root, parquet in result_roots:
        for target in targets:
            if parquet:
                table = pq.read_table(
                    result_root / target / "results.parquet",
                    columns=["cycle_ordinal", "row_id", "status", "value_c"],
                ).to_pydict()
                rows = zip(
                    table["cycle_ordinal"],
                    table["row_id"],
                    table["status"],
                    table["value_c"],
                    strict=True,
                )
            else:
                rows = (
                    (
                        row.cycle_ordinal,
                        row.row_id,
                        row.status,
                        None if row.value_c is None else float(row.value_c),
                    )
                    for row in read_results(result_root / target)
                )
            for cycle, row_id, status, value in rows:
                identity = (int(cycle), str(row_id))
                if identity in results[target]:
                    raise CampaignError("decomposition result identity is duplicated")
                results[target][identity] = (str(status), None if value is None else float(value))

    main_rows: list[dict[str, object]] = []
    interaction_rows: list[dict[str, object]] = []
    status_rows: list[dict[str, object]] = []
    cycles = int(execution["cycles"])

    def delta(
        left: str, right: str, cycle: int, row_id: str
    ) -> tuple[float | None, str]:
        left_status, left_value = results[left][cycle, row_id]
        right_status, right_value = results[right][cycle, row_id]
        status = f"{left_status}:{right_status}"
        if left_status != "ok" or right_status != "ok":
            return None, status
        assert left_value is not None and right_value is not None
        return left_value - right_value, status

    for left, right in combinations(targets, 2):
        for case in cases.itertuples(index=False):
            if case.kind == "baseline":
                continue
            factor_a_policy = _exposure_class(
                _exposure(left, case.factor_a, policies),
                _exposure(right, case.factor_a, policies),
            )
            for cycle in range(1, cycles + 1):
                current, current_status = delta(left, right, cycle, case.row_id)
                baseline, baseline_status = delta(
                    left, right, cycle, case.baseline_row_id
                )
                common = {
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
                        continue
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
                    _exposure(left, case.factor_b, policies),
                    _exposure(right, case.factor_b, policies),
                )
                single_a = single_b = None
                single_a_status = single_b_status = "structurally-unavailable"
                if case.factor_a_row_id:
                    single_a, single_a_status = delta(
                        left, right, cycle, case.factor_a_row_id
                    )
                if case.factor_b_row_id:
                    single_b, single_b_status = delta(
                        left, right, cycle, case.factor_b_row_id
                    )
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
                    continue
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

    main = pd.DataFrame(main_rows)
    interactions = pd.DataFrame(interaction_rows)
    statuses = pd.DataFrame(status_rows)
    envelope_rows: list[dict[str, object]] = []
    if not main.empty:
        for keys, group in main.groupby(
            ["target_a", "target_b", "anchor_id", "factor_a", "exposure_a"], sort=True
        ):
            effects = group["effect_on_delta_c"].to_numpy(dtype=float)
            envelope_rows.append(
                {
                    "target_a": keys[0],
                    "target_b": keys[1],
                    "anchor_id": keys[2],
                    "factor": keys[3],
                    "exposure": keys[4],
                    "contrast_count": len(effects),
                    "minimum_effect_c": float(effects.min()),
                    "maximum_effect_c": float(effects.max()),
                    "maximum_absolute_effect_c": float(np.abs(effects).max()),
                    "rms_effect_c": float(np.sqrt(np.mean(effects * effects))),
                }
            )
    effective_rows = []
    for target in targets:
        for factor in design["factors"]:
            policy = _exposure(target, factor, policies)
            record = policies.get(target, {}).get(factor, {}) if isinstance(policies.get(target), dict) else {}
            effective_rows.append(
                {
                    "target": target,
                    "factor": factor,
                    "policy": policy,
                    "declared_value": record.get("value", "") if isinstance(record, dict) else "",
                }
            )
    frames.update(
        {
            "factor_main_effects": main,
            "factor_interactions": interactions,
            "factor_status_effects": statuses,
            "factor_envelopes": pd.DataFrame(envelope_rows),
            "effective_inputs": pd.DataFrame(effective_rows),
        }
    )

