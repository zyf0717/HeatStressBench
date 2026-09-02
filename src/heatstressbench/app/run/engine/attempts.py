"""Execution-attempt state transitions and orphan adoption."""

from __future__ import annotations

from pathlib import Path

from heatstressbench.app.data.sharded import ShardedDatasetAdapter, TargetShard
from heatstressbench.app.results import result_store
from heatstressbench.app.run.common import now
from heatstressbench.app.run.engine.planning import MANIFEST_VERSION
from heatstressbench.errors import RunError
from heatstressbench.framework.execution import remove_tree

INTERRUPTED_ATTEMPT = "run execution interrupted before attempt completion"


def attempt_state(
    previous: dict[str, object] | None,
    adapter: ShardedDatasetAdapter,
    shard: object,
    target: str,
) -> tuple[dict[str, object], dict[str, object]]:
    shard_id = adapter.shard_id(shard)
    attempts = [] if previous is None else previous.get("attempts")
    if not isinstance(attempts, list):
        raise RunError(f"run shard attempt history differs: {shard_id}/{target}")
    started_at = now()
    if attempts:
        prior = attempts[-1]
        if not isinstance(prior, dict):
            raise RunError(f"run shard attempt history differs: {shard_id}/{target}")
        if prior.get("completed_at_utc") is None:
            if (
                previous is None
                or previous.get("status") != "running"
                or prior.get("failure") is not None
                or prior.get("measurement") is not None
            ):
                raise RunError(f"run shard attempt history differs: {shard_id}/{target}")
            prior["completed_at_utc"] = started_at
            prior["failure"] = INTERRUPTED_ATTEMPT
    attempt: dict[str, object] = {
        "completed_at_utc": None,
        "failure": None,
        "measurement": None,
        "ordinal": len(attempts) + 1,
        "started_at_utc": started_at,
    }
    attempts.append(attempt)
    state: dict[str, object] = {
        "attempts": attempts,
        "failure": None,
        "manifest_type": "run-state",
        "manifest_version": MANIFEST_VERSION,
        "projection": None,
        "result": None,
        "shard_id": shard_id,
        "status": "running",
        "target_id": target,
        "verification": None,
    }
    return state, attempt


def adopt_orphan(
    destination: Path,
    state: dict[str, object] | None,
    projected: TargetShard,
    *,
    target: str,
    cycles: int,
    configuration_sha256: str,
    image_id: str,
    result_format: str,
    parquet: object | None,
    components_required: bool,
) -> dict[str, object] | None:
    if not destination.exists() or state is None or state.get("status") != "running":
        return None
    try:
        result = result_store(result_format, parquet=parquet).verify(
            destination,
            workload=projected.path,
            cycles=cycles,
            components_required=components_required,
        )
    except RunError:
        remove_tree(destination)
        return None
    if (
        result.get("target_id") != target
        or result.get("cycles") != cycles
        or result.get("configuration_sha256") != configuration_sha256
        or result.get("image_id") != image_id
        or result.get("workload_sha256") != projected.sha256
    ):
        remove_tree(destination)
        return None
    attempts = state.get("attempts")
    if not isinstance(attempts, list) or not attempts or not isinstance(attempts[-1], dict):
        raise RunError("run orphan attempt history differs")
    attempts[-1]["completed_at_utc"] = now()
    state.update({"failure": None, "result": result, "status": "succeeded"})
    return state
