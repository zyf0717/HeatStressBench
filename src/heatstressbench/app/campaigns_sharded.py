"""Provider-neutral format-v2 sharded campaign execution."""

from __future__ import annotations

import shutil
import tempfile
import uuid
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from multiprocessing import get_context
from pathlib import Path

from heatstressbench.app.campaign_timeout import timeout_for_rows
from heatstressbench.app.catalog import load
from heatstressbench.app.data.sharded import (
    MaterializedShard,
    ShardedDatasetAdapter,
    TargetShard,
    adapter_for_manifest,
    adapter_for_schema,
)
from heatstressbench.app.parquet_results import (
    convert_adapter_result,
    verify_parquet_coverage,
    verify_parquet_result,
)
from heatstressbench.app.provenance import resolve_source_identity, validate_source_identity
from heatstressbench.app.targets import check as check_target
from heatstressbench.app.targets import validate_upstream_identity
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.errors import CampaignError, ExecutionError, RecordError
from heatstressbench.framework.execution import container_command, inspect_image, run_process
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json,
    read_object,
    safe_relative,
    sha256_file,
)

FORMAT_VERSION = 2
DEFAULT_MAXIMUM_ROWS_PER_SHARD = 1_000_000
DEFAULT_MAXIMUM_WORKERS = 1
DEFAULT_MAXIMUM_MATERIALIZERS = 1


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
    if not isinstance(value, dict) or set(value) != {"end", "start"}:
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


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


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


def _write(path: Path, value: dict[str, object]) -> None:
    atomic_write(path, canonical_json(value))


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
            or candidate_rows > maximum_rows
            or shard_id in identities
            or (partition, ordinal) in locations
        ):
            raise CampaignError("sharded dataset execution plan differs")
        identities.add(shard_id)
        locations.add((partition, ordinal))
    return shards


