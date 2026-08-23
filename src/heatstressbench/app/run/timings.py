"""Non-authoritative operational timing events for runs."""

from __future__ import annotations

import threading
from pathlib import Path

from heatstressbench.app.run.common import now
from heatstressbench.framework.records import canonical_json

TIMINGS_FILENAME = "operational-timings.jsonl"
_LOCK = threading.Lock()


def _append(root: Path, event: dict[str, object]) -> None:
    with _LOCK, (root / TIMINGS_FILENAME).open("ab") as stream:
        stream.write(canonical_json(event))


def record(
    root: Path,
    phase: str,
    duration_ns: int,
    *,
    shard_id: str | None = None,
    target_id: str | None = None,
) -> None:
    """Append one canonical event outside authoritative run identity."""

    event: dict[str, object] = {
        "duration_ns": duration_ns,
        "phase": phase,
        "recorded_at_utc": now(),
    }
    if shard_id is not None:
        event["shard_id"] = shard_id
    if target_id is not None:
        event["target_id"] = target_id
    _append(root, event)


def record_many(
    root: Path,
    timings_ns: dict[str, int],
    *,
    shard_id: str | None = None,
    target_id: str | None = None,
) -> None:
    for phase, duration_ns in sorted(timings_ns.items()):
        record(
            root,
            phase.removesuffix("_ns"),
            duration_ns,
            shard_id=shard_id,
            target_id=target_id,
        )


def record_scheduler_summary(
    root: Path,
    *,
    maximum_materializers_configured: int,
    maximum_workers_configured: int,
    max_materializing: int,
    max_executing: int,
    max_prepared_waiting: int,
) -> None:
    _append(
        root,
        {
            "duration_ns": 0,
            "max_executing": max_executing,
            "max_materializing": max_materializing,
            "max_prepared_waiting": max_prepared_waiting,
            "maximum_materializers_configured": maximum_materializers_configured,
            "maximum_workers_configured": maximum_workers_configured,
            "phase": "scheduler_summary",
            "recorded_at_utc": now(),
        },
    )
