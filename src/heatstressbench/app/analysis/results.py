"""Strict adapter result transport and two-target comparison primitives."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

from heatstressbench.app.contracts import (
    COMPARISON_RESULT_HEADER,
    COMPARISON_RESULT_SCHEMA_ID,
    DECOMPOSITION_EVIDENCE_HEADER,
    DECOMPOSITION_EVIDENCE_SCHEMA_ID,
)
from heatstressbench.errors import RunError

RESULT_HEADER = COMPARISON_RESULT_HEADER
COMPONENTS = ("wbgt", "tg", "tnwb")
STATUSES = frozenset(
    {
        "ok",
        "unsupported",
        "invalid-input",
        "missing-input",
        "non-convergent",
        "irradiance-closure-mismatch",
        "unbracketed",
        "residual-validation-failed",
        "iteration-limit",
        "target-error",
        "timeout",
        "non-finite",
    }
)
_TARGET_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")


@dataclass(frozen=True, slots=True)
class ResultRow:
    cycle_ordinal: int
    row_id: str
    row_ordinal: int
    wbgt_status: str
    wbgt_c: Decimal | None
    tg_status: str
    tg_c: Decimal | None
    tnwb_status: str
    tnwb_c: Decimal | None

    @property
    def identity(self) -> tuple[int, str]:
        return self.cycle_ordinal, self.row_id

    def component(self, name: str) -> tuple[str, Decimal | None]:
        if name not in COMPONENTS:
            raise ValueError(f"unknown result component: {name}")
        return getattr(self, f"{name}_status"), getattr(self, f"{name}_c")


@dataclass(frozen=True, slots=True)
class ComparisonRow:
    cycle_ordinal: int
    row_id: str
    status: str
    signed_difference_c: Decimal | None
    absolute_difference_c: Decimal | None
    symmetric_relative_difference: Decimal | None


def read_results(bundle: Path, *, evidence: bool = False) -> list[ResultRow]:
    """Read and verify one adapter result bundle without normalizing defects."""

    results_path = bundle / ("evidence.csv" if evidence else "results.csv")
    manifest_path = bundle / "result-manifest.json"
    try:
        content = results_path.read_bytes()
        manifest_content = manifest_path.read_bytes()
    except OSError as error:
        raise RunError(f"result bundle is incomplete: {bundle}") from error
    if b"\r" in content or not content.endswith(b"\n"):
        raise RunError("result CSV must use LF and end with LF")
    try:
        manifest = json.loads(manifest_content)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RunError("result manifest is malformed") from error
    if manifest.get("results_sha256") != hashlib.sha256(content).hexdigest():
        raise RunError("result digest differs")
    if (
        manifest.get("format_version") != 3
        or manifest.get("results_schema_id")
        != (DECOMPOSITION_EVIDENCE_SCHEMA_ID if evidence else COMPARISON_RESULT_SCHEMA_ID)
    ):
        raise RunError("result schema identity differs")
    try:
        reader = csv.reader(io.StringIO(content.decode("utf-8"), newline=""))
        header = next(reader)
    except (UnicodeDecodeError, StopIteration, csv.Error) as error:
        raise RunError("result CSV is malformed") from error
    expected_header = DECOMPOSITION_EVIDENCE_HEADER if evidence else RESULT_HEADER
    if tuple(header) != expected_header:
        raise RunError("result header differs")
    rows: list[ResultRow] = []
    identities: set[tuple[int, str]] = set()
    try:
        for fields in reader:
            if len(fields) != len(expected_header):
                raise RunError("result row width differs")
            fields = fields[: len(RESULT_HEADER)]
            cycle = int(fields[0])
            ordinal = int(fields[2])
            if cycle < 1 or ordinal < 1:
                raise RunError("result identity or status is invalid")
            parsed: list[str | Decimal | None] = []
            for offset in (3, 5, 7):
                status = fields[offset]
                value = None
                if status not in STATUSES:
                    raise RunError("result identity or status is invalid")
                if status == "ok":
                    value = Decimal(fields[offset + 1])
                    if not value.is_finite():
                        raise RunError("ok result must be finite")
                elif fields[offset + 1]:
                    raise RunError("non-ok result must not carry a value")
                parsed.extend((status, value))
            row = ResultRow(cycle, fields[1], ordinal, *parsed)
            if row.identity in identities:
                raise RunError("duplicate result identity")
            identities.add(row.identity)
            rows.append(row)
    except (ValueError, InvalidOperation, csv.Error) as error:
        raise RunError("result field is malformed") from error
    if manifest.get("result_rows") != len(rows):
        raise RunError("result row count differs")
    if rows != sorted(rows, key=lambda row: (row.cycle_ordinal, row.row_ordinal)):
        raise RunError("result rows are reordered")
    return rows


def compare_results(
    left_rows: list[ResultRow],
    right_rows: list[ResultRow],
    *,
    left_target_id: str,
    right_target_id: str,
    component: str = "wbgt",
) -> list[ComparisonRow]:
    """Compare left minus right while retaining explicit target identities."""

    if (
        _TARGET_ID.fullmatch(left_target_id) is None
        or _TARGET_ID.fullmatch(right_target_id) is None
        or left_target_id == right_target_id
    ):
        raise RunError("comparison target IDs must be distinct canonical IDs")
    if component not in COMPONENTS:
        raise RunError(f"comparison component is invalid: {component}")
    left_by_id = {row.identity: row for row in left_rows}
    right_by_id = {row.identity: row for row in right_rows}
    identities = sorted(set(left_by_id) | set(right_by_id))
    output: list[ComparisonRow] = []
    with localcontext() as context:
        context.prec = 50
        for identity in identities:
            left = left_by_id.get(identity)
            right = right_by_id.get(identity)
            if left is None:
                output.append(
                    ComparisonRow(*identity, f"unmatched-{left_target_id}", None, None, None)
                )
                continue
            if right is None:
                output.append(
                    ComparisonRow(*identity, f"unmatched-{right_target_id}", None, None, None)
                )
                continue
            left_status, left_value = left.component(component)
            right_status, right_value = right.component(component)
            if left_status != "ok" or right_status != "ok":
                output.append(
                    ComparisonRow(
                        *identity,
                        f"non-comparable:{left_status}:{right_status}",
                        None,
                        None,
                        None,
                    )
                )
                continue
            assert left_value is not None and right_value is not None
            signed = left_value - right_value
            absolute = abs(signed)
            denominator = abs(left_value) + abs(right_value)
            relative = Decimal(0) if denominator == 0 else Decimal(2) * absolute / denominator
            output.append(ComparisonRow(*identity, "comparable", signed, absolute, relative))
    return output


def matched_success_coverage(rows: list[ComparisonRow]) -> Decimal:
    if not rows:
        raise RunError("comparison has no rows")
    comparable = sum(row.status == "comparable" for row in rows)
    return Decimal(comparable) / Decimal(len(rows))


def summarize_pairwise_results(
    left_rows: list[ResultRow],
    right_rows: list[ResultRow],
    *,
    left_target_id: str,
    right_target_id: str,
    component: str = "wbgt",
) -> dict[str, object]:
    """Summarize one declared component operand order without imposing tolerance."""

    rows = compare_results(
        left_rows,
        right_rows,
        left_target_id=left_target_id,
        right_target_id=right_target_id,
        component=component,
    )
    if not rows:
        raise RunError("numeric comparison has no result rows")
    comparable = [row for row in rows if row.status == "comparable"]
    summary: dict[str, object] = {
        "comparable_rows": len(comparable),
        "matched_success_coverage": str(Decimal(len(comparable)) / Decimal(len(rows))),
        "status_counts": dict(sorted(Counter(row.status for row in rows).items())),
        "total_rows": len(rows),
    }
    if comparable:
        signed = [row.signed_difference_c for row in comparable]
        absolute = [row.absolute_difference_c for row in comparable]
        relative = [row.symmetric_relative_difference for row in comparable]
        assert all(value is not None for value in signed + absolute + relative)
        summary.update(
            {
                "maximum_absolute_difference_c": str(max(absolute)),
                "maximum_symmetric_relative_difference": str(max(relative)),
                "mean_absolute_difference_c": str(sum(absolute, Decimal(0)) / len(absolute)),
                "mean_signed_difference_c": str(sum(signed, Decimal(0)) / len(signed)),
            }
        )
    return summary
