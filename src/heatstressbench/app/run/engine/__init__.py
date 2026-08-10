"""Provider-neutral run execution engine."""

from __future__ import annotations

import shutil  # noqa: F401 -- compatibility seam for execution tests
import tempfile  # noqa: F401 -- compatibility seam for execution tests
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from heatstressbench.app.data.sharded import (
    MaterializedShard,
    PreparedDataset,
    ShardedDatasetAdapter,
    TargetShard,
    prepare_dataset,
)
from heatstressbench.app.provenance import require_execution_source, validate_source_identity
from heatstressbench.app.provenance import (
    resolve_source_identity as resolve_source_identity,
)
from heatstressbench.app.results import result_store
from heatstressbench.app.run.common import (
    now as _now,
)
from heatstressbench.app.run.common import (
    valid_image,
    valid_reproduction,
)
from heatstressbench.app.run.state import read as _read_run_state
from heatstressbench.app.run.state import unit as _load_unit_state
from heatstressbench.app.run.state import unit_key as _unit_key
from heatstressbench.app.run.state import update as _update_run_state
from heatstressbench.app.run.state import write_unit as _write_unit_state
from heatstressbench.app.targets.capabilities import (
    ResolvedTargetConfiguration,
    resolve_target_configuration,
)
from heatstressbench.app.targets.service import check as check_target
from heatstressbench.app.targets.versions import default_version
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.errors import ExecutionError, RecordError, RunError
from heatstressbench.framework.execution import (
    inspect_image,
    remove_tree,
    run_process,  # noqa: F401 -- monkeypatch seam
)
from heatstressbench.framework.records import (
    canonical_json,
    read_object,
    safe_relative,
    sha256_bytes,
    sha256_file,
)

MANIFEST_VERSION = 2
DEFAULT_MAXIMUM_ROWS_PER_SHARD = 1_055_544
DEFAULT_MAXIMUM_WORKERS = 1
DEFAULT_MAXIMUM_MATERIALIZERS = 1
DEFAULT_VERIFICATION_WORKERS = 1
VERIFICATION_CONTRACT_VERSION = 1
_INTERRUPTED_ATTEMPT = "run execution interrupted before attempt completion"


