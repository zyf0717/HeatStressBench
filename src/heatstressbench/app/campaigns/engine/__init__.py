"""Provider-neutral campaign execution engine."""

from __future__ import annotations

import shutil  # noqa: F401 -- compatibility seam for execution tests
import tempfile  # noqa: F401 -- compatibility seam for execution tests
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from heatstressbench.app.campaigns.common import (
    now as _now,
)
from heatstressbench.app.campaigns.common import (
    valid_image,
)
from heatstressbench.app.campaigns.common import (
    write_manifest as _write,
)
from heatstressbench.app.catalog import load
from heatstressbench.app.data.sharded import (
    MaterializedShard,
    ShardedDatasetAdapter,
    TargetShard,
    adapter_for_manifest,
    adapter_for_schema,
)
from heatstressbench.app.provenance import (
    resolve_source_identity as resolve_source_identity,
)
from heatstressbench.app.provenance import validate_source_identity
from heatstressbench.app.results import result_store
from heatstressbench.app.targets import check as check_target
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.errors import CampaignError, ExecutionError, RecordError
from heatstressbench.framework.execution import (
    inspect_image,
    remove_tree,
    run_process,  # noqa: F401 -- monkeypatch seam
)
from heatstressbench.framework.records import canonical_json, read_object, safe_relative

MANIFEST_VERSION = 1
DEFAULT_MAXIMUM_ROWS_PER_SHARD = 1_055_544
DEFAULT_MAXIMUM_WORKERS = 1
DEFAULT_MAXIMUM_MATERIALIZERS = 1
DEFAULT_VERIFICATION_WORKERS = 1
_INTERRUPTED_ATTEMPT = "campaign execution interrupted before attempt completion"


