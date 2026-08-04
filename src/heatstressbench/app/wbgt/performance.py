"""WBGT result validation injected into the generic performance runner."""

from __future__ import annotations

import csv
import json
import math
from collections import Counter
from pathlib import Path

from heatstressbench.errors import RunError
from heatstressbench.framework.records import sha256_file


def validate_wbgt_performance_output(
    output: Path, target: str, expected_rows: int, cycles: int
) -> dict[str, object]:
    manifest_path = output / "result-manifest.json"
    results_path = output / "results.csv"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    digest = sha256_file(results_path)
    if (
        manifest.get("target_id") != target
        or manifest.get("cycles") != cycles
        or manifest.get("result_rows") != expected_rows
        or manifest.get("results_sha256") != digest
    ):
        raise RunError(f"{target}: result identity differs")
    statuses: Counter[str] = Counter()
    row_count = 0
    with results_path.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            statuses[row["status"]] += 1
            row_count += 1
            if row["status"] == "ok" and not math.isfinite(float(row["value_c"])):
                raise RunError(f"{target}: non-finite successful result")
    if row_count != expected_rows or statuses != {"ok": expected_rows}:
        raise RunError(f"{target}: successful result coverage differs")
    return {
        "manifest_sha256": sha256_file(manifest_path),
        "result_bytes": results_path.stat().st_size,
        "results_sha256": digest,
        "statuses": dict(statuses),
    }