def _configured_targets(
    images: dict[str, dict[str, object]], configuration_variant: str
) -> tuple[dict[str, dict[str, object]], dict[str, Path]]:
    from heatstressbench.app.campaigns import _valid_image

    if set(images) != set(TARGETS) or any(not _valid_image(image) for image in images.values()):
        raise CampaignError("campaign image identities differ")
    records: dict[str, dict[str, object]] = {}
    paths: dict[str, Path] = {}
    for target in TARGETS:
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
) -> tuple[dict[str, object], object, tuple[object, ...]]:
    source_identity = resolve_source_identity()
    if source_identity["source_state"] == "dirty":
        raise CampaignError("HeatStressBench source tree is dirty")
    if output.exists() or output.is_symlink():
        raise CampaignError(f"campaign output already exists: {output}")
    if not isinstance(diagnostics, bool):
        raise CampaignError("campaign diagnostics setting must be boolean")
    if (
        not isinstance(maximum_workers, int)
        or isinstance(maximum_workers, bool)
        or maximum_workers < 1
    ):
        raise CampaignError("campaign maximum workers must be positive")
    if (
        not isinstance(maximum_materializers, int)
        or isinstance(maximum_materializers, bool)
        or maximum_materializers < 1
    ):
        raise CampaignError("campaign maximum materializers must be positive")
    if (
        not isinstance(cycles, int)
        or isinstance(cycles, bool)
        or cycles < 1
        or (
            timeout is not None
            and (not isinstance(timeout, int) or isinstance(timeout, bool) or timeout < 1)
        )
    ):
        raise CampaignError("campaign cycles and timeout must be positive")
    selection = _date_range(date_from, date_to)
    try:
        source_dataset = adapter.verify_dataset(dataset_path)
        dataset = _select_dataset(adapter, source_dataset, selection)
        shards = _execution_shards(adapter, dataset, maximum_rows_per_shard)
    except Exception as error:
        if isinstance(error, CampaignError):
            raise
        raise CampaignError(str(error)) from error
    effective_timeout = timeout
    if effective_timeout is None:
        effective_timeout = timeout_for_rows(
            max(int(adapter.shard_record(shard)["candidate_rows"]) for shard in shards)
        )
    target_records, configurations = _configured_targets(images, adapter.configuration_variant)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.mkdir()
    try:
        for target, source in configurations.items():
            destination = output / "configurations" / f"{target}.json"
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            destination.chmod(0o444)
        created = _now()
        campaign: dict[str, object] = {
            "completed_at_utc": None,
            "created_at_utc": created,
            "dataset": adapter.dataset_identity(source_dataset),
            "execution": {
                "cycles": cycles,
                "date_range": selection,
                "diagnostics": diagnostics,
                "maximum_rows_per_shard": maximum_rows_per_shard,
                "shard_order": [adapter.shard_record(shard) for shard in shards],
                "target_order": list(TARGETS),
                "timeout_seconds": effective_timeout,
            },
            "exploratory": True,
            "format_version": FORMAT_VERSION,
            "heatstressbench": source_identity,
            "id": f"campaign-{uuid.uuid4().hex}",
            "scheduler": {
                "maximum_materializers": maximum_materializers,
                "maximum_workers": maximum_workers,
                "mode": "shard-affine-direct-csv-v2",
                "timings": "operational-only",
            },
            "status": "running",
            "targets": target_records,
            "updated_at_utc": created,
        }
        _write(output / "campaign.json", campaign)
        return campaign, dataset, shards
    except BaseException:
        shutil.rmtree(output, ignore_errors=True)
        raise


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
    attempt: dict[str, object] = {
        "completed_at_utc": None,
        "failure": None,
        "measurement": None,
        "ordinal": len(attempts) + 1,
        "started_at_utc": _now(),
    }
    attempts.append(attempt)
    state: dict[str, object] = {
        "attempts": attempts,
        "failure": None,
        "format_version": FORMAT_VERSION,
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
) -> dict[str, object] | None:
    if not destination.exists() or state is None or state.get("status") != "running":
        return None
    try:
        result = verify_parquet_result(destination)
    except CampaignError:
        shutil.rmtree(destination)
        return None
    if (
        result.get("target_id") != target
        or result.get("cycles") != cycles
        or result.get("configuration_sha256") != configuration_sha256
        or result.get("image_id") != image_id
        or result.get("workload_sha256") != projected.sha256
    ):
        shutil.rmtree(destination)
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
    target_records = campaign["targets"]
    execution = campaign["execution"]
    assert isinstance(target_records, dict) and isinstance(execution, dict)
    target_record = target_records[target]
    assert isinstance(target_record, dict)
    image = target_record["image"]
    configuration = target_record["configuration"]
    assert isinstance(image, dict) and isinstance(configuration, dict)
    state_path = _state_path(root, adapter, shard, target)
    destination = _result_path(root, adapter, shard, target)
    previous = _load_state(state_path)
    if previous is not None and previous.get("status") == "succeeded":
        verify_parquet_result(destination)
        return True
    projected = materialized.targets.get(target)
    if (
        projected is None
        or projected.row_count != materialized.row_count
        or not projected.path.is_file()
        or not projected.path.resolve().is_relative_to(temporary.resolve())
    ):
        raise CampaignError("target shard materialization differs")
    workload = projected.path
    adopted = _adopt_orphan(
        destination,
        previous,
        projected,
        target=target,
        cycles=int(execution["cycles"]),
        configuration_sha256=str(configuration["sha256"]),
        image_id=str(image["resolved_id"]),
    )
    if adopted is not None:
        adopted["projection"] = _projection_record(materialized, projected)
        _write(state_path, adopted)
        return True
    state, attempt = _attempt_state(previous, adapter, shard, target)
    state["projection"] = _projection_record(materialized, projected)
    _write(state_path, state)
    adapter_output = temporary / f"adapter-{target}"
    adapter_output.mkdir(mode=0o777)
    adapter_output.chmod(0o777)
    converted = temporary / f"converted-{target}"
    name = f"hsb-campaign-{target}-{uuid.uuid4().hex[:8]}"
    try:
        measurement = run_process(
            container_command(
                image=str(image["resolved_id"]),
                image_id=str(image["resolved_id"]),
                workload=workload,
                output=adapter_output,
                run_config=_owned_configuration(root, target_record),
                cycles=int(execution["cycles"]),
                name=name,
                cpu=None,
                environment=(
                    {"HSB_DIAGNOSTICS": "1"}
                    if target == "heatstress-jl" and execution["diagnostics"] is True
                    else None
                ),
            ),
            int(execution["timeout_seconds"]),
            name,
        )
        attempt["measurement"] = asdict(measurement)
        if measurement.returncode or measurement.cleanup_returncode not in {None, 0}:
            raise CampaignError(f"target shard process failed: {asdict(measurement)}")
        result = convert_adapter_result(
            adapter_output,
            converted,
            workload,
            target=target,
            cycles=int(execution["cycles"]),
            configuration_sha256=str(configuration["sha256"]),
            image_id=str(image["resolved_id"]),
            workload_sha256=projected.sha256,
        )
        if target == "heatstress-jl" and (
            (result.get("diagnostics") is not None) is not execution["diagnostics"]
        ):
            raise CampaignError("HeatStress.jl diagnostics execution differs")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            shutil.rmtree(destination)
        converted.replace(destination)
        state.update({"failure": None, "result": result, "status": "succeeded"})
        return True
    except Exception as error:
        attempt["failure"] = str(error)
        state.update({"failure": str(error), "result": None, "status": "failed"})
        return False
    finally:
        attempt["completed_at_utc"] = _now()
        shutil.rmtree(adapter_output, ignore_errors=True)
        shutil.rmtree(converted, ignore_errors=True)
        _write(state_path, state)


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
    shard_id = adapter.shard_id(shard)
    temporary = Path(tempfile.mkdtemp(prefix=f".{root.name}-{shard_id}-", dir=root.parent))
    temporary.chmod(0o777)
    try:
        materialized = adapter.materialize_target_shards(dataset, shard, temporary / "workloads")
        if (
            set(materialized.targets) != set(TARGETS)
            or materialized.row_count < 1
            or materialized.row_count + materialized.rejected_rows
            != adapter.shard_record(shard).get("candidate_rows")
        ):
            raise CampaignError("target shard materialization coverage differs")
        return _PreparedShard(shard, materialized, temporary)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def _execute_prepared_shard(
    root: Path,
    campaign: dict[str, object],
    adapter: ShardedDatasetAdapter,
    prepared: _PreparedShard,
) -> bool:
    succeeded = True
    try:
        for target in TARGETS:
            if not _execute_unit(
                root,
                campaign,
                adapter,
                prepared.shard,
                target,
                prepared.materialized,
                prepared.temporary,
            ):
                succeeded = False
        return succeeded
    finally:
        shutil.rmtree(prepared.temporary, ignore_errors=True)