def _require_verification_workers(value: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise CampaignError("campaign verification workers must be positive")


def _date_range(start: date | None, end: date | None) -> dict[str, str] | None:
    if start is None and end is None:
        return None
    if (
        not isinstance(start, date)
        or isinstance(start, datetime)
        or not isinstance(end, date)
        or isinstance(end, datetime)
        or start > end
    ):
        raise CampaignError("campaign date range must have ordered start and end dates")
    return {"end": end.isoformat(), "start": start.isoformat()}


def _select_dataset(adapter: ShardedDatasetAdapter, dataset: object, value: object) -> object:
    if value is None:
        return dataset
    if not isinstance(value, dict) or not {"end", "start"} <= set(value):
        raise CampaignError("sharded campaign date range differs")
    try:
        start = date.fromisoformat(str(value["start"]))
        end = date.fromisoformat(str(value["end"]))
    except ValueError as error:
        raise CampaignError("sharded campaign date range differs") from error
    if value != {"end": end.isoformat(), "start": start.isoformat()} or start > end:
        raise CampaignError("sharded campaign date range differs")
    try:
        return adapter.select_dataset(dataset, start, end)
    except AttributeError as error:
        raise CampaignError("sharded dataset does not support date selection") from error


def _state_path(root: Path, adapter: ShardedDatasetAdapter, shard: object, target: str) -> Path:
    try:
        partition = safe_relative(adapter.shard_partition(shard))
    except RecordError as error:
        raise CampaignError("campaign shard partition is unsafe") from error
    return root / "state" / partition / f"{adapter.shard_ordinal(shard):04d}" / f"{target}.json"


def _result_path(root: Path, adapter: ShardedDatasetAdapter, shard: object, target: str) -> Path:
    try:
        partition = safe_relative(adapter.shard_partition(shard))
    except RecordError as error:
        raise CampaignError("campaign shard partition is unsafe") from error
    return root / "results" / partition / f"{adapter.shard_ordinal(shard):04d}" / target


def _load_state(path: Path) -> dict[str, object] | None:
    if not path.exists():
        return None
    try:
        state = read_object(path)
    except RecordError as error:
        raise CampaignError(f"campaign shard state is malformed: {path}") from error
    if canonical_json(state) != path.read_bytes():
        raise CampaignError(f"campaign shard state is not canonical JSON: {path}")
    return state


def _execution_shards(
    adapter: ShardedDatasetAdapter, dataset: object, maximum_rows: object
) -> tuple[object, ...]:
    if not isinstance(maximum_rows, int) or isinstance(maximum_rows, bool) or maximum_rows < 1:
        raise CampaignError("maximum rows per shard must be positive")
    shards = adapter.execution_shards(dataset, maximum_rows)
    if not shards:
        raise CampaignError("sharded dataset produced no execution shards")
    identities: set[str] = set()
    locations: set[tuple[str, int]] = set()
    for shard in shards:
        shard_id = adapter.shard_id(shard)
        partition = adapter.shard_partition(shard)
        ordinal = adapter.shard_ordinal(shard)
        record = adapter.shard_record(shard)
        candidate_rows = record.get("candidate_rows")
        try:
            safe_relative(partition)
        except RecordError as error:
            raise CampaignError("campaign shard partition is unsafe") from error
        if (
            not shard_id
            or record.get("id") != shard_id
            or not isinstance(ordinal, int)
            or isinstance(ordinal, bool)
            or ordinal < 1
            or record.get("ordinal") != ordinal
            or not isinstance(candidate_rows, int)
            or isinstance(candidate_rows, bool)
            or candidate_rows < 1
            or (getattr(adapter, "enforce_maximum_rows", True) and candidate_rows > maximum_rows)
            or shard_id in identities
            or (partition, ordinal) in locations
        ):
            raise CampaignError("sharded dataset execution plan differs")
        identities.add(shard_id)
        locations.add((partition, ordinal))
    return shards


def _configured_targets(
    images: dict[str, dict[str, object]],
    configuration_variant: str,
    target_order: tuple[str, ...],
) -> tuple[dict[str, dict[str, object]], dict[str, Path]]:
    if set(images) != set(target_order) or any(not valid_image(image) for image in images.values()):
        raise CampaignError("campaign image identities differ")
    records: dict[str, dict[str, object]] = {}
    paths: dict[str, Path] = {}
    for target in target_order:
        checked = check_target(target)
        recipe = checked.get("recipe")
        configured = recipe.get("configurations") if isinstance(recipe, dict) else None
        reference = configured.get(configuration_variant) if isinstance(configured, dict) else None
        if not isinstance(reference, str):
            raise CampaignError(
                f"campaign configuration is unavailable: {target}/{configuration_variant}"
            )
        configuration, path, digest = load("configurations", reference)
        targets = configuration.get("targets")
        if configuration.get("target_id") != target and not (
            isinstance(targets, dict) and target in targets
        ):
            raise CampaignError(f"campaign configuration does not identify target: {target}")
        paths[target] = path
        records[target] = {
            "configuration": {
                "id": reference,
                "path": f"configurations/{target}.json",
                "sha256": digest,
            },
            "image": images[target],
            "recipe_sha256": checked["recipe_sha256"],
            "upstream": checked["upstream"],
        }
    return records, paths


def _prepare(
    adapter: ShardedDatasetAdapter,
    dataset_path: Path,
    output: Path,
    images: dict[str, dict[str, object]],
    *,
    cycles: int,
    timeout: int | None,
    maximum_rows_per_shard: int,
    maximum_workers: int,
    maximum_materializers: int,
    diagnostics: bool,
    date_from: date | None,
    date_to: date | None,
    target_order: tuple[str, ...],
) -> tuple[dict[str, object], object, tuple[object, ...]]:
    from heatstressbench.app.campaigns.engine.preparation import _prepare as prepare

    return prepare(
        adapter,
        dataset_path,
        output,
        images,
        cycles=cycles,
        timeout=timeout,
        maximum_rows_per_shard=maximum_rows_per_shard,
        maximum_workers=maximum_workers,
        maximum_materializers=maximum_materializers,
        diagnostics=diagnostics,
        date_from=date_from,
        date_to=date_to,
        target_order=target_order,
    )


def _owned_configuration(root: Path, target_record: dict[str, object]) -> Path:
    configuration = target_record.get("configuration")
    if not isinstance(configuration, dict) or not isinstance(configuration.get("path"), str):
        raise CampaignError("campaign target configuration is malformed")
    try:
        path = root / safe_relative(str(configuration["path"]))
        resolved = path.resolve(strict=True)
    except (OSError, RecordError) as error:
        raise CampaignError("campaign target configuration path is unsafe") from error
    if path.is_symlink() or not resolved.is_relative_to(root):
        raise CampaignError("campaign target configuration path is unsafe")
    return resolved


def _attempt_state(
    previous: dict[str, object] | None,
    adapter: ShardedDatasetAdapter,
    shard: object,
    target: str,
) -> tuple[dict[str, object], dict[str, object]]:
    shard_id = adapter.shard_id(shard)
    attempts = [] if previous is None else previous.get("attempts")
    if not isinstance(attempts, list):
        raise CampaignError(f"campaign shard attempt history differs: {shard_id}/{target}")
    started_at = _now()
    if attempts:
        prior = attempts[-1]
        if not isinstance(prior, dict):
            raise CampaignError(f"campaign shard attempt history differs: {shard_id}/{target}")
        if prior.get("completed_at_utc") is None:
            if (
                previous is None
                or previous.get("status") != "running"
                or prior.get("failure") is not None
                or prior.get("measurement") is not None
            ):
                raise CampaignError(f"campaign shard attempt history differs: {shard_id}/{target}")
            prior["completed_at_utc"] = started_at
            prior["failure"] = _INTERRUPTED_ATTEMPT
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
        "manifest_type": "campaign-state",
        "manifest_version": MANIFEST_VERSION,
        "projection": None,
        "result": None,
        "shard_id": shard_id,
        "status": "running",
        "target_id": target,
    }
    return state, attempt


