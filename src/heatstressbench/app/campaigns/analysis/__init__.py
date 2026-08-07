"""Streaming exploratory analysis for campaign result bundles."""

from __future__ import annotations

import math
import shutil
import tempfile
import uuid
from collections import Counter
from dataclasses import dataclass, field
from itertools import combinations, zip_longest
from pathlib import Path
from typing import Any

from heatstressbench.app.wbgt.comparison import STATUSES, read_results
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
    "factor_main_effects": "factor-main-effects.csv",
    "factor_interactions": "factor-interactions.csv",
    "factor_status_effects": "factor-status-effects.csv",
    "factor_envelopes": "factor-envelopes.csv",
    "effective_inputs": "effective-inputs.csv",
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
    format_version = campaign.get("format_version")
    dataset = campaign.get("dataset")
    normal_decomposition = (
        format_version == 1
        and isinstance(dataset, dict)
        and dataset.get("profile") == "decomposition-sweep"
    )
    if format_version != 2 and not normal_decomposition:
        raise CampaignError("campaign analysis requires format v2 or a decomposition campaign")
    if campaign.get("status") != "succeeded":
        raise CampaignError("campaign analysis requires a successful campaign")
    execution = campaign.get("execution")
    if not isinstance(execution, dict):
        raise CampaignError("campaign execution record is malformed")
    targets = execution.get("target_order")
    if (
        not isinstance(targets, list)
        or len(targets) < 2
        or any(not isinstance(target, str) or not target for target in targets)
        or len(set(targets)) != len(targets)
    ):
        raise CampaignError("campaign analysis dimensions are malformed")
    if format_version == 2:
        scheduler = campaign.get("scheduler")
        shards = execution.get("shard_order")
        if not isinstance(scheduler, dict) or not isinstance(shards, list) or not shards:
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


def _csv_table(campaign: Path, target: str, pa: Any) -> Any:
    directory = campaign / "results" / target
    if not _safe_path(campaign, directory):
        raise CampaignError(f"campaign analysis result path is unsafe: {target}")
    try:
        rows = read_results(directory)
    except Exception as error:
        raise CampaignError(f"campaign analysis result is unavailable: {target}") from error
    return pa.Table.from_pydict(
        {
            "cycle_ordinal": [row.cycle_ordinal for row in rows],
            "row_id": [row.row_id for row in rows],
            "row_ordinal": [row.row_ordinal for row in rows],
            "status": [row.status for row in rows],
            "value_c": [None if row.value_c is None else float(row.value_c) for row in rows],
        }
    )




def _frames(
    root: Path,
    campaign: dict[str, object],
    target_moments: dict[str, _Moments],
    target_statuses: dict[str, Counter[str]],
    target_durations: dict[str, float],
    pair_stats: dict[tuple[str, str], _PairStats],
    pd: Any,
) -> dict[str, Any]:
    from heatstressbench.app.campaigns.analysis.frames import _frames as build

    return build(
        root,
        campaign,
        target_moments,
        target_statuses,
        target_durations,
        pair_stats,
        pd,
    )


def _status_codes(statuses: Any, np: Any) -> tuple[Any, Counter[str]]:
    from heatstressbench.app.campaigns.analysis.frames import _status_codes as encode

    return encode(statuses, np)


def _top_batch_outliers(*args: Any, **kwargs: Any) -> list[dict[str, object]]:
    from heatstressbench.app.campaigns.analysis.frames import _top_batch_outliers as select

    return select(*args, **kwargs)


def _retain_outliers(
    current: list[dict[str, object]], candidates: list[dict[str, object]]
) -> None:
    from heatstressbench.app.campaigns.analysis.frames import _retain_outliers as retain

    retain(current, candidates)


def _markdown(frames: dict[str, Any]) -> str:
    from heatstressbench.app.campaigns.analysis.frames import _markdown as render

    return render(frames)


def _decomposition_frames(
    root: Path,
    campaign: dict[str, object],
    frames: dict[str, Any],
    np: Any,
    pd: Any,
    pq: Any,
) -> None:
    from heatstressbench.app.campaigns.analysis.decomposition import (
        _decomposition_frames as extend,
    )

    extend(root, campaign, frames, np, pd, pq)