def _scheduler_limits(campaign: dict[str, object]) -> tuple[int, int]:
    scheduler = campaign.get("scheduler")
    if (
        not isinstance(scheduler, dict)
        or set(scheduler) != {"maximum_materializers", "maximum_workers", "mode", "timings"}
        or scheduler.get("mode") != "shard-affine-direct-csv-v2"
        or scheduler.get("timings") != "operational-only"
        or not isinstance(scheduler.get("maximum_materializers"), int)
        or isinstance(scheduler.get("maximum_materializers"), bool)
        or int(scheduler["maximum_materializers"]) < 1
        or not isinstance(scheduler.get("maximum_workers"), int)
        or isinstance(scheduler.get("maximum_workers"), bool)
        or int(scheduler["maximum_workers"]) < 1
    ):
        raise CampaignError("sharded campaign scheduler definition differs")
    return int(scheduler["maximum_materializers"]), int(scheduler["maximum_workers"])


def _execute(
    root: Path,
    campaign: dict[str, object],
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shards: tuple[object, ...],
) -> dict[str, object]:
    succeeded = True
    maximum_materializers, maximum_workers = _scheduler_limits(campaign)
    process_materialization = maximum_materializers > 1 and bool(
        getattr(adapter, "process_safe_materialization", False)
    )
    materializer = (
        ProcessPoolExecutor(
            max_workers=maximum_materializers,
            initializer=_initialize_materializer_process,
            initargs=(adapter, dataset),
            mp_context=get_context("spawn"),
        )
        if process_materialization
        else ThreadPoolExecutor(max_workers=maximum_materializers)
    )
    executor = ThreadPoolExecutor(max_workers=maximum_workers)
    materializing: dict[Future[_PreparedShard], object] = {}
    executing: dict[Future[bool], _PreparedShard] = {}
    next_shard = 0

    def fill_materializers() -> None:
        nonlocal next_shard
        while len(materializing) < maximum_materializers and next_shard < len(shards):
            shard = shards[next_shard]
            next_shard += 1
            future = (
                materializer.submit(_materialize_shard_in_process, root, shard)
                if process_materialization
                else materializer.submit(_materialize_shard, root, adapter, dataset, shard)
            )
            materializing[future] = shard

    fill_materializers()
    try:
        while materializing or executing:
            progressed = False
            for future in tuple(executing):
                if not future.done():
                    continue
                executing.pop(future)
                if not future.result():
                    succeeded = False
                progressed = True
            for future in tuple(materializing):
                if not future.done() or len(executing) >= maximum_workers:
                    continue
                materializing.pop(future)
                prepared = future.result()
                execution = executor.submit(
                    _execute_prepared_shard, root, campaign, adapter, prepared
                )
                executing[execution] = prepared
                fill_materializers()
                progressed = True
            if not progressed:
                pending = tuple(
                    future for future in (*materializing, *executing) if not future.done()
                )
                if pending:
                    wait(pending, return_when=FIRST_COMPLETED)
    except BaseException:
        for future in materializing:
            future.cancel()
        for future, prepared in executing.items():
            if future.cancel():
                shutil.rmtree(prepared.temporary, ignore_errors=True)
        materializer.shutdown(wait=True, cancel_futures=True)
        executor.shutdown(wait=True, cancel_futures=True)
        for future in materializing:
            if future.cancelled():
                continue
            try:
                prepared = future.result()
            except BaseException:
                continue
            shutil.rmtree(prepared.temporary, ignore_errors=True)
        raise
    else:
        materializer.shutdown(wait=True)
        executor.shutdown(wait=True)
    campaign["status"] = "succeeded" if succeeded else "failed"
    campaign["completed_at_utc"] = _now()
    campaign["updated_at_utc"] = _now()
    _write(root / "campaign.json", campaign)
    if not succeeded:
        raise CampaignError(f"sharded campaign has failed execution units; manifest: {root}")
    return verify(root)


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
    diagnostics: bool = False,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, object]:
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
    )
    return _execute(output.absolute(), campaign, adapter, verified, shards)