def _projection_record(
    materialized: MaterializedShard, projected: TargetShard
) -> dict[str, object]:
    return {
        "accepted_rows": materialized.row_count,
        "materialization_sha256": materialized.materialization_sha256,
        "rejected_rows": materialized.rejected_rows,
        "rejection_counts": materialized.rejection_counts,
        "row_ids_sha256": materialized.row_ids_sha256,
        "workload_sha256": projected.sha256,
    }


def _adopt_orphan(
    destination: Path,
    state: dict[str, object] | None,
    projected: TargetShard,
    *,
    target: str,
    cycles: int,
    configuration_sha256: str,
    image_id: str,
    result_format: str = "parquet",
) -> dict[str, object] | None:
    if not destination.exists() or state is None or state.get("status") != "running":
        return None
    try:
        result = result_store(result_format).verify(
            destination, workload=projected.path, cycles=cycles
        )
    except CampaignError:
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
        raise CampaignError("campaign orphan attempt history differs")
    attempts[-1]["completed_at_utc"] = _now()
    state.update({"failure": None, "result": result, "status": "succeeded"})
    return state


def _execute_unit(
    root: Path,
    campaign: dict[str, object],
    adapter: ShardedDatasetAdapter,
    shard: object,
    target: str,
    materialized: MaterializedShard,
    temporary: Path,
) -> bool:
    from heatstressbench.app.campaigns.engine.execution import _execute_unit as execute

    return execute(root, campaign, adapter, shard, target, materialized, temporary)


@dataclass(frozen=True, slots=True)
class _PreparedShard:
    shard: object
    materialized: MaterializedShard
    temporary: Path


_PROCESS_ADAPTER: ShardedDatasetAdapter | None = None
_PROCESS_DATASET: object | None = None


def _initialize_materializer_process(adapter: ShardedDatasetAdapter, dataset: object) -> None:
    global _PROCESS_ADAPTER, _PROCESS_DATASET
    _PROCESS_ADAPTER = adapter
    _PROCESS_DATASET = dataset


def _materialize_shard_in_process(root: Path, shard: object) -> _PreparedShard:
    if _PROCESS_ADAPTER is None or _PROCESS_DATASET is None:
        raise CampaignError("materializer process is not initialized")
    return _materialize_shard(root, _PROCESS_ADAPTER, _PROCESS_DATASET, shard)


def _materialize_shard(
    root: Path,
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shard: object,
) -> _PreparedShard:
    from heatstressbench.app.campaigns.engine.execution import _materialize_shard as materialize

    return materialize(root, adapter, dataset, shard)


def _execute_prepared_shard(
    root: Path,
    campaign: dict[str, object],
    adapter: ShardedDatasetAdapter,
    prepared: _PreparedShard,
) -> bool:
    from heatstressbench.app.campaigns.engine.execution import (
        _execute_prepared_shard as execute,
    )

    return execute(root, campaign, adapter, prepared)


def _scheduler_limits(campaign: dict[str, object]) -> tuple[int, int]:
    from heatstressbench.app.campaigns.engine.execution import _scheduler_limits as limits

    return limits(campaign)


def _execute(
    root: Path,
    campaign: dict[str, object],
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shards: tuple[object, ...],
    *,
    verification_workers: int = DEFAULT_VERIFICATION_WORKERS,
) -> dict[str, object]:
    from heatstressbench.app.campaigns.engine.execution import _execute as execute

    return execute(
        root,
        campaign,
        adapter,
        dataset,
        shards,
        verification_workers=verification_workers,
    )