def analyze_campaign(root: Path) -> CampaignAnalysis:
    """Stream one successful campaign into all-pairs summary tables."""

    np, pd, arrow = _dependencies()
    pa, pq = arrow
    root = root.absolute()
    campaign = _campaign_record(root)
    root = root.resolve()
    execution = campaign["execution"]
    assert isinstance(execution, dict)
    targets = [str(value) for value in execution["target_order"]]
    sharded = campaign.get("format_version") == 2
    if sharded:
        shards = execution["shard_order"]
        assert isinstance(shards, list)
        units = [
            (record, _shard_location(root, record)[2], _shard_location(root, record)[3])
            for record in shards
        ]
    else:
        units = [(None, "campaign", root / "results")]
    pairs = list(combinations(targets, 2))
    target_moments = {target: _Moments() for target in targets}
    target_statuses = {target: Counter[str]() for target in targets}
    target_durations = {target: 0.0 for target in targets}
    pair_stats = {pair: _PairStats() for pair in pairs}
    status_names = sorted(STATUSES)
    status_count = len(status_names)
    ok_code = status_names.index("ok")

    for shard_index, (record, shard_id, result_root) in enumerate(units):
        if sharded:
            parquets = {
                target: _parquet(root, result_root, target, pa, pq) for target in targets
            }
            iterators = {
                target: parquets[target].iter_batches(
                    batch_size=_BATCH_SIZE, columns=list(_COLUMNS)
                )
                for target in targets
            }
        else:
            tables = {target: _csv_table(root, target, pa) for target in targets}
            iterators = {
                target: iter(tables[target].to_batches(max_chunksize=_BATCH_SIZE))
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
            state: dict[str, object] | None = None
            if sharded:
                assert isinstance(record, dict)
                state_path = (
                    root
                    / "state"
                    / str(record["date"])
                    / f"{int(record['ordinal']):04d}"
                    / f"{target}.json"
                )
                if not _safe_path(root, state_path):
                    raise CampaignError(
                        f"campaign analysis state path is unsafe: {shard_id}/{target}"
                    )
                try:
                    state = read_object(state_path)
                    attempts = state["attempts"]
                except (OSError, RecordError, KeyError) as error:
                    raise CampaignError(
                        f"campaign analysis state is malformed: {shard_id}/{target}"
                    ) from error
            else:
                campaign_targets = campaign.get("targets")
                target_record = (
                    campaign_targets.get(target) if isinstance(campaign_targets, dict) else None
                )
                attempts = target_record.get("attempts") if isinstance(target_record, dict) else None
            if not isinstance(attempts, list):
                raise CampaignError(
                    f"campaign analysis state is malformed: {shard_id}/{target}"
                )
            for attempt_index, attempt in enumerate(attempts):
                if not isinstance(attempt, dict):
                    raise CampaignError(
                        f"campaign analysis state is malformed: {shard_id}/{target}"
                    )
                measurement = attempt.get("measurement")
                if measurement is None:
                    legacy_interruption = (
                        attempt_index < len(attempts) - 1
                        and attempt.get("completed_at_utc") is None
                        and attempt.get("failure") is None
                    )
                    adopted_success = (
                        attempt_index == len(attempts) - 1
                        and isinstance(state, dict)
                        and state.get("status") == "succeeded"
                        and isinstance(state.get("result"), dict)
                        and attempt.get("failure") is None
                    )
                    if (
                        not isinstance(attempt.get("failure"), str)
                        and not legacy_interruption
                        and not adopted_success
                    ):
                        raise CampaignError(
                            f"campaign analysis state is malformed: {shard_id}/{target}"
                        )
                    continue
                duration = measurement.get("duration_ns") if isinstance(measurement, dict) else None
                if (
                    not isinstance(duration, int)
                    or isinstance(duration, bool)
                    or duration < 0
                ):
                    raise CampaignError(
                        f"campaign analysis state is malformed: {shard_id}/{target}"
                    )
                target_durations[target] += duration / 1_000_000_000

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
    _decomposition_frames(root, campaign, frames, np, pd, pq)
    markdown = _markdown(frames)
    return CampaignAnalysis(root, frames, markdown)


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
        for name, frame in analysis.frames.items():
            filename = _FRAME_FILES[name]
            frame.to_csv(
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
