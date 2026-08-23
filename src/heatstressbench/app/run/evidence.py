"""Durable per-unit verification evidence and aggregate run coverage."""

from __future__ import annotations

import re
from pathlib import Path

from heatstressbench.app.data.sharded import ShardedDatasetAdapter
from heatstressbench.app.run.common import now
from heatstressbench.app.run.state import (
    incomplete_units,
    iter_units,
    unit_key,
    unit_keys,
    update_run_state,
)
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.records import (
    canonical_json,
    read_object,
    safe_relative,
    sha256_bytes,
    sha256_file,
)

VERIFICATION_CONTRACT_VERSION = 1
SHA256 = re.compile(r"[0-9a-f]{64}\Z")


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
        "verified_at_utc": now(),
        "verifier_sha256": _record_sha256(source),
    }


def cached_verified(run: dict[str, object], state: object) -> bool:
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


def cached_artifacts_present(destination: Path, state: object) -> bool:
    if not isinstance(state, dict) or not isinstance(state.get("result"), dict):
        return False
    result = state["result"]
    assert isinstance(result, dict)
    artifacts = result.get("artifacts")
    if isinstance(artifacts, list) and artifacts:
        declared: dict[str, tuple[Path, int]] = {}
        try:
            for artifact in artifacts:
                if not isinstance(artifact, dict):
                    return False
                relative = artifact.get("path")
                digest = artifact.get("sha256")
                role = artifact.get("role")
                size = artifact.get("size_bytes")
                if (
                    not isinstance(relative, str)
                    or not relative
                    or not isinstance(digest, str)
                    or SHA256.fullmatch(digest) is None
                    or not isinstance(role, str)
                    or not role
                    or not isinstance(size, int)
                    or isinstance(size, bool)
                    or size < 0
                ):
                    return False
                if relative in declared:
                    return False
                declared[relative] = (destination / safe_relative(relative), size)
            return "result-manifest.json" in declared and all(
                path.is_file() and not path.is_symlink() and path.stat().st_size == size
                for path, size in declared.values()
            )
        except (OSError, RecordError):
            return False
    return False


def committed_artifacts_present(
    destination: Path,
    run: dict[str, object],
    target: str,
) -> bool:
    """Check committed artifact structure and immutable identities without rehashing."""

    execution = run.get("execution")
    targets = run.get("targets")
    target_record = targets.get(target) if isinstance(targets, dict) else None
    image = target_record.get("image") if isinstance(target_record, dict) else None
    configuration = target_record.get("configuration") if isinstance(target_record, dict) else None
    if not all(isinstance(value, dict) for value in (execution, image, configuration)):
        return False
    assert (
        isinstance(execution, dict) and isinstance(image, dict) and isinstance(configuration, dict)
    )
    manifest_path = destination / "result-manifest.json"
    try:
        if manifest_path.is_symlink() or not manifest_path.is_file():
            return False
        manifest = read_object(manifest_path)
        if canonical_json(manifest) != manifest_path.read_bytes():
            return False
        if (
            manifest.get("target_id") != target
            or manifest.get("cycles") != execution.get("cycles")
            or manifest.get("image_id") != image.get("resolved_id")
        ):
            return False
        result_format = execution.get("result_format")
        if result_format == "parquet":
            if manifest.get("configuration_sha256") != configuration.get("sha256"):
                return False
            artifacts = manifest.get("artifacts")
            if not isinstance(artifacts, list) or not artifacts:
                return False
            declared: set[str] = set()
            for artifact in artifacts:
                if not isinstance(artifact, dict):
                    return False
                relative = artifact.get("path")
                digest = artifact.get("sha256")
                size = artifact.get("size_bytes")
                if (
                    not isinstance(relative, str)
                    or relative in declared
                    or not isinstance(digest, str)
                    or SHA256.fullmatch(digest) is None
                    or not isinstance(size, int)
                    or isinstance(size, bool)
                    or size < 0
                ):
                    return False
                path = destination / safe_relative(relative)
                if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
                    return False
                declared.add(relative)
            return "results.parquet" in declared
        if result_format != "csv" or manifest.get("run_configuration_sha256") != configuration.get(
            "sha256"
        ):
            return False
        result_name = (
            "evidence.csv" if execution.get("evidence_schema_id") is not None else "results.csv"
        )
        result = destination / result_name
        if result.is_symlink() or not result.is_file():
            return False
        diagnostics = destination / "diagnostics.csv"
        declared_diagnostics = {
            "diagnostics_rows",
            "diagnostics_sha256",
        } <= set(manifest)
        return declared_diagnostics == (diagnostics.is_file() and not diagnostics.is_symlink())
    except (OSError, RecordError):
        return False


def run_artifacts_cached(root: Path, run: dict[str, object]) -> bool:
    """Check terminal unit evidence without restoring the source dataset."""

    execution = run.get("execution")
    if not isinstance(execution, dict):
        return False
    shards = execution.get("shard_order")
    targets = execution.get("target_order")
    if not isinstance(shards, list) or not isinstance(targets, list):
        return False
    planned: set[str] = set()
    try:
        for shard in shards:
            if not isinstance(shard, dict):
                return False
            shard_id = shard.get("id")
            partition = shard.get("partition")
            ordinal = shard.get("ordinal")
            if (
                not isinstance(shard_id, str)
                or not isinstance(partition, str)
                or not isinstance(ordinal, int)
                or isinstance(ordinal, bool)
                or ordinal < 1
            ):
                return False
            destination = root / "results" / safe_relative(partition) / f"{ordinal:04d}"
            for target in targets:
                if not isinstance(target, str):
                    return False
                key = unit_key(shard_id, target)
                planned.add(key)
                if not committed_artifacts_present(destination / target, run, target):
                    return False
    except RecordError:
        return False
    return unit_keys(root) == planned and not incomplete_units(root)


def record_unit_verification(run: dict[str, object], state: dict[str, object]) -> None:
    projection = state.get("projection")
    result = state.get("result")
    if not isinstance(projection, dict) or not isinstance(result, dict):
        raise RunError("run verification identity is incomplete")
    state["verification"] = _verification_record(run, projection, result)


def seal_verification_coverage(
    root: Path,
    run: dict[str, object],
    adapter: ShardedDatasetAdapter,
    shards: tuple[object, ...],
) -> dict[str, object]:
    execution = run.get("execution")
    target_order = execution.get("target_order") if isinstance(execution, dict) else None
    if not isinstance(target_order, list):
        raise RunError("run target order differs")
    units = dict(iter_units(root))
    records = []
    for shard in shards:
        for target in target_order:
            key = unit_key(adapter.shard_id(shard), target)
            state = units.get(key)
            if not cached_verified(run, state):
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
                "completed_at_utc": now(),
                "coverage_sha256": coverage,
                "failure": None,
                "status": "succeeded",
            }
        )

    return update_run_state(root, mutation)
