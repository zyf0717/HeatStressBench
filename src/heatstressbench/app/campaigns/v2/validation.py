"""Bounded validation for provider-neutral format-v2 campaigns."""

from __future__ import annotations

import tempfile
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path

from heatstressbench.app.campaigns import v2 as runtime
from heatstressbench.app.campaigns.common import valid_image
from heatstressbench.app.campaigns.v2 import (
    DEFAULT_VERIFICATION_WORKERS,
    FORMAT_VERSION,
    TARGETS,
    _campaign_shards,
    _current_dataset,
    _initialize_materializer_process,
    _load_campaign,
    _load_state,
    _owned_configuration,
    _projection_record,
    _require_current_source,
    _require_verification_workers,
    _result_path,
    _state_path,
)
from heatstressbench.app.catalog import load
from heatstressbench.app.data.sharded import ShardedDatasetAdapter
from heatstressbench.app.parquet import verify_parquet_result
from heatstressbench.app.targets import check as check_target
from heatstressbench.app.targets import validate_upstream_identity
from heatstressbench.errors import CampaignError
from heatstressbench.framework.execution import remove_tree
from heatstressbench.framework.records import sha256_file


def _validate_attempts(
    state: dict[str, object], adapter: ShardedDatasetAdapter, shard: object, target: str
) -> None:
    shard_id = adapter.shard_id(shard)
    attempts = state.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        raise CampaignError(f"campaign shard attempt history differs: {shard_id}/{target}")
    for ordinal, attempt in enumerate(attempts, 1):
        if not isinstance(attempt, dict):
            raise CampaignError(f"campaign shard attempt history differs: {shard_id}/{target}")
        measurement = attempt.get("measurement")
        legacy_interruption = (
            ordinal < len(attempts)
            and attempt.get("completed_at_utc") is None
            and attempt.get("failure") is None
            and measurement is None
        )
        adopted_success = (
            ordinal == len(attempts)
            and state.get("status") == "succeeded"
            and isinstance(state.get("result"), dict)
            and attempt.get("failure") is None
            and measurement is None
        )
        if (
            set(attempt)
            != {
                "completed_at_utc",
                "failure",
                "measurement",
                "ordinal",
                "started_at_utc",
            }
            or attempt.get("ordinal") != ordinal
            or not isinstance(attempt.get("started_at_utc"), str)
            or (
                not isinstance(attempt.get("completed_at_utc"), str)
                and not legacy_interruption
            )
            or not isinstance(attempt.get("failure"), (str, type(None)))
            or not isinstance(measurement, (dict, type(None)))
            or (
                measurement is None
                and not isinstance(attempt.get("failure"), str)
                and not legacy_interruption
                and not adopted_success
            )
        ):
            raise CampaignError(f"campaign shard attempt history differs: {shard_id}/{target}")
        if isinstance(measurement, dict) and (
            set(measurement) != {"cleanup_returncode", "duration_ns", "returncode", "timed_out"}
            or not isinstance(measurement.get("duration_ns"), int)
            or isinstance(measurement.get("duration_ns"), bool)
            or int(measurement["duration_ns"]) < 0
            or not isinstance(measurement.get("returncode"), int)
            or isinstance(measurement.get("returncode"), bool)
            or not isinstance(measurement.get("timed_out"), bool)
            or not isinstance(measurement.get("cleanup_returncode"), (int, type(None)))
        ):
            raise CampaignError(f"campaign shard measurement differs: {shard_id}/{target}")


@dataclass(frozen=True, slots=True)
class _VerifiedShard:
    expected_files: tuple[Path, ...]
    succeeded: int


def _verify_shard(
    root: Path,
    campaign: dict[str, object],
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shard: object,
) -> _VerifiedShard:
    shard_id = adapter.shard_id(shard)
    temporary = Path(
        tempfile.mkdtemp(prefix=f".{root.name}-verify-{shard_id}-", dir=root.parent)
    )
    expected_files: set[Path] = set()
    succeeded = 0
    targets = campaign["targets"]
    execution = campaign["execution"]
    assert isinstance(targets, dict) and isinstance(execution, dict)
    target_order = execution.get("target_order")
    if not isinstance(target_order, list):
        target_order = list(TARGETS)
    try:
        materialized = adapter.materialize_target_shards(
            dataset, shard, temporary / "workloads"
        )
        if set(materialized.targets) != set(TARGETS):
            raise CampaignError(f"campaign shard materialization differs: {shard_id}")
        for target in target_order:
            state_path = _state_path(root, adapter, shard, target)
            state = _load_state(state_path)
            if state is None:
                raise CampaignError(f"campaign shard state is unavailable: {shard_id}/{target}")
            expected_files.add(state_path)
            if (
                set(state)
                != {
                    "attempts",
                    "failure",
                    "format_version",
                    "projection",
                    "result",
                    "shard_id",
                    "status",
                    "target_id",
                }
                or not isinstance(state.get("projection"), dict)
                or state.get("format_version") != FORMAT_VERSION
                or state.get("shard_id") != shard_id
                or state.get("target_id") != target
                or state.get("status") not in {"failed", "succeeded"}
            ):
                raise CampaignError(f"campaign shard state differs: {shard_id}/{target}")
            _validate_attempts(state, adapter, shard, target)
            attempts = state["attempts"]
            assert isinstance(attempts, list) and isinstance(attempts[-1], dict)
            projected = materialized.targets[target]
            if state.get("projection") != _projection_record(materialized, projected):
                raise CampaignError(f"campaign shard projection differs: {shard_id}/{target}")
            result_path = _result_path(root, adapter, shard, target)
            if state["status"] == "succeeded":
                if state.get("failure") is not None or attempts[-1].get("failure") is not None:
                    raise CampaignError(f"campaign shard failure differs: {shard_id}/{target}")
                result = verify_parquet_result(
                    result_path,
                    workload=projected.path,
                    cycles=int(execution["cycles"]),
                )
                target_record = targets[target]
                assert isinstance(target_record, dict)
                image = target_record["image"]
                configuration = target_record["configuration"]
                assert isinstance(image, dict) and isinstance(configuration, dict)
                if (
                    result != state.get("result")
                    or result.get("target_id") != target
                    or result.get("cycles") != execution["cycles"]
                    or result.get("image_id") != image["resolved_id"]
                    or result.get("configuration_sha256") != configuration["sha256"]
                    or result.get("workload_sha256") != projected.sha256
                ):
                    raise CampaignError(f"campaign shard result differs: {shard_id}/{target}")
                expected_files.update(path for path in result_path.iterdir() if path.is_file())
                succeeded += 1
            elif (
                state.get("result") is not None
                or not isinstance(state.get("failure"), str)
                or attempts[-1].get("failure") != state.get("failure")
                or result_path.exists()
            ):
                raise CampaignError(f"failed campaign shard state differs: {shard_id}/{target}")
        return _VerifiedShard(tuple(sorted(expected_files)), succeeded)
    finally:
        remove_tree(temporary)


