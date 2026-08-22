"""Durable per-unit verification evidence and aggregate run coverage."""

from __future__ import annotations

from pathlib import Path

from heatstressbench.app.data.sharded import ShardedDatasetAdapter
from heatstressbench.app.run.common import now
from heatstressbench.app.run.state import unit, unit_key, update
from heatstressbench.errors import RecordError, RunError
from heatstressbench.framework.records import (
    canonical_json,
    safe_relative,
    sha256_bytes,
    sha256_file,
)

VERIFICATION_CONTRACT_VERSION = 1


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
        declared: dict[str, tuple[Path, str, str]] = {}
        try:
            for artifact in artifacts:
                if not isinstance(artifact, dict):
                    return False
                relative = artifact.get("path")
                digest = artifact.get("sha256")
                role = artifact.get("role")
                if not all(isinstance(value, str) and value for value in (relative, digest, role)):
                    return False
                assert (
                    isinstance(relative, str) and isinstance(digest, str) and isinstance(role, str)
                )
                if relative in declared:
                    return False
                declared[relative] = (destination / safe_relative(relative), digest, role)
            if "result-manifest.json" not in declared:
                path = destination / "result-manifest.json"
                declared["result-manifest.json"] = (path, "", "manifest")
            return all(
                path.is_file() and not path.is_symlink() for path, _, _ in declared.values()
            ) and all(
                role != "evidence" or sha256_file(path) == digest
                for path, digest, role in declared.values()
            )
        except RecordError:
            return False
    paths = {
        value
        for field, value in result.items()
        if field.endswith("_path") and isinstance(value, str)
    }
    if "parquet_sha256" in result:
        paths.update({"result-manifest.json", "results.parquet"})
        diagnostics = result.get("diagnostics")
        if isinstance(diagnostics, dict) and isinstance(diagnostics.get("path"), str):
            paths.add(str(diagnostics["path"]))
    digests: dict[str, str] = {}
    if "evidence_path" in result:
        for path_field, digest_field in (
            ("evidence_path", "evidence_sha256"),
            ("manifest_path", "manifest_sha256"),
            ("results_path", "results_sha256"),
        ):
            relative = result.get(path_field)
            digest = result.get(digest_field)
            if not isinstance(relative, str) or not isinstance(digest, str):
                return False
            digests[relative] = digest
    try:
        resolved = {relative: destination / safe_relative(relative) for relative in paths}
        return (
            bool(paths)
            and paths == set(resolved)
            and all(path.is_file() for path in resolved.values())
            and all(
                sha256_file(resolved[relative]) == digest for relative, digest in digests.items()
            )
        )
    except RecordError:
        return False


def run_artifacts_cached(root: Path, run: dict[str, object], state: dict[str, object]) -> bool:
    """Check terminal unit evidence without restoring the source dataset."""

    execution = run.get("execution")
    units = state.get("units")
    if not isinstance(execution, dict) or not isinstance(units, dict):
        return False
    shards = execution.get("shard_order")
    targets = execution.get("target_order")
    if not isinstance(shards, list) or not isinstance(targets, list):
        return False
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
                record = units.get(unit_key(shard_id, target))
                if not cached_verified(run, record) or not cached_artifacts_present(
                    destination / target, record
                ):
                    return False
    except RecordError:
        return False
    return True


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
    records = []
    for shard in shards:
        for target in target_order:
            key = unit_key(adapter.shard_id(shard), target)
            state = unit(root, key)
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

    return update(root, mutation)