def start(
    dataset: Path,
    output: Path,
    images: dict[str, dict[str, object]],
    *,
    cycles: int,
    timeout: int | None = None,
    maximum_rows_per_shard: int = DEFAULT_MAXIMUM_ROWS_PER_SHARD,
    maximum_workers: int = DEFAULT_MAXIMUM_WORKERS,
    maximum_materializers: int = DEFAULT_MAXIMUM_MATERIALIZERS,
    verification_workers: int = DEFAULT_VERIFICATION_WORKERS,
    diagnostics: bool = False,
    date_from: date | None = None,
    date_to: date | None = None,
    target_order: tuple[str, ...] = TARGETS,
) -> dict[str, object]:
    _require_verification_workers(verification_workers)
    adapter = adapter_for_manifest(dataset.resolve() / "manifest.json")
    if adapter is None:
        raise CampaignError("dataset does not declare a supported sharded schema")
    campaign, verified, shards = _prepare(
        adapter,
        dataset.absolute(),
        output.absolute(),
        images,
        cycles=cycles,
        timeout=timeout,
        maximum_rows_per_shard=maximum_rows_per_shard,
        maximum_workers=maximum_workers,
        maximum_materializers=maximum_materializers,
        diagnostics=diagnostics,
        date_from=date_from,
        date_to=date_to,
        target_order=target_order,
    )
    return _execute(
        output.absolute(),
        campaign,
        adapter,
        verified,
        shards,
        verification_workers=verification_workers,
    )


def _load_campaign(root: Path, *, terminal: bool) -> dict[str, object]:
    try:
        campaign = read_object(root / "campaign.json")
    except RecordError as error:
        raise CampaignError(f"campaign manifest is invalid: {root}") from error
    if canonical_json(campaign) != (root / "campaign.json").read_bytes():
        raise CampaignError("campaign manifest is not canonical JSON")
    if (
        not {
            "completed_at_utc",
            "created_at_utc",
            "dataset",
            "execution",
            "exploratory",
            "heatstressbench",
            "id",
            "scheduler",
            "status",
            "targets",
            "updated_at_utc",
            "manifest_type",
            "manifest_version",
            "handler",
        }
        <= set(campaign)
        or campaign.get("manifest_type") != "campaign"
        or campaign.get("manifest_version") != MANIFEST_VERSION
        or campaign.get("handler") != "campaign"
        or campaign.get("exploratory") is not True
        or campaign.get("status") not in {"running", "failed", "succeeded"}
        or not validate_source_identity(campaign.get("heatstressbench"))
        or not isinstance(campaign.get("id"), str)
        or not str(campaign["id"]).startswith("campaign-")
        or not isinstance(campaign.get("created_at_utc"), str)
        or not isinstance(campaign.get("updated_at_utc"), str)
        or not isinstance(campaign.get("completed_at_utc"), (str, type(None)))
    ):
        raise CampaignError("sharded campaign manifest structure differs")
    if terminal and campaign["status"] == "running":
        raise CampaignError("campaign is not terminal")
    return campaign


def _current_dataset(
    campaign: dict[str, object], override: Path | None
) -> tuple[ShardedDatasetAdapter, object]:
    record = campaign.get("dataset")
    if (
        not isinstance(record, dict)
        or not isinstance(record.get("schema_id"), str)
        or not isinstance(record.get("source_path"), str)
    ):
        raise CampaignError("sharded campaign dataset identity differs")
    path = (
        override.absolute() if override is not None else Path(str(record["source_path"])).absolute()
    )
    try:
        schema_id = record.get("schema_id")
        if not isinstance(schema_id, str):
            raise CampaignError("sharded campaign dataset identity differs")
        adapter = adapter_for_schema(schema_id)
        source_dataset = adapter.verify_dataset(path)
    except Exception as error:
        raise CampaignError(str(error)) from error
    current_identity = adapter.dataset_identity(source_dataset)
    expected_identity = {**record, "source_path": str(path)}
    if any(expected_identity.get(key) != value for key, value in current_identity.items()):
        raise CampaignError("sharded campaign dataset identity differs")
    execution = campaign.get("execution")
    selection = execution.get("date_range") if isinstance(execution, dict) else object()
    return adapter, _select_dataset(adapter, source_dataset, selection)


