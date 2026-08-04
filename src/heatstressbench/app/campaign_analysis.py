"""Streaming exploratory analysis for sharded Parquet campaigns."""

from __future__ import annotations

import math
import shutil
import tempfile
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from itertools import combinations, zip_longest
from pathlib import Path
from typing import Any

from heatstressbench.app.wbgt.comparison import STATUSES
from heatstressbench.errors import CampaignError, RecordError
from heatstressbench.framework.records import read_object

_BATCH_SIZE = 100_000
_OUTLIERS_PER_PAIR = 10
_THRESHOLDS = (0.1, 0.5, 1.0, 2.0)
_COLUMNS = ("cycle_ordinal", "row_id", "row_ordinal", "status", "value_c")
_FRAME_FILES = {
    "campaign_summary": "campaign-summary.csv",
    "target_summary": "target-summary.csv",
    "target_status_counts": "target-status-counts.csv",
    "pairwise_summary": "pairwise-summary.csv",
    "pairwise_status_counts": "pairwise-status-counts.csv",
    "pairwise_outliers": "pairwise-outliers.csv",
}


def _dependencies() -> tuple[Any, Any, Any]:
    try:
        import numpy as np
        import pandas as pd
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as error:
        raise CampaignError(
            "campaign analysis requires the 'analysis' optional dependency"
        ) from error
    return np, pd, (pa, pq)


@dataclass(slots=True)
class _Moments:
    count: int = 0
    mean: float = 0.0
    m2: float = 0.0
    minimum: float = math.inf
    maximum: float = -math.inf

    def add(self, values: Any) -> None:
        size = int(values.size)
        if size == 0:
            return
        mean = float(values.mean())
        centered = values - mean
        m2 = float(centered @ centered)
        delta = mean - self.mean
        combined = self.count + size
        self.m2 += m2 + delta * delta * self.count * size / combined
        self.mean += delta * size / combined
        self.count = combined
        self.minimum = min(self.minimum, float(values.min()))
        self.maximum = max(self.maximum, float(values.max()))