def _verify_shard_in_process(
    root: Path, campaign: dict[str, object], shard: object
) -> _VerifiedShard:
    if runtime._PROCESS_ADAPTER is None or runtime._PROCESS_DATASET is None:
        raise CampaignError("verification process is not initialized")
    return runtime._verify_shard(
        root,
        campaign,
        runtime._PROCESS_ADAPTER,
        runtime._PROCESS_DATASET,
        shard,
    )


def _verify_shards(
    root: Path,
    campaign: dict[str, object],
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shards: tuple[object, ...],
    verification_workers: int,
) -> tuple[_VerifiedShard, ...]:
    _require_verification_workers(verification_workers)
    if verification_workers == 1:
        return tuple(
            runtime._verify_shard(root, campaign, adapter, dataset, shard)
            for shard in shards
        )
    process_verification = bool(getattr(adapter, "process_safe_materialization", False))
    executor = (
        ProcessPoolExecutor(
            max_workers=verification_workers,
            initializer=_initialize_materializer_process,
            initargs=(adapter, dataset),
            mp_context=get_context("spawn"),
        )
        if process_verification
        else ThreadPoolExecutor(max_workers=verification_workers)
    )
    futures = [
        (
            executor.submit(_verify_shard_in_process, root, campaign, shard)
            if process_verification
            else executor.submit(runtime._verify_shard, root, campaign, adapter, dataset, shard)
        )
        for shard in shards
    ]
    try:
        results = tuple(future.result() for future in futures)
    except BaseException:
        for future in futures:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)
        return results



def verify(
    root: Path,
    *,
    dataset: Path | None = None,
    verification_workers: int = DEFAULT_VERIFICATION_WORKERS,
) -> dict[str, object]:
    _require_verification_workers(verification_workers)
    root = root.resolve()
    campaign = _load_campaign(root, terminal=True)
    _require_current_source(campaign)
    adapter, verified = _current_dataset(campaign, dataset)
    shards = _campaign_shards(campaign, adapter, verified)
    targets = campaign.get("targets")
    execution = campaign.get("execution")
    target_order = execution.get("target_order") if isinstance(execution, dict) else None
    if (
        not isinstance(targets, dict)
        or not isinstance(target_order, list)
        or set(targets) != set(target_order)
        or not isinstance(execution, dict)
    ):
        raise CampaignError("sharded campaign target identities differ")
    expected_files = {root / "campaign.json"}
    succeeded = 0
    for target in target_order:
        record = targets[target]
        if (
            not isinstance(record, dict)
            or set(record) != {"configuration", "image", "recipe_sha256", "upstream"}
            or not validate_upstream_identity(record.get("upstream"))
            or not valid_image(record.get("image"))
        ):
            raise CampaignError(f"sharded campaign target record differs: {target}")
        configuration = record.get("configuration")
        if not isinstance(configuration, dict):
            raise CampaignError(f"sharded campaign target configuration differs: {target}")
        configuration_path = _owned_configuration(root, record)
        expected_files.add(configuration_path)
        checked = check_target(target)
        recipe = checked.get("recipe")
        configured = recipe.get("configurations") if isinstance(recipe, dict) else None
        expected_configuration = (
            configured.get(adapter.configuration_variant) if isinstance(configured, dict) else None
        )
        _, _, expected_sha256 = load("configurations", str(expected_configuration))
        if (
            configuration.get("id") != expected_configuration
            or configuration.get("path") != f"configurations/{target}.json"
            or configuration.get("sha256") != expected_sha256
            or sha256_file(configuration_path) != expected_sha256
            or record.get("recipe_sha256") != checked.get("recipe_sha256")
            or record.get("upstream") != checked.get("upstream")
        ):
            raise CampaignError(f"sharded campaign configuration digest differs: {target}")
    for result in _verify_shards(
        root, campaign, adapter, verified, shards, verification_workers
    ):
        expected_files.update(result.expected_files)
        succeeded += result.succeeded
    actual_files = {path.resolve() for path in root.rglob("*") if path.is_file()}
    if actual_files != {path.resolve() for path in expected_files} or any(
        path.is_symlink() for path in root.rglob("*")
    ):
        raise CampaignError("sharded campaign inventory differs")
    expected_status = "succeeded" if succeeded == len(shards) * len(target_order) else "failed"
    if campaign["status"] != expected_status:
        raise CampaignError("sharded campaign aggregate status differs")
    return campaign
