"""Frozen NIOSH RAL/REL applied-consequence analysis."""

from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, localcontext
from functools import cache
from pathlib import Path

from heatstressbench.app.analysis.results import ResultRow
from heatstressbench.errors import RunError

REST_W = Decimal(116)
WORK_RATES_W = {"light": Decimal(233), "moderate": Decimal(349), "heavy": Decimal(465)}
DUTY_FRACTIONS = (Decimal(1), Decimal("0.75"), Decimal("0.5"), Decimal("0.25"))
DUTY_LABELS = {
    Decimal(1): "60-min",
    Decimal("0.75"): "45-min",
    Decimal("0.5"): "30-min",
    Decimal("0.25"): "15-min",
}


@dataclass(frozen=True, slots=True)
class WorkloadIdentity:
    location_id: str
    window_id: str


@dataclass(frozen=True, slots=True)
class ConsequenceRow:
    cycle_ordinal: int
    row_id: str
    target_id: str
    configuration_id: str
    location_id: str
    window_id: str
    acclimatization: str
    work_rate: str
    status: str
    wbgt_c: Decimal | None
    continuous_threshold_c: Decimal
    excess_c: Decimal | None
    duty_category: str
    permitted_work_minutes: int | None


@dataclass(frozen=True, slots=True)
class PairwiseConsequenceSummary:
    left_target_id: str
    right_target_id: str
    total_rows: int
    comparable_rows: int
    unavailable_rows: int
    threshold_flips: int
    threshold_flip_pct: Decimal
    duty_category_changes: int
    duty_category_change_pct: Decimal
    total_weather_hours: int
    comparable_weather_hours: int
    unavailable_weather_hours: int
    weather_hours_with_threshold_flip: int
    weather_hours_with_category_change: int
    work_minute_difference: int
    absolute_work_minute_difference: int
    transitions: dict[str, int]


@cache
def niosh_threshold_c(
    *, acclimatization: str, work_rate_w: Decimal, duty_fraction: Decimal = Decimal(1)
) -> Decimal:
    if acclimatization not in {"unacclimatized", "acclimatized"}:
        raise RunError("acclimatization must be acclimatized or unacclimatized")
    if duty_fraction not in DUTY_FRACTIONS:
        raise RunError("duty fraction is outside the frozen NIOSH grid")
    if work_rate_w <= 0:
        raise RunError("work rate must be positive")
    effective = duty_fraction * work_rate_w + (Decimal(1) - duty_fraction) * REST_W
    with localcontext() as context:
        context.prec = 50
        if acclimatization == "unacclimatized":
            return Decimal("59.9") - Decimal("14.1") * effective.log10()
        return Decimal("56.7") - Decimal("11.5") * effective.log10()


def classify_duty_cycle(
    wbgt_c: Decimal, *, acclimatization: str, work_rate_w: Decimal
) -> tuple[str, int]:
    if not wbgt_c.is_finite():
        raise RunError("WBGT must be finite")
    for fraction in DUTY_FRACTIONS:
        if wbgt_c <= niosh_threshold_c(
            acclimatization=acclimatization,
            work_rate_w=work_rate_w,
            duty_fraction=fraction,
        ):
            return DUTY_LABELS[fraction], int(fraction * 60)
    return "no-listed-duty-cycle", 0


def read_workload_identities(path: Path) -> dict[str, WorkloadIdentity]:
    try:
        with path.open(encoding="ascii", newline="") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames is None or not {
                "row_id",
                "location_id",
                "window_id",
            }.issubset(reader.fieldnames):
                raise RunError("realistic workload identity fields are absent")
            identities = {
                row["row_id"]: WorkloadIdentity(row["location_id"], row["window_id"])
                for row in reader
            }
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise RunError("realistic workload cannot be read") from error
    if not identities:
        raise RunError("realistic workload has no rows")
    return identities


def read_projection_identities(path: Path) -> dict[str, WorkloadIdentity]:
    """Read a target projection-to-source identity map."""

    try:
        with path.open(encoding="ascii", newline="") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames != [
                "projected_row_id",
                "source_row_id",
                "location_id",
                "window_id",
                "interval_start_utc",
            ]:
                raise RunError("realistic projection identity header differs")
            identities = {
                row["projected_row_id"]: WorkloadIdentity(row["location_id"], row["window_id"])
                for row in reader
            }
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise RunError("realistic projection identity map cannot be read") from error
    if not identities:
        raise RunError("realistic projection identity map has no rows")
    return identities