@dataclass(slots=True)
class _PairStats:
    total_rows: int = 0
    differences: _Moments = field(default_factory=_Moments)
    absolute_sum: float = 0.0
    squared_sum: float = 0.0
    within: dict[float, int] = field(
        default_factory=lambda: {threshold: 0 for threshold in _THRESHOLDS}
    )
    statuses: Counter[tuple[str, str]] = field(default_factory=Counter)
    outliers: list[dict[str, object]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class CampaignAnalysis:
    """Small tabular outputs derived from a potentially large campaign."""

    campaign: Path
    frames: dict[str, Any]
    markdown: str


def default_analysis_output(campaign: Path) -> Path:
    """Return a derived-artifact location outside the strict campaign inventory."""

    campaign = campaign.resolve()
    base = campaign.parent.parent if campaign.parent.name == "campaigns" else campaign.parent
    return base / "analyses" / campaign.name


def _campaign_record(root: Path) -> dict[str, object]:
    if root.is_symlink() or not root.is_dir():
        raise CampaignError(f"campaign is unavailable or unsafe: {root}")
    campaign_path = root / "campaign.json"
    if not _safe_path(root, campaign_path):
        raise CampaignError("campaign record path is unsafe")
    try:
        campaign = read_object(campaign_path)
    except RecordError as error:
        raise CampaignError("campaign record is unavailable") from error
    if campaign.get("format_version") != 2:
        raise CampaignError("campaign analysis requires a format-v2 campaign")
    if campaign.get("status") != "succeeded":
        raise CampaignError("campaign analysis requires a successful campaign")
    execution = campaign.get("execution")
    scheduler = campaign.get("scheduler")
    if not isinstance(execution, dict) or not isinstance(scheduler, dict):
        raise CampaignError("campaign execution record is malformed")
    targets = execution.get("target_order")
    shards = execution.get("shard_order")
    if (
        not isinstance(targets, list)
        or len(targets) < 2
        or any(not isinstance(target, str) or not target for target in targets)
        or len(set(targets)) != len(targets)
        or not isinstance(shards, list)
        or not shards
    ):
        raise CampaignError("campaign analysis dimensions are malformed")
    return campaign


def _safe_path(root: Path, path: Path) -> bool:
    try:
        relative = path.relative_to(root)
        current = root
        for part in relative.parts:
            current /= part
            if current.is_symlink():
                return False
        return path.resolve(strict=True).is_relative_to(root.resolve(strict=True))
    except (OSError, ValueError):
        return False


def _shard_location(root: Path, record: object) -> tuple[str, int, str, Path]:
    if not isinstance(record, dict):
        raise CampaignError("campaign shard record is malformed")
    partition = record.get("date")
    ordinal = record.get("ordinal")
    shard_id = record.get("id")
    if (
        not isinstance(partition, str)
        or not partition
        or "/" in partition
        or "\\" in partition
        or not isinstance(ordinal, int)
        or isinstance(ordinal, bool)
        or ordinal < 1
        or not isinstance(shard_id, str)
        or not shard_id
    ):
        raise CampaignError("campaign shard location is malformed")
    return partition, ordinal, shard_id, root / "results" / partition / f"{ordinal:04d}"


def _parquet(campaign: Path, root: Path, target: str, pa: Any, pq: Any) -> Any:
    directory = root / target
    path = directory / "results.parquet"
    manifest_path = directory / "result-manifest.json"
    if not all(_safe_path(campaign, candidate) for candidate in (directory, path, manifest_path)):
        raise CampaignError(f"campaign analysis result path is unsafe: {target}")
    try:
        manifest = read_object(manifest_path)
        parquet = pq.ParquetFile(path)
    except Exception as error:
        raise CampaignError(f"campaign analysis result is unavailable: {target}") from error
    expected = pa.schema(
        [
            pa.field("cycle_ordinal", pa.uint32(), nullable=False),
            pa.field("row_id", pa.string(), nullable=False),
            pa.field("row_ordinal", pa.uint32(), nullable=False),
            pa.field("status", pa.string(), nullable=False),
            pa.field("value_c", pa.float64(), nullable=True),
        ]
    )
    if (
        not parquet.schema_arrow.equals(expected)
        or manifest.get("format_version") != 2
        or manifest.get("target_id") != target
        or manifest.get("result_rows") != parquet.metadata.num_rows
    ):
        raise CampaignError(f"campaign analysis result identity differs: {target}")
    return parquet


def _status_codes(statuses: Any, np: Any) -> tuple[Any, Counter[str]]:
    unique, inverse, counts = np.unique(statuses, return_inverse=True, return_counts=True)
    names = [str(value) for value in unique.tolist()]
    if any(name not in STATUSES for name in names):
        raise CampaignError("campaign analysis encountered an unknown result status")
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
        raise CampaignError("campaign timestamps are malformed")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise CampaignError("campaign timestamps are malformed") from error


def _frames(
    root: Path,
    campaign: dict[str, object],
    target_moments: dict[str, _Moments],
    target_statuses: dict[str, Counter[str]],
    target_durations: dict[str, float],
    pair_stats: dict[tuple[str, str], _PairStats],
    pd: Any,
) -> dict[str, Any]:
    execution = campaign["execution"]
    scheduler = campaign["scheduler"]
    assert isinstance(execution, dict) and isinstance(scheduler, dict)
    targets = [str(value) for value in execution["target_order"]]
    shards = execution["shard_order"]
    assert isinstance(shards, list)
    created = _parse_time(campaign.get("created_at_utc"))
    completed = _parse_time(campaign.get("completed_at_utc"))
    candidate_rows = sum(
        int(shard.get("candidate_rows", 0)) for shard in shards if isinstance(shard, dict)
    )
    date_range = execution.get("date_range")
    start = date_range.get("start") if isinstance(date_range, dict) else None
    end = date_range.get("end") if isinstance(date_range, dict) else None
    cycles = execution.get("cycles")
    if not isinstance(cycles, int) or isinstance(cycles, bool) or cycles < 1:
        raise CampaignError("campaign cycles are malformed")
    projected_rows = sum(target_statuses[targets[0]].values()) // cycles
    if projected_rows * cycles != sum(target_statuses[targets[0]].values()):
        raise CampaignError("campaign result cycle coverage differs")
    campaign_summary = pd.DataFrame(
        [
            {
                "campaign_id": campaign.get("id"),
                "campaign_path": str(root),
                "date_from": start,
                "date_to": end,
                "cycles": cycles,
                "shards": len(shards),
                "targets": len(targets),
                "candidate_rows_per_target": candidate_rows,
                "projected_rows_per_target": projected_rows,
                "rejected_rows_per_target": candidate_rows - projected_rows,
                "maximum_rows_per_shard": execution.get("maximum_rows_per_shard"),
                "maximum_workers": scheduler.get("maximum_workers"),
                "wall_seconds": (completed - created).total_seconds(),
                "exploratory": bool(campaign.get("exploratory")),
            }
        ]
    )
    target_rows = []
    status_rows = []
    for target in targets:
        moments = target_moments[target]
        statuses = target_statuses[target]
        total = sum(statuses.values())
        ok = statuses.get("ok", 0)
        target_rows.append(
            {
                "target": target,
                "total_rows": total,
                "ok_rows": ok,
                "non_ok_rows": total - ok,
                "ok_percentage": 100.0 * ok / total,
                "mean_value_c": moments.mean,
                "stddev_value_c": math.sqrt(moments.m2 / moments.count),
                "minimum_value_c": moments.minimum,
                "maximum_value_c": moments.maximum,
                "operational_execution_seconds": target_durations[target],
            }
        )
        for status, count in sorted(statuses.items()):
            status_rows.append(
                {
                    "target": target,
                    "status": status,
                    "count": count,
                    "percentage": 100.0 * count / total,
                }
            )
    pair_rows = []
    pair_status_rows = []
    outlier_rows = []
    for left, right in combinations(targets, 2):
        stats = pair_stats[left, right]
        comparable = stats.differences.count
        row = {
            "target_a": left,
            "target_b": right,
            "total_rows": stats.total_rows,
            "mutually_ok_rows": comparable,
            "matched_success_percentage": 100.0 * comparable / stats.total_rows,
            "mean_delta_a_minus_b_c": stats.differences.mean,
            "mean_absolute_delta_c": stats.absolute_sum / comparable,
            "rmse_c": math.sqrt(stats.squared_sum / comparable),
            "maximum_absolute_delta_c": float(stats.outliers[0]["absolute_delta_c"]),
        }
        for threshold in _THRESHOLDS:
            label = str(threshold).replace(".", "_")
            row[f"within_{label}_c_count"] = stats.within[threshold]
            row[f"within_{label}_c_percentage"] = 100.0 * stats.within[threshold] / comparable
        pair_rows.append(row)
        for (left_status, right_status), count in sorted(stats.statuses.items()):
            pair_status_rows.append(
                {
                    "target_a": left,
                    "target_b": right,
                    "target_a_status": left_status,
                    "target_b_status": right_status,
                    "count": count,
                    "percentage": 100.0 * count / stats.total_rows,
                }
            )
        for rank, outlier in enumerate(stats.outliers, 1):
            outlier_rows.append(
                {
                    "target_a": left,
                    "target_b": right,
                    "rank": rank,
                    **{key: value for key, value in outlier.items() if key != "_order"},
                }
            )
    return {
        "campaign_summary": campaign_summary,
        "target_summary": pd.DataFrame(target_rows),
        "target_status_counts": pd.DataFrame(status_rows),
        "pairwise_summary": pd.DataFrame(pair_rows),
        "pairwise_status_counts": pd.DataFrame(pair_status_rows),
        "pairwise_outliers": pd.DataFrame(outlier_rows),
    }


def _markdown(frames: dict[str, Any]) -> str:
    campaign = frames["campaign_summary"].iloc[0]
    pairwise = frames["pairwise_summary"]
    display_pairs = pairwise[
        [
            "target_a",
            "target_b",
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
            "mutually_ok_rows": "Mutually ok",
            "mean_delta_a_minus_b_c": "Mean A-B (C)",
            "mean_absolute_delta_c": "MAE (C)",
            "rmse_c": "RMSE (C)",
            "within_1_0_c_percentage": "Within 1 C (%)",
            "maximum_absolute_delta_c": "Maximum absolute delta (C)",
        }
    )
    target = frames["target_summary"][
        ["target", "total_rows", "ok_rows", "non_ok_rows", "ok_percentage", "mean_value_c"]
    ].rename(
        columns={
            "target": "Target",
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
            "row_id",
            "target_a_value_c",
            "target_b_value_c",
            "absolute_delta_c",
        ]
    ].rename(
        columns={
            "target_a": "Target A",
            "target_b": "Target B",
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
            "target_a_status",
            "target_b_status",
            "count",
            "percentage",
        ]
    ].rename(
        columns={
            "target_a": "Target A",
            "target_b": "Target B",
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
    return (
        "# Exploratory campaign comparison\n\n"
        "Computational status and numerical agreement are reported separately. "
        "An `ok` status denotes computational completion, not scientific validity.\n\n"
        "## Campaign\n\n"
        f"- Campaign: `{campaign['campaign_id']}`\n"
        f"- Date range: {campaign['date_from']} through {campaign['date_to']}\n"
        f"- Shards: {campaign['shards']}\n"
        f"- Targets: {campaign['targets']}\n"
        f"- Candidate rows per target: {campaign['candidate_rows_per_target']}\n"
        f"- Projected rows per target and cycle: {campaign['projected_rows_per_target']}\n"
        f"- Rejected rows per target and cycle: {campaign['rejected_rows_per_target']}\n"
        f"- Wall time: {campaign['wall_seconds']:.0f} seconds\n\n"
        "Recorded durations are operational metadata, not benchmark evidence.\n\n"
        "## Target outcomes\n\n"
        f"{target.to_markdown(index=False, floatfmt='.3f')}\n\n"
        "## Pairwise comparison\n\n"
        "Signed differences are Target A minus Target B and numerical metrics use only rows "
        "where both targets returned `ok`.\n\n"
        f"{display_pairs.to_markdown(index=False, floatfmt='.3f')}\n\n"
        "## Non-success status overlap\n\n"
        f"{status_section}\n\n"
        "## Largest discrepancy per pair\n\n"
        f"{worst.to_markdown(index=False, floatfmt='.3f')}\n"
    )


def analyze_campaign(root: Path) -> CampaignAnalysis:
    """Stream a successful format-v2 campaign into all-pairs summary tables."""

    np, pd, arrow = _dependencies()
    pa, pq = arrow
    root = root.absolute()
    campaign = _campaign_record(root)
    root = root.resolve()
    execution = campaign["execution"]
    assert isinstance(execution, dict)
    targets = [str(value) for value in execution["target_order"]]
    shards = execution["shard_order"]
    assert isinstance(shards, list)
    pairs = list(combinations(targets, 2))
    target_moments = {target: _Moments() for target in targets}
    target_statuses = {target: Counter[str]() for target in targets}
    target_durations = {target: 0.0 for target in targets}
    pair_stats = {pair: _PairStats() for pair in pairs}
    status_names = sorted(STATUSES)
    status_count = len(status_names)
    ok_code = status_names.index("ok")

    for shard_index, record in enumerate(shards):
        partition, ordinal, shard_id, result_root = _shard_location(root, record)
        del partition, ordinal
        parquets = {target: _parquet(root, result_root, target, pa, pq) for target in targets}
        iterators = {
            target: parquets[target].iter_batches(batch_size=_BATCH_SIZE, columns=list(_COLUMNS))
            for target in targets
        }
        sentinel = object()
        for grouped in zip_longest(*(iterators[target] for target in targets), fillvalue=sentinel):
            if any(batch is sentinel for batch in grouped):
                raise CampaignError(f"campaign analysis target row counts differ: {shard_id}")
            batches = dict(zip(targets, grouped, strict=True))
            reference = batches[targets[0]]
            assert reference is not sentinel
            cycles = reference.column(0).to_numpy(zero_copy_only=False)
            row_ids_arrow = reference.column(1)
            row_ids = row_ids_arrow.to_numpy(zero_copy_only=False)
            ordinals = reference.column(2).to_numpy(zero_copy_only=False)
            values: dict[str, Any] = {}
            codes: dict[str, Any] = {}
            for target in targets:
                batch = batches[target]
                assert batch is not sentinel
                if (
                    batch.num_rows != reference.num_rows
                    or not batch.column(0).equals(reference.column(0))
                    or not batch.column(1).equals(row_ids_arrow)
                    or not batch.column(2).equals(reference.column(2))
                ):
                    raise CampaignError(
                        f"campaign analysis target identities differ: {shard_id}/{target}"
                    )
                status = batch.column(3).to_numpy(zero_copy_only=False)
                value = batch.column(4).to_numpy(zero_copy_only=False)
                code, counts = _status_codes(status, np)
                ok = status == "ok"
                if not np.isfinite(value[ok]).all() or not np.isnan(value[~ok]).all():
                    raise CampaignError(
                        f"campaign analysis result status/value semantics differ: "
                        f"{shard_id}/{target}"
                    )
                target_moments[target].add(value[ok])
                target_statuses[target].update(counts)
                values[target] = value
                codes[target] = code
            for left, right in pairs:
                stats = pair_stats[left, right]
                stats.total_rows += int(reference.num_rows)
                combined = codes[left] * status_count + codes[right]
                overlap = np.bincount(combined, minlength=status_count * status_count)
                for encoded in np.flatnonzero(overlap).tolist():
                    stats.statuses[
                        status_names[encoded // status_count], status_names[encoded % status_count]
                    ] += int(overlap[encoded])
                comparable_mask = (codes[left] == ok_code) & (codes[right] == ok_code)
                comparable_indices = np.flatnonzero(comparable_mask)
                left_values = values[left][comparable_mask]
                right_values = values[right][comparable_mask]
                difference = left_values - right_values
                absolute = np.abs(difference)
                stats.differences.add(difference)
                stats.absolute_sum += float(absolute.sum())
                stats.squared_sum += float(difference @ difference)
                for threshold in _THRESHOLDS:
                    stats.within[threshold] += int((absolute <= threshold).sum())
                _retain_outliers(
                    stats.outliers,
                    _top_batch_outliers(
                        absolute,
                        difference,
                        comparable_indices,
                        cycles,
                        row_ids,
                        ordinals,
                        shard_id=shard_id,
                        shard_index=shard_index,
                        left_values=left_values,
                        right_values=right_values,
                        np=np,
                    ),
                )
        for target in targets:
            state_path = (
                root
                / "state"
                / str(record["date"])
                / f"{int(record['ordinal']):04d}"
                / f"{target}.json"
            )  # type: ignore[index]
            if not _safe_path(root, state_path):
                raise CampaignError(f"campaign analysis state path is unsafe: {shard_id}/{target}")
            try:
                state = read_object(state_path)
                attempts = state["attempts"]
                if not isinstance(attempts, list):
                    raise TypeError
                for attempt in attempts:
                    if not isinstance(attempt, dict):
                        raise TypeError
                    measurement = attempt.get("measurement")
                    if isinstance(measurement, dict):
                        duration = measurement.get("duration_ns")
                        if (
                            not isinstance(duration, int)
                            or isinstance(duration, bool)
                            or duration < 0
                        ):
                            raise TypeError
                        target_durations[target] += duration / 1_000_000_000
            except (OSError, RecordError, KeyError, TypeError) as error:
                raise CampaignError(
                    f"campaign analysis state is malformed: {shard_id}/{target}"
                ) from error

    if any(moment.count == 0 for moment in target_moments.values()) or any(
        stats.differences.count == 0 for stats in pair_stats.values()
    ):
        raise CampaignError("campaign analysis has no mutually successful results")
    frames = _frames(
        root,
        campaign,
        target_moments,
        target_statuses,
        target_durations,
        pair_stats,
        pd,
    )
    return CampaignAnalysis(root, frames, _markdown(frames))


def write_campaign_analysis(
    analysis: CampaignAnalysis, output: Path, *, overwrite: bool = False
) -> dict[str, object]:
    """Atomically persist one derived campaign analysis directory."""

    output = output.absolute()
    campaign = analysis.campaign.resolve()
    if output.is_symlink():
        raise CampaignError(f"campaign analysis output is unsafe: {output}")
    output = output.resolve()
    if output == campaign or output.is_relative_to(campaign) or campaign.is_relative_to(output):
        raise CampaignError("campaign analysis output must be outside the campaign")
    if output.exists() and not output.is_dir():
        raise CampaignError(f"campaign analysis output is unsafe: {output}")
    if output.exists() and not overwrite:
        raise CampaignError(f"campaign analysis output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    backup: Path | None = None
    try:
        for name, filename in _FRAME_FILES.items():
            analysis.frames[name].to_csv(
                temporary / filename,
                index=False,
                lineterminator="\n",
                float_format="%.6f",
            )
        (temporary / "report.md").write_text(analysis.markdown, encoding="utf-8", newline="\n")
        if output.exists():
            backup = output.with_name(f".{output.name}.old-{uuid.uuid4().hex}")
            output.replace(backup)
        temporary.replace(output)
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
        return {
            "campaign": str(campaign),
            "exploratory": True,
            "output": str(output),
            "pairs": len(analysis.frames["pairwise_summary"]),
            "targets": len(analysis.frames["target_summary"]),
        }
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        if backup is not None and backup.exists() and not output.exists():
            backup.replace(output)
        raise