def _campaign_shards(
    campaign: dict[str, object], adapter: ShardedDatasetAdapter, dataset: object
) -> tuple[object, ...]:
    _scheduler_limits(campaign)
    execution = campaign.get("execution")
    if (
        not isinstance(execution, dict)
        or not {
            "cycles",
            "date_range",
            "diagnostics",
            "maximum_rows_per_shard",
            "shard_order",
            "target_order",
            "timeout_seconds",
        }
        <= set(execution)
        or not isinstance(execution.get("target_order"), list)
        or not execution["target_order"]
        or len(execution["target_order"]) != len(set(execution["target_order"]))
        or not set(execution["target_order"]) <= set(TARGETS)
        or not isinstance(execution.get("diagnostics"), bool)
        or not isinstance(execution.get("cycles"), int)
        or isinstance(execution.get("cycles"), bool)
        or int(execution["cycles"]) < 1
        or not isinstance(execution.get("timeout_seconds"), int)
        or isinstance(execution.get("timeout_seconds"), bool)
        or int(execution["timeout_seconds"]) < 1
    ):
        raise CampaignError("sharded campaign execution definition differs")
    maximum = execution.get("maximum_rows_per_shard")
    try:
        shards = _execution_shards(adapter, dataset, maximum)
    except Exception as error:
        raise CampaignError(str(error)) from error
    if execution.get("shard_order") != [adapter.shard_record(shard) for shard in shards]:
        raise CampaignError("sharded campaign execution order differs")
    result_store(execution.get("result_format", "parquet"), shard_count=len(shards))
    return shards


def _require_images(
    campaign: dict[str, object],
    adapter: ShardedDatasetAdapter,
    shards: tuple[object, ...],
    root: Path,
) -> None:
    targets = campaign.get("targets")
    assert isinstance(targets, dict)
    incomplete = {
        target
        for shard in shards
        for target in campaign["execution"]["target_order"]
        if (_load_state(_state_path(root, adapter, shard, target)) or {}).get("status")
        != "succeeded"
    }
    for target in incomplete:
        record = targets[target]
        assert isinstance(record, dict)
        image = record.get("image")
        assert isinstance(image, dict)
        try:
            inspect_image(str(image["resolved_id"]))
        except ExecutionError as error:
            raise CampaignError(f"campaign image is unavailable: {target}") from error


@dataclass(frozen=True, slots=True)
class _VerifiedShard:
    expected_files: tuple[Path, ...]
    succeeded: int


def _validate_attempts(
    state: dict[str, object], adapter: ShardedDatasetAdapter, shard: object, target: str
) -> None:
    from heatstressbench.app.campaigns.engine.validation import _validate_attempts as validate

    validate(state, adapter, shard, target)


def _verify_shard(
    root: Path,
    campaign: dict[str, object],
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shard: object,
) -> _VerifiedShard:
    from heatstressbench.app.campaigns.engine.validation import _verify_shard as validate

    return validate(root, campaign, adapter, dataset, shard)


def _verify_shards(
    root: Path,
    campaign: dict[str, object],
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shards: tuple[object, ...],
    verification_workers: int,
) -> tuple[_VerifiedShard, ...]:
    from heatstressbench.app.campaigns.engine.validation import _verify_shards as validate

    return validate(root, campaign, adapter, dataset, shards, verification_workers)


def resume(
    root: Path,
    *,
    dataset: Path | None = None,
    verification_workers: int = DEFAULT_VERIFICATION_WORKERS,
) -> dict[str, object]:
    _require_verification_workers(verification_workers)
    root = root.resolve()
    campaign = _load_campaign(root, terminal=False)
    adapter, verified = _current_dataset(campaign, dataset)
    shards = _campaign_shards(campaign, adapter, verified)
    if campaign["status"] == "succeeded":
        return verify(root, dataset=dataset, verification_workers=verification_workers)
    _require_images(campaign, adapter, shards, root)
    campaign.update({"completed_at_utc": None, "status": "running", "updated_at_utc": _now()})
    _write(root / "campaign.json", campaign)
    return _execute(
        root,
        campaign,
        adapter,
        verified,
        shards,
        verification_workers=verification_workers,
    )


def verify(
    root: Path,
    *,
    dataset: Path | None = None,
    verification_workers: int = DEFAULT_VERIFICATION_WORKERS,
) -> dict[str, object]:
    from heatstressbench.app.campaigns.engine.validation import verify as validate

    return validate(root, dataset=dataset, verification_workers=verification_workers)