def _load_campaign(root: Path, *, terminal: bool) -> dict[str, object]:
    try:
        campaign = read_object(root / "campaign.json")
    except RecordError as error:
        raise CampaignError(f"campaign manifest is invalid: {root}") from error
    if canonical_json(campaign) != (root / "campaign.json").read_bytes():
        raise CampaignError("campaign manifest is not canonical JSON")
    if (
        set(campaign)
        != {
            "completed_at_utc",
            "created_at_utc",
            "dataset",
            "execution",
            "exploratory",
            "format_version",
            "heatstressbench",
            "id",
            "scheduler",
            "status",
            "targets",
            "updated_at_utc",
        }
        or campaign.get("format_version") != FORMAT_VERSION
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
    expected_identity = {**record, "source_path": str(path)}
    if adapter.dataset_identity(source_dataset) != expected_identity:
        raise CampaignError("sharded campaign dataset identity differs")
    execution = campaign.get("execution")
    selection = execution.get("date_range") if isinstance(execution, dict) else object()
    return adapter, _select_dataset(adapter, source_dataset, selection)


def _require_current_source(campaign: dict[str, object]) -> None:
    stored = campaign.get("heatstressbench")
    assert isinstance(stored, dict)
    current = resolve_source_identity()
    if (
        current["version"] != stored.get("version")
        or current["git_commit"] != stored.get("git_commit")
        or current["source_state"] != stored.get("source_state")
        or current["source_state"] != "clean"
    ):
        raise CampaignError("campaign was created with a different HeatStressBench revision")


def _campaign_shards(
    campaign: dict[str, object], adapter: ShardedDatasetAdapter, dataset: object
) -> tuple[object, ...]:
    _scheduler_limits(campaign)
    execution = campaign.get("execution")
    if (
        not isinstance(execution, dict)
        or set(execution)
        != {
            "cycles",
            "date_range",
            "diagnostics",
            "maximum_rows_per_shard",
            "shard_order",
            "target_order",
            "timeout_seconds",
        }
        or execution.get("target_order") != list(TARGETS)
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
        for target in TARGETS
        if (_load_state(_state_path(root, adapter, shard, target)) or {}).get("status")
        != "succeeded"
    }
    for target in incomplete:
        record = targets[target]
        assert isinstance(record, dict)
        image = record.get("image")
        assert isinstance(image, dict)
        try:
            current = inspect_image(str(image["resolved_id"]))
        except ExecutionError as error:
            raise CampaignError(f"campaign image is unavailable: {target}") from error
        if current.get("resolved_id") != image.get("resolved_id") or current.get(
            "platform"
        ) != image.get("platform"):
            raise CampaignError(f"campaign image identity differs: {target}")


def _validate_attempts(
    state: dict[str, object], adapter: ShardedDatasetAdapter, shard: object, target: str
) -> None:
    shard_id = adapter.shard_id(shard)
    attempts = state.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        raise CampaignError(f"campaign shard attempt history differs: {shard_id}/{target}")
    for ordinal, attempt in enumerate(attempts, 1):
        measurement = attempt.get("measurement") if isinstance(attempt, dict) else None
        if (
            not isinstance(attempt, dict)
            or set(attempt)
            != {
                "completed_at_utc",
                "failure",
                "measurement",
                "ordinal",
                "started_at_utc",
            }
            or attempt.get("ordinal") != ordinal
            or not isinstance(attempt.get("started_at_utc"), str)
            or not isinstance(attempt.get("completed_at_utc"), str)
            or not isinstance(attempt.get("failure"), (str, type(None)))
            or not isinstance(measurement, (dict, type(None)))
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


def resume(root: Path, *, dataset: Path | None = None) -> dict[str, object]:
    root = root.resolve()
    campaign = _load_campaign(root, terminal=False)
    _require_current_source(campaign)
    adapter, verified = _current_dataset(campaign, dataset)
    shards = _campaign_shards(campaign, adapter, verified)
    if campaign["status"] == "succeeded":
        return verify(root, dataset=dataset)
    _require_images(campaign, adapter, shards, root)
    campaign.update({"completed_at_utc": None, "status": "running", "updated_at_utc": _now()})
    _write(root / "campaign.json", campaign)
    return _execute(root, campaign, adapter, verified, shards)


def verify(root: Path, *, dataset: Path | None = None) -> dict[str, object]:
    root = root.resolve()
    campaign = _load_campaign(root, terminal=True)
    _require_current_source(campaign)
    adapter, verified = _current_dataset(campaign, dataset)
    shards = _campaign_shards(campaign, adapter, verified)
    targets = campaign.get("targets")
    execution = campaign.get("execution")
    if (
        not isinstance(targets, dict)
        or set(targets) != set(TARGETS)
        or not isinstance(execution, dict)
    ):
        raise CampaignError("sharded campaign target identities differ")
    expected_files = {root / "campaign.json"}
    succeeded = 0
    from heatstressbench.app.campaigns import _valid_image

    for target in TARGETS:
        record = targets[target]
        if (
            not isinstance(record, dict)
            or set(record) != {"configuration", "image", "recipe_sha256", "upstream"}
            or not validate_upstream_identity(record.get("upstream"))
            or not _valid_image(record.get("image"))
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
    for shard in shards:
        shard_id = adapter.shard_id(shard)
        temporary = Path(
            tempfile.mkdtemp(prefix=f".{root.name}-verify-{shard_id}-", dir=root.parent)
        )
        try:
            materialized = adapter.materialize_target_shards(
                verified, shard, temporary / "workloads"
            )
            if set(materialized.targets) != set(TARGETS):
                raise CampaignError(f"campaign shard materialization differs: {shard_id}")
            for target in TARGETS:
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
                    result = verify_parquet_result(result_path)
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
                    verify_parquet_coverage(result_path, projected.path, int(execution["cycles"]))
                    expected_files.update(path for path in result_path.iterdir() if path.is_file())
                    succeeded += 1
                elif (
                    state.get("result") is not None
                    or not isinstance(state.get("failure"), str)
                    or attempts[-1].get("failure") != state.get("failure")
                    or result_path.exists()
                ):
                    raise CampaignError(f"failed campaign shard state differs: {shard_id}/{target}")
        finally:
            shutil.rmtree(temporary, ignore_errors=True)
    actual_files = {path.resolve() for path in root.rglob("*") if path.is_file()}
    if actual_files != {path.resolve() for path in expected_files} or any(
        path.is_symlink() for path in root.rglob("*")
    ):
        raise CampaignError("sharded campaign inventory differs")
    expected_status = "succeeded" if succeeded == len(shards) * len(TARGETS) else "failed"
    if campaign["status"] != expected_status:
        raise CampaignError("sharded campaign aggregate status differs")
    return campaign