def _require_verification_workers(value: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise RunError("run verification workers must be positive")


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
        raise RunError("run date range must have ordered start and end dates")
    return {"end": end.isoformat(), "start": start.isoformat()}


def _selected_dates(value: object) -> tuple[date, date] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not {"end", "start"} <= set(value):
        raise RunError("sharded run date range differs")
    try:
        start = date.fromisoformat(str(value["start"]))
        end = date.fromisoformat(str(value["end"]))
    except ValueError as error:
        raise RunError("sharded run date range differs") from error
    if value != {"end": end.isoformat(), "start": start.isoformat()} or start > end:
        raise RunError("sharded run date range differs")
    return start, end


def _state_key(adapter: ShardedDatasetAdapter, shard: object, target: str) -> str:
    return _unit_key(adapter.shard_id(shard), target)


def _result_path(root: Path, adapter: ShardedDatasetAdapter, shard: object, target: str) -> Path:
    try:
        partition = safe_relative(adapter.shard_partition(shard))
    except RecordError as error:
        raise RunError("run shard partition is unsafe") from error
    return root / "results" / partition / f"{adapter.shard_ordinal(shard):04d}" / target


def _load_state(root: Path, key: str) -> dict[str, object] | None:
    return _load_unit_state(root, key)


def _write_state(root: Path, key: str, value: dict[str, object]) -> None:
    _write_unit_state(root, key, value)


def _execution_shards(
    adapter: ShardedDatasetAdapter, dataset: object, maximum_rows: object
) -> tuple[object, ...]:
    if not isinstance(maximum_rows, int) or isinstance(maximum_rows, bool) or maximum_rows < 1:
        raise RunError("maximum rows per shard must be positive")
    shards = adapter.execution_shards(dataset, maximum_rows)
    if not shards:
        raise RunError("sharded dataset produced no execution shards")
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
            raise RunError("run shard partition is unsafe") from error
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
            raise RunError("sharded dataset execution plan differs")
        identities.add(shard_id)
        locations.add((partition, ordinal))
    return shards


def _configured_targets(
    images: dict[str, dict[str, object]],
    configuration_variant: str,
    target_order: tuple[str, ...],
    expected: dict[str, object] | None = None,
) -> tuple[dict[str, dict[str, object]], dict[str, ResolvedTargetConfiguration]]:
    if set(images) != set(target_order) or any(not valid_image(image) for image in images.values()):
        raise RunError("run image identities differ")
    records: dict[str, dict[str, object]] = {}
    configurations: dict[str, ResolvedTargetConfiguration] = {}
    for target in target_order:
        image_version = images[target].get("target_version", default_version(target))
        if not isinstance(image_version, str) or not image_version:
            raise RunError(f"run target version is unavailable: {target}")
        checked = check_target(target, image_version)
        image_record = dict(images[target])
        image_record.setdefault("target_version", image_version)
        image_record.setdefault("version_resolution", checked["version"])
        recipe = checked["recipe"]
        assert isinstance(recipe, dict)
        configuration = resolve_target_configuration(target, configuration_variant, image_version)
        configurations[target] = configuration
        records[target] = {
            "configuration": {
                "capability_sha256": configuration.capability_sha256,
                "id": configuration.id,
                "path": f"targets/{target}.json",
                "sha256": configuration.sha256,
            },
            "image": image_record,
            "display_name": recipe.get("display_name", target),
            "adapter_build_sha256": sha256_bytes(canonical_json(checked["files"])),
            "redistribution": recipe.get("license"),
            "recipe_sha256": checked["recipe_sha256"],
            "upstream": checked["upstream"],
            "version": image_record["version_resolution"],
        }
        if expected is not None:
            recorded = expected.get(target)
            if not isinstance(recorded, dict):
                raise RunError(f"resolved rerun target is unavailable: {target}")
            for field in (
                "adapter_build_sha256",
                "image",
                "recipe_sha256",
                "upstream",
                "version",
            ):
                if records[target][field] != recorded.get(field):
                    raise RunError(f"resolved rerun target identity differs: {target}/{field}")
            recorded_configuration = recorded.get("configuration")
            if not isinstance(recorded_configuration, dict) or any(
                records[target]["configuration"].get(field)  # type: ignore[union-attr]
                != recorded_configuration.get(field)
                for field in ("capability_sha256", "id", "sha256")
            ):
                raise RunError(f"resolved rerun target configuration differs: {target}")
    return records, configurations


def _prepare(
    dataset: PreparedDataset,
    output: Path,
    images: dict[str, dict[str, object]],
    *,
    cycles: int,
    timeout: int | None,
    maximum_rows_per_shard: int,
    maximum_workers: int,
    maximum_materializers: int,
    diagnostics: bool,
    target_order: tuple[str, ...],
    input_bytes: bytes | None = None,
    pairwise: bool = False,
    dataset_availability: str | None = None,
    expected_targets: dict[str, object] | None = None,
    dataset_metadata: dict[str, object] | None = None,
    verification_workers: int = DEFAULT_VERIFICATION_WORKERS,
) -> tuple[dict[str, object], PreparedDataset, tuple[object, ...]]:
    from heatstressbench.app.run.engine.preparation import _prepare as prepare

    return prepare(
        dataset,
        output,
        images,
        cycles=cycles,
        timeout=timeout,
        maximum_rows_per_shard=maximum_rows_per_shard,
        maximum_workers=maximum_workers,
        maximum_materializers=maximum_materializers,
        diagnostics=diagnostics,
        target_order=target_order,
        input_bytes=input_bytes,
        pairwise=pairwise,
        dataset_availability=dataset_availability,
        expected_targets=expected_targets,
        dataset_metadata=dataset_metadata,
        verification_workers=verification_workers,
    )


def _owned_configuration(root: Path, target_record: dict[str, object]) -> Path:
    configuration = target_record.get("configuration")
    if not isinstance(configuration, dict) or not isinstance(configuration.get("path"), str):
        raise RunError("run target configuration is malformed")
    try:
        path = root / safe_relative(str(configuration["path"]))
        resolved = path.resolve(strict=True)
    except (OSError, RecordError) as error:
        raise RunError("run target configuration path is unsafe") from error
    if path.is_symlink() or not resolved.is_relative_to(root):
        raise RunError("run target configuration path is unsafe")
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
        raise RunError(f"run shard attempt history differs: {shard_id}/{target}")
    started_at = _now()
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


def _record_sha256(value: dict[str, object]) -> str:
    return sha256_bytes(canonical_json(value))


def _verification_record(
    run: dict[str, object],
    projection: dict[str, object],
    result: dict[str, object],
) -> dict[str, object]:
    source = run.get("heatstressbench")
    if not isinstance(source, dict):
        raise RunError("run source identity differs")
    return {
        "contract_version": VERIFICATION_CONTRACT_VERSION,
        "projection_sha256": _record_sha256(projection),
        "result_sha256": _record_sha256(result),
        "status": "succeeded",
        "verified_at_utc": _now(),
        "verifier_sha256": _record_sha256(source),
    }


def _cached_verified(run: dict[str, object], state: object) -> bool:
    if not isinstance(state, dict) or state.get("status") != "succeeded":
        return False
    projection = state.get("projection")
    result = state.get("result")
    verification = state.get("verification")
    source = run.get("heatstressbench")
    if not all(isinstance(value, dict) for value in (projection, result, verification, source)):
        return False
    assert (
        isinstance(projection, dict)
        and isinstance(result, dict)
        and isinstance(verification, dict)
        and isinstance(source, dict)
    )
    return (
        verification.get("contract_version") == VERIFICATION_CONTRACT_VERSION
        and verification.get("status") == "succeeded"
        and isinstance(verification.get("verified_at_utc"), str)
        and verification.get("projection_sha256") == _record_sha256(projection)
        and verification.get("result_sha256") == _record_sha256(result)
        and verification.get("verifier_sha256") == _record_sha256(source)
    )


def _cached_artifacts_present(destination: Path, state: object) -> bool:
    if not isinstance(state, dict) or not isinstance(state.get("result"), dict):
        return False
    result = state["result"]
    assert isinstance(result, dict)
    paths = {
        value
        for field, value in result.items()
        if field.endswith("_path") and isinstance(value, str)
    }
    if "parquet_sha256" in result:
        paths.update({"adapter-result-manifest.json", "result-manifest.json", "results.parquet"})
        diagnostics = result.get("diagnostics")
        if isinstance(diagnostics, dict) and isinstance(diagnostics.get("path"), str):
            paths.add(str(diagnostics["path"]))
    try:
        return bool(paths) and all(
            (destination / safe_relative(relative)).is_file() for relative in paths
        )
    except RecordError:
        return False


def _set_verified(run: dict[str, object], state: dict[str, object]) -> None:
    projection = state.get("projection")
    result = state.get("result")
    if not isinstance(projection, dict) or not isinstance(result, dict):
        raise RunError("run verification identity is incomplete")
    state["verification"] = _verification_record(run, projection, result)


def _complete_cached_verification(
    root: Path,
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    shards: tuple[object, ...],
) -> dict[str, object]:
    execution = run.get("execution")
    target_order = execution.get("target_order") if isinstance(execution, dict) else None
    if not isinstance(target_order, list):
        raise RunError("run target order differs")
    records = []
    for shard in shards:
        for target in target_order:
            key = _state_key(adapter, shard, target)
            state = _load_state(root, key)
            if not _cached_verified(run, state):
                raise RunError(f"run unit is not verified: {key}")
            assert isinstance(state, dict) and isinstance(state["verification"], dict)
            records.append({"key": key, "verification": state["verification"]})
    coverage = sha256_bytes(
        canonical_json(
            {
                "run_manifest_sha256": sha256_file(root / "run-manifest.json"),
                "units": records,
            }
        )
    )

    def mutation(value: dict[str, object]) -> None:
        verification = value.get("verification")
        if not isinstance(verification, dict):
            raise RunError("run verification state differs")
        verification.update(
            {
                "completed_at_utc": _now(),
                "coverage_sha256": coverage,
                "failure": None,
                "status": "succeeded",
            }
        )
        value["phase"] = "analyzing"

    return _update_run_state(root, mutation)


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
    attempts[-1]["completed_at_utc"] = _now()
    state.update({"failure": None, "result": result, "status": "succeeded"})
    return state


def _execute_unit(
    root: Path,
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    shard: object,
    target: str,
    materialized: MaterializedShard,
    temporary: Path,
) -> bool:
    from heatstressbench.app.run.engine.execution import _execute_unit as execute

    return execute(root, run, adapter, shard, target, materialized, temporary)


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
        raise RunError("materializer process is not initialized")
    return _materialize_shard(root, _PROCESS_ADAPTER, _PROCESS_DATASET, shard)


def _materialize_shard(
    root: Path,
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shard: object,
) -> _PreparedShard:
    from heatstressbench.app.run.engine.execution import _materialize_shard as materialize

    return materialize(root, adapter, dataset, shard)


def _execute_prepared_shard(
    root: Path,
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    prepared: _PreparedShard,
) -> bool:
    from heatstressbench.app.run.engine.execution import (
        _execute_prepared_shard as execute,
    )

    return execute(root, run, adapter, prepared)


def _scheduler_limits(run: dict[str, object]) -> tuple[int, int]:
    from heatstressbench.app.run.engine.execution import _scheduler_limits as limits

    return limits(run)


def _execute(
    root: Path,
    run: dict[str, object],
    dataset: PreparedDataset,
    shards: tuple[object, ...],
    *,
    verification_workers: int = DEFAULT_VERIFICATION_WORKERS,
) -> dict[str, object]:
    from heatstressbench.app.run.engine.execution import _execute as execute

    return execute(
        root,
        run,
        dataset,
        shards,
        verification_workers=verification_workers,
    )


def start(
    dataset: PreparedDataset,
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
    target_order: tuple[str, ...] = TARGETS,
    input_bytes: bytes | None = None,
    pairwise: bool = False,
    dataset_availability: str | None = None,
    expected_targets: dict[str, object] | None = None,
    dataset_metadata: dict[str, object] | None = None,
) -> dict[str, object]:
    _require_verification_workers(verification_workers)
    if not isinstance(dataset, PreparedDataset):
        raise RunError("run execution requires a prepared dataset")
    run, prepared, shards = _prepare(
        dataset,
        output.absolute(),
        images,
        cycles=cycles,
        timeout=timeout,
        maximum_rows_per_shard=maximum_rows_per_shard,
        maximum_workers=maximum_workers,
        maximum_materializers=maximum_materializers,
        diagnostics=diagnostics,
        target_order=target_order,
        input_bytes=input_bytes,
        pairwise=pairwise,
        dataset_availability=dataset_availability,
        expected_targets=expected_targets,
        dataset_metadata=dataset_metadata,
        verification_workers=verification_workers,
    )
    return _execute(
        output.absolute(),
        run,
        prepared,
        shards,
        verification_workers=verification_workers,
    )


def _load_run_manifest(root: Path, *, terminal: bool) -> dict[str, object]:
    try:
        run = read_object(root / "run-manifest.json")
    except RecordError as error:
        raise RunError(f"run manifest is invalid: {root}") from error
    if canonical_json(run) != (root / "run-manifest.json").read_bytes():
        raise RunError("run manifest is not canonical JSON")
    if (
        set(run)
        != {
            "analysis",
            "created_at_utc",
            "dataset",
            "execution",
            "heatstressbench",
            "id",
            "input",
            "metric",
            "mode",
            "reproduction",
            "scheduler",
            "targets",
            "manifest_type",
            "manifest_version",
        }
        or run.get("manifest_type") != "run"
        or run.get("manifest_version") != MANIFEST_VERSION
        or not valid_reproduction(run.get("reproduction"))
        or not validate_source_identity(run.get("heatstressbench"))
        or not isinstance(run.get("id"), str)
        or not str(run["id"]).startswith("run-")
        or not isinstance(run.get("created_at_utc"), str)
    ):
        raise RunError("resolved run manifest structure differs")
    state = _read_run_state(root)
    execution_state = state.get("execution")
    if not isinstance(execution_state, dict):
        raise RunError("run execution state differs")
    status = execution_state.get("status")
    if terminal and status not in {"failed", "succeeded"}:
        raise RunError("run execution is not terminal")
    return {
        **run,
        "completed_at_utc": execution_state.get("completed_at_utc"),
        "status": status,
        "updated_at_utc": state.get("updated_at_utc"),
    }


def _restore_dataset(
    root: Path,
    run: dict[str, object],
    override: Path | None,
    external_source: Path | None = None,
) -> PreparedDataset:
    record = run.get("dataset")
    if (
        not isinstance(record, dict)
        or not isinstance(record.get("schema_id"), str)
        or not isinstance(record.get("source_path"), str)
    ):
        raise RunError("sharded run dataset identity differs")
    recorded_path = Path(str(record["source_path"]))
    path = (
        override.absolute()
        if override is not None
        else (root / recorded_path).absolute()
        if not recorded_path.is_absolute()
        else recorded_path
    )
    try:
        schema_id = record.get("schema_id")
        if not isinstance(schema_id, str):
            raise RunError("sharded run dataset identity differs")
        execution = run.get("execution")
        selection = execution.get("date_range") if isinstance(execution, dict) else object()
        selected = _selected_dates(selection)
        prepared = prepare_dataset(
            path,
            start=selected[0] if selected is not None else None,
            end=selected[1] if selected is not None else None,
            external_source=external_source,
        )
        if prepared.adapter.schema_id != schema_id:
            raise RunError("sharded run dataset identity differs")
    except Exception as error:
        raise RunError(str(error)) from error
    current_identity = prepared.identity
    expected_identity = {**record, "source_path": str(path)}
    if (
        any(
            expected_identity.get(key) != value
            for key, value in current_identity.items()
            if key != "preset"
        )
        or record.get("verification") != prepared.verification
    ):
        raise RunError("sharded run dataset identity differs")
    return prepared


def _run_shards(run: dict[str, object], prepared: PreparedDataset) -> tuple[object, ...]:
    adapter = prepared.adapter
    dataset = prepared.value
    _scheduler_limits(run)
    execution = run.get("execution")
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
        raise RunError("sharded run execution definition differs")
    maximum = execution.get("maximum_rows_per_shard")
    try:
        shards = _execution_shards(adapter, dataset, maximum)
    except Exception as error:
        raise RunError(str(error)) from error
    if execution.get("shard_order") != [adapter.shard_record(shard) for shard in shards]:
        raise RunError("sharded run execution order differs")
    result_store(execution.get("result_format", "parquet"), shard_count=len(shards))
    return shards


def _require_images(
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    shards: tuple[object, ...],
    root: Path,
) -> None:
    targets = run.get("targets")
    assert isinstance(targets, dict)
    incomplete = {
        target
        for shard in shards
        for target in run["execution"]["target_order"]
        if (_load_state(root, _state_key(adapter, shard, target)) or {}).get("status")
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
            raise RunError(f"run image is unavailable: {target}") from error


@dataclass(frozen=True, slots=True)
class _VerifiedShard:
    expected_files: tuple[Path, ...]
    succeeded: int


def _validate_attempts(
    state: dict[str, object], adapter: ShardedDatasetAdapter, shard: object, target: str
) -> None:
    from heatstressbench.app.run.engine.validation import _validate_attempts as validate

    validate(state, adapter, shard, target)


def _verify_shard(
    root: Path,
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shard: object,
) -> _VerifiedShard:
    from heatstressbench.app.run.engine.validation import _verify_shard as validate

    return validate(root, run, adapter, dataset, shard)


def _verify_shards(
    root: Path,
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    dataset: object,
    shards: tuple[object, ...],
    verification_workers: int,
) -> tuple[_VerifiedShard, ...]:
    from heatstressbench.app.run.engine.validation import _verify_shards as validate

    return validate(root, run, adapter, dataset, shards, verification_workers)


def resume(
    root: Path,
    *,
    dataset: Path | None = None,
    external_source: Path | None = None,
    verification_workers: int = DEFAULT_VERIFICATION_WORKERS,
) -> dict[str, object]:
    _require_verification_workers(verification_workers)
    root = root.resolve()
    run = _load_run_manifest(root, terminal=False)
    require_execution_source(
        run.get("heatstressbench"), root=root, resolver=resolve_source_identity
    )
    prepared = _restore_dataset(root, run, dataset, external_source)
    shards = _run_shards(run, prepared)
    if run["status"] == "succeeded":
        return _verify_prepared(root, prepared, verification_workers)
    _require_images(run, prepared.adapter, shards, root)
    return _execute(
        root,
        run,
        prepared,
        shards,
        verification_workers=verification_workers,
    )


def verify(
    root: Path,
    *,
    dataset: Path | None = None,
    external_source: Path | None = None,
    verification_workers: int = DEFAULT_VERIFICATION_WORKERS,
    persist: bool = True,
) -> dict[str, object]:
    root = root.resolve()
    run = _load_run_manifest(root, terminal=True)
    return _verify_prepared(
        root,
        _restore_dataset(root, run, dataset, external_source),
        verification_workers,
        persist=persist,
    )


def _verify_prepared(
    root: Path,
    prepared: PreparedDataset,
    verification_workers: int,
    *,
    persist: bool = True,
) -> dict[str, object]:
    from heatstressbench.app.run.engine.validation import verify as validate

    return validate(
        root,
        prepared,
        verification_workers=verification_workers,
        persist=persist,
    )
