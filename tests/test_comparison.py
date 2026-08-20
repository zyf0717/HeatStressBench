from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from itertools import combinations
from pathlib import Path

import pytest

from heatstressbench.app.analysis.results import (
    COMPARISON_RESULT_SCHEMA_ID,
    ResultRow,
    compare_results,
    matched_success_coverage,
    read_results,
)
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.errors import RunError

PAIR_ORDERS = tuple(combinations(reversed(TARGETS), 2))


def _row(
    value: str | None,
    *,
    target_status: str = "ok",
    row_id: str = "wbgt-000001",
) -> ResultRow:
    return ResultRow(
        cycle_ordinal=1,
        row_id=row_id,
        row_ordinal=1,
        wbgt_status=target_status,
        wbgt_c=None if value is None else Decimal(value),
        tg_status=target_status,
        tg_c=None if value is None else Decimal(value),
        tnwb_status=target_status,
        tnwb_c=None if value is None else Decimal(value),
    )


def _compare(
    left: list[ResultRow],
    right: list[ResultRow],
    *,
    left_target_id: str = "heatstress-jl",
    right_target_id: str = "heatstress-r",
):
    return compare_results(
        left,
        right,
        left_target_id=left_target_id,
        right_target_id=right_target_id,
    )


@pytest.mark.parametrize(
    ("left", "right", "signed", "absolute", "relative"),
    [
        ("1", "1", "0", "0", "0"),
        ("3", "1", "2", "2", "1"),
        ("0", "0", "0", "0", "0"),
        ("1", "0", "1", "1", "2"),
        ("0", "1", "-1", "1", "2"),
    ],
)
def test_pairwise_numeric_policy(
    left: str,
    right: str,
    signed: str,
    absolute: str,
    relative: str,
) -> None:
    result = _compare([_row(left)], [_row(right)])[0]
    assert result.status == "comparable"
    assert result.signed_difference_c == Decimal(signed)
    assert result.absolute_difference_c == Decimal(absolute)
    assert result.symmetric_relative_difference == Decimal(relative)


def test_non_ok_and_unmatched_rows_are_explicit() -> None:
    result = _compare([_row(None, target_status="non-finite")], [_row("1")])[0]
    assert result.status == "non-comparable:non-finite:ok"
    unmatched = _compare([_row("1")], [_row("2", row_id="wbgt-000002")])
    assert [row.status for row in unmatched] == [
        "unmatched-heatstress-r",
        "unmatched-heatstress-jl",
    ]
    assert matched_success_coverage(unmatched) == 0


def test_components_use_independent_status_value_pairs() -> None:
    left = _row("30")
    right = ResultRow(
        cycle_ordinal=1,
        row_id="wbgt-000001",
        row_ordinal=1,
        wbgt_status="ok",
        wbgt_c=Decimal("29"),
        tg_status="non-convergent",
        tg_c=None,
        tnwb_status="ok",
        tnwb_c=Decimal("28"),
    )

    wbgt = compare_results(
        [left],
        [right],
        left_target_id="heatstress-jl",
        right_target_id="heatstress-r",
        component="wbgt",
    )[0]
    tg = compare_results(
        [left],
        [right],
        left_target_id="heatstress-jl",
        right_target_id="heatstress-r",
        component="tg",
    )[0]

    assert wbgt.status == "comparable"
    assert wbgt.signed_difference_c == Decimal("1")
    assert tg.status == "non-comparable:ok:non-convergent"


def test_partial_and_all_row_failure_never_gain_success_eligibility() -> None:
    partial = _compare(
        [_row("1"), _row(None, target_status="target-error", row_id="wbgt-000002")],
        [_row("1"), _row("2", row_id="wbgt-000002")],
    )
    assert matched_success_coverage(partial) == Decimal("0.5")
    failed = _compare(
        [_row(None, target_status="target-error")],
        [_row(None, target_status="timeout")],
    )
    assert matched_success_coverage(failed) == 0


@pytest.mark.parametrize(
    ("left_target_id", "right_target_id"),
    PAIR_ORDERS,
)
def test_target_operand_orders(left_target_id: str, right_target_id: str) -> None:
    result = _compare(
        [_row("2")],
        [_row("1")],
        left_target_id=left_target_id,
        right_target_id=right_target_id,
    )[0]
    assert result.signed_difference_c == Decimal("1")


def test_comparison_rejects_ambiguous_target_identity() -> None:
    with pytest.raises(RunError, match="distinct canonical"):
        _compare([_row("1")], [_row("1")], left_target_id="same", right_target_id="same")


def test_result_reader_rejects_nan_and_manifest_drift(tmp_path: Path) -> None:
    content = (
        b"cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c,tg_status,tg_c,"
        b"tnwb_status,tnwb_c\n1,wbgt-000001,1,ok,NaN,ok,30,ok,20\n"
    )
    (tmp_path / "results.csv").write_bytes(content)
    manifest = {
        "result_rows": 1,
        "format_version": 2,
        "results_schema_id": COMPARISON_RESULT_SCHEMA_ID,
        "results_sha256": hashlib.sha256(content).hexdigest(),
    }
    (tmp_path / "result-manifest.json").write_text(json.dumps(manifest) + "\n")
    with pytest.raises(RunError, match="finite"):
        read_results(tmp_path)
    manifest["results_sha256"] = "0" * 64
    (tmp_path / "result-manifest.json").write_text(json.dumps(manifest) + "\n")
    with pytest.raises(RunError, match="digest differs"):
        read_results(tmp_path)