def analyze_consequences(
    results: list[ResultRow],
    identities: dict[str, WorkloadIdentity],
    *,
    target_id: str,
    configuration_id: str,
) -> list[ConsequenceRow]:
    output: list[ConsequenceRow] = []
    for result in results:
        identity = identities.get(result.row_id)
        if identity is None:
            raise RunError(f"result row is absent from realistic workload: {result.row_id}")
        for acclimatization in ("unacclimatized", "acclimatized"):
            for work_rate, watts in WORK_RATES_W.items():
                continuous = niosh_threshold_c(
                    acclimatization=acclimatization,
                    work_rate_w=watts,
                )
                if result.status != "ok":
                    output.append(
                        ConsequenceRow(
                            result.cycle_ordinal,
                            result.row_id,
                            target_id,
                            configuration_id,
                            identity.location_id,
                            identity.window_id,
                            acclimatization,
                            work_rate,
                            "unavailable",
                            None,
                            continuous,
                            None,
                            "unavailable",
                            None,
                        )
                    )
                    continue
                assert result.value_c is not None
                category, minutes = classify_duty_cycle(
                    result.value_c,
                    acclimatization=acclimatization,
                    work_rate_w=watts,
                )
                output.append(
                    ConsequenceRow(
                        result.cycle_ordinal,
                        result.row_id,
                        target_id,
                        configuration_id,
                        identity.location_id,
                        identity.window_id,
                        acclimatization,
                        work_rate,
                        "available",
                        result.value_c,
                        continuous,
                        max(result.value_c - continuous, Decimal(0)),
                        category,
                        minutes,
                    )
                )
    return output


def compare_consequences(
    left: list[ConsequenceRow],
    right: list[ConsequenceRow],
    *,
    left_target_id: str,
    right_target_id: str,
) -> PairwiseConsequenceSummary:
    key = lambda row: (  # noqa: E731
        row.cycle_ordinal,
        row.row_id,
        row.acclimatization,
        row.work_rate,
    )
    left_rows = {key(row): row for row in left}
    right_rows = {key(row): row for row in right}
    all_keys = sorted(set(left_rows) | set(right_rows))
    comparable = 0
    flips = 0
    category_changes = 0
    minute_difference = 0
    absolute_minute_difference = 0
    transitions: Counter[str] = Counter()
    weather: dict[tuple[int, str], dict[str, bool]] = {}
    for identity in all_keys:
        left_row = left_rows.get(identity)
        right_row = right_rows.get(identity)
        if (
            left_row is None
            or right_row is None
            or left_row.status != "available"
            or right_row.status != "available"
        ):
            transitions["unavailable"] += 1
            continue
        comparable += 1
        weather_identity = identity[:2]
        weather_flags = weather.setdefault(
            weather_identity,
            {"category_change": False, "comparable": True, "threshold_flip": False},
        )
        left_exceeds = left_row.excess_c is not None and left_row.excess_c > 0
        right_exceeds = right_row.excess_c is not None and right_row.excess_c > 0
        flips += left_exceeds != right_exceeds
        weather_flags["threshold_flip"] |= left_exceeds != right_exceeds
        assert left_row.permitted_work_minutes is not None
        assert right_row.permitted_work_minutes is not None
        difference = left_row.permitted_work_minutes - right_row.permitted_work_minutes
        minute_difference += difference
        absolute_minute_difference += abs(difference)
        category_changes += left_row.duty_category != right_row.duty_category
        weather_flags["category_change"] |= left_row.duty_category != right_row.duty_category
        transitions[f"{left_row.duty_category}->{right_row.duty_category}"] += 1
    all_weather = {(identity[0], identity[1]) for identity in all_keys}
    comparable_weather = set(weather)
    for identity in all_keys:
        left_row = left_rows.get(identity)
        right_row = right_rows.get(identity)
        if (
            left_row is None
            or right_row is None
            or left_row.status != "available"
            or right_row.status != "available"
        ):
            comparable_weather.discard((identity[0], identity[1]))
    threshold_pct = Decimal(0) if comparable == 0 else Decimal(100 * flips) / comparable
    category_pct = Decimal(0) if comparable == 0 else Decimal(100 * category_changes) / comparable
    return PairwiseConsequenceSummary(
        left_target_id,
        right_target_id,
        len(all_keys),
        comparable,
        len(all_keys) - comparable,
        flips,
        threshold_pct,
        category_changes,
        category_pct,
        len(all_weather),
        len(comparable_weather),
        len(all_weather) - len(comparable_weather),
        sum(weather[identity]["threshold_flip"] for identity in comparable_weather),
        sum(weather[identity]["category_change"] for identity in comparable_weather),
        minute_difference,
        absolute_minute_difference,
        dict(sorted(transitions.items())),
    )


def summarize_consequences(rows: list[ConsequenceRow]) -> list[dict[str, object]]:
    groups: dict[tuple[str, ...], list[ConsequenceRow]] = {}
    for row in rows:
        group = (
            row.target_id,
            row.configuration_id,
            row.location_id,
            row.window_id,
            row.acclimatization,
            row.work_rate,
        )
        groups.setdefault(group, []).append(row)
    summaries: list[dict[str, object]] = []
    for group, members in sorted(groups.items()):
        available = [row for row in members if row.status == "available"]
        summaries.append(
            {
                "acclimatization": group[4],
                "configuration_id": group[1],
                "excess_degree_hours": str(
                    sum((row.excess_c or Decimal(0) for row in available), Decimal(0))
                ),
                "location_id": group[2],
                "permitted_work_minutes": sum(row.permitted_work_minutes or 0 for row in available),
                "sampled_exceedance_hours": sum(
                    row.excess_c is not None and row.excess_c > 0 for row in available
                ),
                "target_id": group[0],
                "target_ok_rows": len(available),
                "total_sampled_rows": len(members),
                "window_id": group[3],
                "work_rate": group[5],
            }
        )
    return summaries
