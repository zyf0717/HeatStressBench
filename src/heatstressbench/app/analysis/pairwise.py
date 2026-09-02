"""Streaming all-pairs analysis for verified run result bundles."""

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

from heatstressbench.app.analysis.results import (
    COMPONENTS,
    STATUSES,
    read_results,
)
from heatstressbench.app.contracts import (
    COMPARISON_PARQUET_FLOAT32_SCHEMA_ID,
    COMPARISON_PARQUET_FLOAT64_SCHEMA_ID,
)
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.records import read_object

_BATCH_SIZE = 100_000
_OUTLIERS_PER_PAIR = 10
_THRESHOLDS = (0.1, 0.5, 1.0, 2.0)
_COLUMNS = (
    "cycle_ordinal",
    "row_id",
    "row_ordinal",
    "wbgt_status",
    "wbgt_c",
    "tg_status",
    "tg_c",
    "tnwb_status",
    "tnwb_c",
)
_FRAME_FILES = {
    "run_summary": "run-summary.csv",
    "target_summary": "target-summary.csv",
    "target_status_counts": "target-status-counts.csv",
    "pairwise_summary": "pairwise-summary.csv",
    "pairwise_status_counts": "pairwise-status-counts.csv",
    "pairwise_outliers": "pairwise-outliers.csv",
    "scenario_pairwise_summary": "scenario-pairwise-summary.csv",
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
        raise RunError("run analysis requires the 'analysis' optional dependency") from error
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
class RunAnalysis:
    """Small tabular outputs derived from a potentially large run."""

    run: Path
    frames: dict[str, Any]
    markdown: str


def default_analysis_output(run: Path) -> Path:
    """Return the standard pairwise artifact location inside the run bundle."""

    return run.resolve() / "analysis" / "pairwise"


def _run_record(root: Path) -> tuple[dict[str, object], dict[str, object]]:
    from heatstressbench.app.run.manifests import load_run

    loaded = load_run(
        root,
        require_execution_succeeded=True,
        require_verification_succeeded=True,
    )
    run = loaded.manifest
    state = loaded.state
    verification_state = state["verification"]
    assert isinstance(verification_state, dict)
    run = {
        **run,
        "completed_at_utc": verification_state.get("completed_at_utc"),
        "status": "succeeded",
    }
    execution = run.get("execution")
    if not isinstance(execution, dict):
        raise RunError("run execution record is malformed")
    targets = execution.get("target_order")
    if (
        not isinstance(targets, list)
        or len(targets) < 2
        or any(not isinstance(target, str) or not target for target in targets)
        or len(set(targets)) != len(targets)
    ):
        raise RunError("run analysis dimensions are malformed")
    scheduler = run.get("scheduler")
    shards = execution.get("shard_order")
    if not isinstance(scheduler, dict) or not isinstance(shards, list) or not shards:
        raise RunError("run analysis dimensions are malformed")
    from heatstressbench.app.run.state import iter_units

    return run, dict(iter_units(root))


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
        raise RunError("run shard record is malformed")
    partition = record.get("partition", record.get("date"))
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
        raise RunError("run shard location is malformed")
    return partition, ordinal, shard_id, root / "results" / partition / f"{ordinal:04d}"


def _parquet(run: Path, root: Path, target: str, pa: Any, pq: Any) -> Any:
    directory = root / target
    path = directory / "results.parquet"
    manifest_path = directory / "result-manifest.json"
    if not all(_safe_path(run, candidate) for candidate in (directory, path, manifest_path)):
        raise RunError(f"run analysis result path is unsafe: {target}")
    try:
        manifest = read_object(manifest_path)
        parquet = pq.ParquetFile(path)
    except Exception as error:
        raise RunError(f"run analysis result is unavailable: {target}") from error
    settings = manifest.get("parquet")
    float_type = settings.get("float_type") if isinstance(settings, dict) else None
    floating = {"float32": pa.float32(), "float64": pa.float64()}.get(float_type)
    schema_id = {
        "float32": COMPARISON_PARQUET_FLOAT32_SCHEMA_ID,
        "float64": COMPARISON_PARQUET_FLOAT64_SCHEMA_ID,
    }.get(float_type)
    if floating is None or schema_id is None:
        raise RunError(f"run analysis result identity differs: {target}")
    expected = pa.schema(
        [
            pa.field("cycle_ordinal", pa.uint32(), nullable=False),
            pa.field("row_id", pa.string(), nullable=False),
            pa.field("row_ordinal", pa.uint32(), nullable=False),
            pa.field("wbgt_status", pa.string(), nullable=False),
            pa.field("wbgt_c", floating, nullable=True),
            pa.field("tg_status", pa.string(), nullable=False),
            pa.field("tg_c", floating, nullable=True),
            pa.field("tnwb_status", pa.string(), nullable=False),
            pa.field("tnwb_c", floating, nullable=True),
        ]
    )
    if (
        not parquet.schema_arrow.equals(expected)
        or manifest.get("format_version") != 5
        or manifest.get("results_schema_id") != schema_id
        or manifest.get("target_id") != target
        or manifest.get("result_rows") != parquet.metadata.num_rows
    ):
        raise RunError(f"run analysis result identity differs: {target}")
    return parquet


def _csv_table(run: Path, result_root: Path, target: str, pa: Any, *, evidence: bool) -> Any:
    directory = result_root / target
    if not _safe_path(run, directory):
        raise RunError(f"run analysis result path is unsafe: {target}")
    try:
        rows = read_results(directory, evidence=evidence)
    except Exception as error:
        raise RunError(f"run analysis result is unavailable: {target}") from error
    return pa.Table.from_pydict(
        {
            "cycle_ordinal": [row.cycle_ordinal for row in rows],
            "row_id": [row.row_id for row in rows],
            "row_ordinal": [row.row_ordinal for row in rows],
            **{
                field: [
                    getattr(row, field)
                    if field.endswith("status")
                    else (None if getattr(row, field) is None else float(getattr(row, field)))
                    for row in rows
                ]
                for field in _COLUMNS[3:]
            },
        }
    )


def _frames(
    root: Path,
    run: dict[str, object],
    target_moments: dict[str, _Moments],
    target_statuses: dict[str, Counter[str]],
    target_durations: dict[str, float],
    pair_stats: dict[tuple[str, str], _PairStats],
    pd: Any,
) -> dict[str, Any]:
    from heatstressbench.app.analysis._pairwise_frames import _frames as build

    return build(
        root,
        run,
        target_moments,
        target_statuses,
        target_durations,
        pair_stats,
        pd,
    )


def _status_codes(statuses: Any, np: Any) -> tuple[Any, Counter[str]]:
    from heatstressbench.app.analysis._pairwise_frames import _status_codes as encode

    return encode(statuses, np)


def _top_batch_outliers(*args: Any, **kwargs: Any) -> list[dict[str, object]]:
    from heatstressbench.app.analysis._pairwise_frames import _top_batch_outliers as select

    return select(*args, **kwargs)


def _retain_outliers(current: list[dict[str, object]], candidates: list[dict[str, object]]) -> None:
    from heatstressbench.app.analysis._pairwise_frames import _retain_outliers as retain

    retain(current, candidates)


def _markdown(frames: dict[str, Any]) -> str:
    from heatstressbench.app.analysis._pairwise_frames import _markdown as render

    return render(frames)


def _decomposition_frames(
    root: Path,
    run: dict[str, object],
    frames: dict[str, Any],
    np: Any,
    pd: Any,
    pq: Any,
) -> None:
    from heatstressbench.app.analysis.decomposition import (
        _decomposition_frames as extend,
    )

    extend(root, run, frames, np, pd, pq)


def analyze_run(root: Path) -> RunAnalysis:
    """Stream one successfully verified run into all-pairs summary tables."""

    np, pd, arrow = _dependencies()
    pa, pq = arrow
    root = root.absolute()
    run, run_state = _run_record(root)
    root = root.resolve()
    execution = run["execution"]
    assert isinstance(execution, dict)
    targets = [str(value) for value in execution["target_order"]]
    result_format = execution.get("result_format")
    if result_format not in {"csv", "parquet"}:
        raise RunError("run result format is unsupported")
    shards = execution["shard_order"]
    assert isinstance(shards, list)
    units = [
        (record, _shard_location(root, record)[2], _shard_location(root, record)[3])
        for record in shards
    ]
    pairs = list(combinations(targets, 2))
    target_moments = {
        (target, component): _Moments() for target in targets for component in COMPONENTS
    }
    target_statuses = {
        (target, component): Counter[str]() for target in targets for component in COMPONENTS
    }
    target_durations = {target: 0.0 for target in targets}
    pair_stats = {
        (left, right, component): _PairStats() for left, right in pairs for component in COMPONENTS
    }
    status_names = sorted(STATUSES)
    status_count = len(status_names)
    ok_code = status_names.index("ok")

    for shard_index, (record, shard_id, result_root) in enumerate(units):
        if result_format == "parquet":
            parquets = {target: _parquet(root, result_root, target, pa, pq) for target in targets}
            iterators = {
                target: parquets[target].iter_batches(
                    batch_size=_BATCH_SIZE, columns=list(_COLUMNS)
                )
                for target in targets
            }
        else:
            tables = {
                target: _csv_table(
                    root,
                    result_root,
                    target,
                    pa,
                    evidence=run.get("purpose") == "decomposition",
                )
                for target in targets
            }
            iterators = {
                target: iter(tables[target].to_batches(max_chunksize=_BATCH_SIZE))
                for target in targets
            }
        sentinel = object()
        for grouped in zip_longest(*(iterators[target] for target in targets), fillvalue=sentinel):
            if any(batch is sentinel for batch in grouped):
                raise RunError(f"run analysis target row counts differ: {shard_id}")
            batches = dict(zip(targets, grouped, strict=True))
            reference = batches[targets[0]]
            assert reference is not sentinel
            cycles = reference.column(0).to_numpy(zero_copy_only=False)
            row_ids_arrow = reference.column(1)
            row_ids = row_ids_arrow.to_numpy(zero_copy_only=False)
            ordinals = reference.column(2).to_numpy(zero_copy_only=False)
            values: dict[tuple[str, str], Any] = {}
            codes: dict[tuple[str, str], Any] = {}
            for target in targets:
                batch = batches[target]
                assert batch is not sentinel
                if (
                    batch.num_rows != reference.num_rows
                    or not batch.column(0).equals(reference.column(0))
                    or not batch.column(1).equals(row_ids_arrow)
                    or not batch.column(2).equals(reference.column(2))
                ):
                    raise RunError(f"run analysis target identities differ: {shard_id}/{target}")
                for component_index, component in enumerate(COMPONENTS):
                    status = batch.column(3 + component_index * 2).to_numpy(zero_copy_only=False)
                    value = (
                        batch.column(4 + component_index * 2)
                        .to_numpy(zero_copy_only=False)
                        .astype(np.float64, copy=False)
                    )
                    code, counts = _status_codes(status, np)
                    ok = status == "ok"
                    if not np.isfinite(value[ok]).all() or not np.isnan(value[~ok]).all():
                        raise RunError(
                            "run analysis result status/value semantics differ: "
                            f"{shard_id}/{target}/{component}"
                        )
                    target_moments[target, component].add(value[ok])
                    target_statuses[target, component].update(counts)
                    values[target, component] = value
                    codes[target, component] = code
            for left, right in pairs:
                for component in COMPONENTS:
                    stats = pair_stats[left, right, component]
                    stats.total_rows += int(reference.num_rows)
                    combined = codes[left, component] * status_count + codes[right, component]
                    overlap = np.bincount(combined, minlength=status_count * status_count)
                    for encoded in np.flatnonzero(overlap).tolist():
                        stats.statuses[
                            status_names[encoded // status_count],
                            status_names[encoded % status_count],
                        ] += int(overlap[encoded])
                    comparable_mask = (codes[left, component] == ok_code) & (
                        codes[right, component] == ok_code
                    )
                    comparable_indices = np.flatnonzero(comparable_mask)
                    left_values = values[left, component][comparable_mask]
                    right_values = values[right, component][comparable_mask]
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
            assert isinstance(record, dict)
            try:
                state = run_state[f"{shard_id}::{target}"]
                attempts = state["attempts"]
            except (OSError, RecordError, KeyError) as error:
                raise RunError(f"run analysis state is malformed: {shard_id}/{target}") from error
            if not isinstance(attempts, list):
                raise RunError(f"run analysis state is malformed: {shard_id}/{target}")
            for attempt_index, attempt in enumerate(attempts):
                if not isinstance(attempt, dict):
                    raise RunError(f"run analysis state is malformed: {shard_id}/{target}")
                measurement = attempt.get("measurement")
                if measurement is None:
                    adopted_success = (
                        attempt_index == len(attempts) - 1
                        and isinstance(state, dict)
                        and state.get("status") == "succeeded"
                        and isinstance(state.get("result"), dict)
                        and attempt.get("failure") is None
                    )
                    if not isinstance(attempt.get("failure"), str) and not adopted_success:
                        raise RunError(f"run analysis state is malformed: {shard_id}/{target}")
                    continue
                duration = measurement.get("duration_ns") if isinstance(measurement, dict) else None
                if not isinstance(duration, int) or isinstance(duration, bool) or duration < 0:
                    raise RunError(f"run analysis state is malformed: {shard_id}/{target}")
                target_durations[target] += duration / 1_000_000_000

    if any(moment.count == 0 for moment in target_moments.values()) or any(
        stats.differences.count == 0 for stats in pair_stats.values()
    ):
        raise RunError("run analysis has no mutually successful results")
    frames = _frames(
        root,
        run,
        target_moments,
        target_statuses,
        target_durations,
        pair_stats,
        pd,
    )
    _decomposition_frames(root, run, frames, np, pd, pq)
    markdown = _markdown(frames)
    return RunAnalysis(root, frames, markdown)


def write_pairwise_analysis(
    analysis: RunAnalysis, output: Path, *, overwrite: bool = False
) -> dict[str, object]:
    """Atomically persist one derived run analysis directory."""

    output = output.absolute()
    run = analysis.run.resolve()
    if output.is_symlink():
        raise RunError(f"run analysis output is unsafe: {output}")
    output = output.resolve()
    analysis_root = run / "analysis"
    if not output.is_relative_to(analysis_root) or output == analysis_root:
        raise RunError("pairwise output must be below RUN/analysis")
    if output.exists() and not output.is_dir():
        raise RunError(f"run analysis output is unsafe: {output}")
    if output.exists() and not overwrite:
        raise RunError(f"run analysis output already exists: {output}")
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
            "run": str(run),
            "output": str(output),
            "pairs": len(analysis.frames["pairwise_summary"]),
            "targets": len(analysis.frames["target_summary"]),
        }
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        if backup is not None and backup.exists() and not output.exists():
            backup.replace(output)
        raise
