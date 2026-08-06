"""Manifest-backed execution campaigns across all packaged WBGT targets."""

from __future__ import annotations

import csv
import re
import shutil
import tempfile
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path

from heatstressbench.app.campaign_timeout import timeout_for_rows
from heatstressbench.app.catalog import load
from heatstressbench.app.data.adapters import wbgt_bundle
from heatstressbench.app.data.decomposition import project_decomposition_workload
from heatstressbench.app.provenance import resolve_source_identity, validate_source_identity
from heatstressbench.app.targets import check as check_target
from heatstressbench.app.targets import validate_upstream_identity
from heatstressbench.app.wbgt.comparison import read_results
from heatstressbench.app.wbgt.realistic import (
    TARGETS,
    project_canonical_workload,
    project_gridded_realistic_workload,
    project_realistic_workload,
    validate_canonical_projection_maps,
    validate_gridded_projection_maps,
    validate_projection_maps,
)
from heatstressbench.errors import CampaignError, ExecutionError, RecordError
from heatstressbench.framework.execution import (
    container_command,
    inspect_image,
    run_process,
)
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json,
    read_object,
    safe_relative,
    sha256_file,
)

CAMPAIGN_FILENAME = "campaign.json"
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
PLATFORM_VALUE = re.compile(r"[a-z0-9][a-z0-9._-]*\Z")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _inventory(root: Path) -> list[dict[str, object]]:
    records = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise CampaignError(f"campaign artifact cannot be a symlink: {path}")
        if path == root / CAMPAIGN_FILENAME or not path.is_file():
            continue
        records.append(
            {
                "path": path.relative_to(root).as_posix(),
                "sha256": sha256_file(path),
                "size": path.stat().st_size,
            }
        )
    return records


def _checkpoint(root: Path, campaign: dict[str, object]) -> None:
    campaign["artifacts"] = _inventory(root)
    campaign["updated_at_utc"] = _now()
    atomic_write(root / CAMPAIGN_FILENAME, canonical_json(campaign))


def _owned_path(root: Path, value: object) -> Path:
    if not isinstance(value, str):
        raise CampaignError("campaign artifact path is malformed")
    try:
        declared = root / safe_relative(value)
        resolved = declared.resolve()
    except (OSError, RecordError) as error:
        raise CampaignError("campaign artifact path is unsafe") from error
    if not resolved.is_relative_to(root) or declared.is_symlink() or not resolved.is_file():
        raise CampaignError(f"campaign artifact is unavailable: {value}")
    return resolved


def _valid_platform(value: object) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"architecture", "os", "variant"}
        and isinstance(value.get("os"), str)
        and PLATFORM_VALUE.fullmatch(str(value["os"])) is not None
        and isinstance(value.get("architecture"), str)
        and PLATFORM_VALUE.fullmatch(str(value["architecture"])) is not None
        and (
            value.get("variant") is None
            or (
                isinstance(value["variant"], str)
                and PLATFORM_VALUE.fullmatch(str(value["variant"])) is not None
            )
        )
    )


def _valid_image(value: object) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"platform", "reference", "resolved_id"}
        and isinstance(value.get("reference"), str)
        and bool(value["reference"])
        and IMAGE_ID.fullmatch(str(value.get("resolved_id"))) is not None
        and _valid_platform(value.get("platform"))
    )


def resolve_images(
    values: list[str], resolver: Callable[[str], dict[str, object]] = inspect_image
) -> dict[str, dict[str, object]]:
    references: dict[str, str] = {}
    for value in values:
        target, separator, reference = value.partition("=")
        if not separator or not target or not reference or target in references:
            raise CampaignError("campaign images must be distinct TARGET=IMAGE mappings")
        references[target] = reference
    if set(references) != set(TARGETS):
        raise CampaignError("campaign image mappings must identify all six packaged targets")
    resolved = {}
    for target in TARGETS:
        image = resolver(references[target])
        if not _valid_image(image) or image["reference"] != references[target]:
            raise CampaignError(f"campaign image identity differs: {target}")
        resolved[target] = image
    return resolved


def _prepare_campaign(
    dataset: Path,
    output: Path,
    images: dict[str, dict[str, object]],
    cycles: int,
    timeout: int | None,
) -> dict[str, object]:
    source_identity = resolve_source_identity()
    if source_identity["source_state"] == "dirty":
        raise CampaignError("HeatStressBench source tree is dirty")
    if output.exists() or output.is_symlink():
        raise CampaignError(f"campaign output already exists: {output}")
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
    if set(images) != set(TARGETS):
        raise CampaignError("campaign image target set differs")
    for target, image in images.items():
        if not _valid_image(image):
            raise CampaignError(f"campaign image identity differs: {target}")
    profile, variant, bundle = wbgt_bundle(dataset)
    effective_timeout = timeout_for_rows(bundle.accepted_rows) if timeout is None else timeout
    source = bundle.artifacts.get("data")
    if source is None or not source.is_file():
        raise CampaignError("campaign dataset has no executable data artifact")

    target_records: dict[str, dict[str, object]] = {}
    configurations: dict[str, Path] = {}
    for target in TARGETS:
        checked = check_target(target)
        recipe = checked["recipe"]
        if not isinstance(recipe, dict):
            raise CampaignError(f"campaign target recipe is malformed: {target}")
        configured = recipe.get("configurations")
        reference = configured.get(variant) if isinstance(configured, dict) else None
        if not isinstance(reference, str):
            raise CampaignError(f"campaign configuration is unavailable: {target}/{variant}")
        configuration, path, digest = load("configurations", reference)
        targets = configuration.get("targets")
        if configuration.get("target_id") != target and not (
            isinstance(targets, dict) and target in targets
        ):
            raise CampaignError(f"campaign configuration does not identify target: {target}")
        configurations[target] = path
        target_records[target] = {
            "attempts": [],
            "configuration": {
                "id": reference,
                "path": f"configurations/{target}.json",
                "sha256": digest,
            },
            "failure": None,
            "image": images[target],
            "projection": None,
            "recipe_sha256": checked["recipe_sha256"],
            "result": None,
            "status": "pending",
            "upstream": checked["upstream"],
        }

    output.parent.mkdir(parents=True, exist_ok=True)
    output.mkdir()
    try:
        for target in TARGETS:
            destination = output / "configurations" / f"{target}.json"
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(configurations[target], destination)
            destination.chmod(0o444)

        projections: dict[str, Path] = {}
        maps: dict[str, Path] = {}
        projector = (
            project_canonical_workload
            if variant == "generated"
            else project_decomposition_workload
            if variant == "decomposition"
            else project_realistic_workload
            if variant == "nasa-power"
            else project_gridded_realistic_workload
        )
        for target in TARGETS:
            projections[target] = output / "workloads" / f"{target}.csv"
            maps[target] = output / "maps" / f"{target}.csv"
            projected = projector(source, projections[target], maps[target], target)
            if projected.row_count != bundle.accepted_rows:
                raise CampaignError(f"campaign projection row count differs: {target}")
            projections[target].chmod(0o444)
            maps[target].chmod(0o444)
            target_records[target]["projection"] = {
                "map_path": f"maps/{target}.csv",
                "map_sha256": projected.row_map_sha256,
                "policy": f"{variant}-target-projection-v1",
                "row_count": projected.row_count,
                "workload_path": f"workloads/{target}.csv",
                "workload_sha256": projected.input_sha256,
            }
        if variant in {"generated", "decomposition"}:
            validate_canonical_projection_maps(maps)
        elif variant == "nasa-power":
            validate_projection_maps(maps)
        else:
            validate_gridded_projection_maps(maps)

        analysis_artifacts: list[dict[str, str]] = []
        if variant == "decomposition":
            for role in ("design", "design-cases"):
                artifact = bundle.artifacts[role]
                relative = Path("dataset") / artifact.name
                destination = output / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(artifact, destination)
                destination.chmod(0o444)
                analysis_artifacts.append(
                    {"path": relative.as_posix(), "sha256": sha256_file(destination)}
                )

        created = _now()
        manifest_path = dataset.resolve() / "manifest.json"
        dataset_record: dict[str, object] = {
            "accepted_rows": bundle.accepted_rows,
            "bundle_id": bundle.bundle_id,
            "classification": bundle.classification,
            "executable_artifact": {
                "path": source.relative_to(bundle.root).as_posix(),
                "sha256": sha256_file(source),
            },
            "manifest_sha256": sha256_file(manifest_path),
            "profile": profile,
            "schema_id": bundle.schema_id,
            "source_path": str(bundle.root),
        }
        if analysis_artifacts:
            dataset_record["analysis_artifacts"] = analysis_artifacts
        campaign: dict[str, object] = {
            "artifacts": [],
            "completed_at_utc": None,
            "created_at_utc": created,
            "dataset": dataset_record,
            "execution": {
                "cycles": cycles,
                "target_order": list(TARGETS),
                "timeout_seconds": effective_timeout,
            },
            "exploratory": True,
            "format_version": 1,
            "heatstressbench": source_identity,
            "id": f"campaign-{uuid.uuid4().hex}",
            "status": "running",
            "targets": target_records,
            "updated_at_utc": created,
        }
        _checkpoint(output, campaign)
        return campaign
    except BaseException:
        shutil.rmtree(output, ignore_errors=True)
        raise


def _result_identity(
    output: Path,
    workload: Path,
    target: str,
    target_record: dict[str, object],
    cycles: int,
) -> dict[str, object]:
    entries = list(output.iterdir())
    if any(entry.is_symlink() or not entry.is_file() for entry in entries):
        raise CampaignError(f"campaign result artifact set differs: {target}")
    filenames = {entry.name for entry in entries}
    if not {"result-manifest.json", "results.csv"} <= filenames or not filenames <= {
        "diagnostics.csv",
        "result-manifest.json",
        "results.csv",
    }:
        raise CampaignError(f"campaign result artifact set differs: {target}")
    try:
        with workload.open(encoding="ascii", newline="") as stream:
            source_ids = [row["row_id"] for row in csv.DictReader(stream)]
    except (OSError, UnicodeDecodeError, csv.Error, KeyError) as error:
        raise CampaignError(f"campaign workload identities are malformed: {target}") from error
    if not source_ids or len(set(source_ids)) != len(source_ids):
        raise CampaignError(f"campaign workload identities differ: {target}")
    rows = read_results(output)
    expected = [
        (cycle, row_id, ordinal)
        for cycle in range(1, cycles + 1)
        for ordinal, row_id in enumerate(source_ids, start=1)
    ]
    actual = [(row.cycle_ordinal, row.row_id, row.row_ordinal) for row in rows]
    if actual != expected:
        raise CampaignError(f"campaign result coverage differs: {target}")
    configuration = target_record["configuration"]
    image = target_record["image"]
    assert isinstance(configuration, dict) and isinstance(image, dict)
    manifest = read_object(output / "result-manifest.json")
    if (
        manifest.get("target_id") != target
        or manifest.get("cycles") != cycles
        or manifest.get("result_rows") != len(expected)
        or manifest.get("run_configuration_sha256") != configuration["sha256"]
    ):
        raise CampaignError(f"campaign result configuration differs: {target}")
    declared_image = manifest.get("image_id")
    if declared_image is not None and declared_image != image["resolved_id"]:
        raise CampaignError(f"campaign result image differs: {target}")
    result = {
        "manifest_path": f"results/{target}/result-manifest.json",
        "manifest_sha256": sha256_file(output / "result-manifest.json"),
        "results_path": f"results/{target}/results.csv",
        "results_sha256": sha256_file(output / "results.csv"),
        "statuses": dict(sorted(Counter(row.status for row in rows).items())),
    }
    diagnostics = output / "diagnostics.csv"
    if diagnostics.is_file():
        diagnostics_sha256 = sha256_file(diagnostics)
        if (
            manifest.get("diagnostics_rows") != len(expected)
            or manifest.get("diagnostics_sha256") != diagnostics_sha256
        ):
            raise CampaignError(f"campaign diagnostics identity differs: {target}")
        result["diagnostics_path"] = f"results/{target}/diagnostics.csv"
        result["diagnostics_sha256"] = diagnostics_sha256
    elif "diagnostics_rows" in manifest or "diagnostics_sha256" in manifest:
        raise CampaignError(f"campaign diagnostics artifact is unavailable: {target}")
    return result


def _execute_target(root: Path, campaign: dict[str, object], target: str) -> None:
    targets = campaign["targets"]
    execution = campaign["execution"]
    assert isinstance(targets, dict) and isinstance(execution, dict)
    target_record = targets[target]
    assert isinstance(target_record, dict)
    attempts = target_record["attempts"]
    projection = target_record["projection"]
    configuration = target_record["configuration"]
    image = target_record["image"]
    assert all(isinstance(value, dict) for value in (projection, configuration, image))
    assert isinstance(attempts, list)
    attempt: dict[str, object] = {
        "completed_at_utc": None,
        "failure": None,
        "measurement": None,
        "ordinal": len(attempts) + 1,
        "started_at_utc": _now(),
    }
    attempts.append(attempt)
    target_record.update({"failure": None, "result": None, "status": "running"})
    _checkpoint(root, campaign)

    temporary = Path(tempfile.mkdtemp(prefix=f".{root.name}-{target}-", dir=root.parent))
    temporary.chmod(0o777)
    try:
        cycles = int(execution["cycles"])
        name = f"hsb-campaign-{target}-{uuid.uuid4().hex[:8]}"
        measurement = run_process(
            container_command(
                image=str(image["resolved_id"]),
                image_id=str(image["resolved_id"]),
                workload=_owned_path(root, projection["workload_path"]),
                output=temporary,
                run_config=_owned_path(root, configuration["path"]),
                cycles=cycles,
                name=name,
                cpu=None,
            ),
            int(execution["timeout_seconds"]),
            name,
        )
        attempt["measurement"] = asdict(measurement)
        if measurement.returncode or measurement.cleanup_returncode not in {None, 0}:
            raise CampaignError(f"target process failed: {asdict(measurement)}")
        result = _result_identity(
            temporary,
            _owned_path(root, projection["workload_path"]),
            target,
            target_record,
            cycles,
        )
        destination = root / "results" / target
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            shutil.rmtree(destination)
        temporary.replace(destination)
        target_record.update({"failure": None, "result": result, "status": "succeeded"})
    except Exception as error:
        attempt["failure"] = str(error)
        target_record.update({"failure": str(error), "result": None, "status": "failed"})
    finally:
        attempt["completed_at_utc"] = _now()
        shutil.rmtree(temporary, ignore_errors=True)
        _checkpoint(root, campaign)


def _execute(root: Path, campaign: dict[str, object]) -> dict[str, object]:
    targets = campaign["targets"]
    assert isinstance(targets, dict)
    for target in TARGETS:
        record = targets[target]
        assert isinstance(record, dict)
        if record.get("status") != "succeeded":
            _execute_target(root, campaign, target)
    succeeded = all(
        isinstance(targets[target], dict) and targets[target].get("status") == "succeeded"
        for target in TARGETS
    )
    campaign["status"] = "succeeded" if succeeded else "failed"
    campaign["completed_at_utc"] = _now()
    _checkpoint(root, campaign)
    if not succeeded:
        failed = [target for target in TARGETS if targets[target].get("status") != "succeeded"]
        raise CampaignError(f"campaign failed targets: {', '.join(failed)}; manifest: {root}")
    return verify(root)


def start(
    dataset: Path,
    output: Path,
    images: dict[str, dict[str, object]],
    *,
    cycles: int,
    timeout: int | None = None,
    maximum_rows_per_shard: int | None = None,
    maximum_workers: int | None = None,
    maximum_materializers: int | None = None,
    diagnostics: bool = False,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, object]:
    from heatstressbench.app.campaigns_sharded import (
        DEFAULT_MAXIMUM_MATERIALIZERS,
        DEFAULT_MAXIMUM_ROWS_PER_SHARD,
        DEFAULT_MAXIMUM_WORKERS,
    )
    from heatstressbench.app.campaigns_sharded import start as start_sharded
    from heatstressbench.app.data.sharded import adapter_for_manifest

    if adapter_for_manifest(dataset.resolve() / "manifest.json") is not None:
        return start_sharded(
            dataset,
            output,
            images,
            cycles=cycles,
            timeout=timeout,
            maximum_rows_per_shard=(
                DEFAULT_MAXIMUM_ROWS_PER_SHARD
                if maximum_rows_per_shard is None
                else maximum_rows_per_shard
            ),
            maximum_workers=(
                DEFAULT_MAXIMUM_WORKERS if maximum_workers is None else maximum_workers
            ),
            maximum_materializers=(
                DEFAULT_MAXIMUM_MATERIALIZERS
                if maximum_materializers is None
                else maximum_materializers
            ),
            diagnostics=diagnostics,
            date_from=date_from,
            date_to=date_to,
        )
    if maximum_rows_per_shard is not None:
        raise CampaignError("--max-rows-per-shard requires a supported sharded dataset")
    if maximum_workers is not None:
        raise CampaignError("--workers requires a supported sharded dataset")
    if maximum_materializers is not None:
        raise CampaignError("--materializers requires a supported sharded dataset")
    if diagnostics:
        raise CampaignError("--diagnostics requires a supported sharded dataset")
    if date_from is not None or date_to is not None:
        raise CampaignError("--date-from/--date-to require a supported sharded dataset")
    campaign = _prepare_campaign(dataset.resolve(), output.resolve(), images, cycles, timeout)
    return _execute(output.resolve(), campaign)


def _load(root: Path, *, terminal: bool) -> dict[str, object]:
    root = root.resolve()
    try:
        campaign = read_object(root / CAMPAIGN_FILENAME)
    except RecordError as error:
        raise CampaignError(f"campaign manifest is invalid: {root}") from error
    if canonical_json(campaign) != (root / CAMPAIGN_FILENAME).read_bytes():
        raise CampaignError("campaign manifest is not canonical JSON")
    targets = campaign.get("targets")
    if (
        set(campaign)
        != {
            "artifacts",
            "completed_at_utc",
            "created_at_utc",
            "dataset",
            "execution",
            "exploratory",
            "format_version",
            "heatstressbench",
            "id",
            "status",
            "targets",
            "updated_at_utc",
        }
        or campaign.get("format_version") != 1
        or not validate_source_identity(campaign.get("heatstressbench"))
        or campaign.get("exploratory") is not True
        or campaign.get("status") not in {"running", "succeeded", "failed"}
        or not isinstance(campaign.get("id"), str)
        or not str(campaign["id"]).startswith("campaign-")
        or not isinstance(campaign.get("created_at_utc"), str)
        or not isinstance(campaign.get("updated_at_utc"), str)
        or not isinstance(targets, dict)
        or set(targets) != set(TARGETS)
    ):
        raise CampaignError("campaign manifest structure differs")
    if terminal and campaign["status"] == "running":
        raise CampaignError("campaign is not terminal")
    if campaign.get("artifacts") != _inventory(root):
        raise CampaignError("campaign artifact inventory differs")
    execution = campaign.get("execution")
    if (
        not isinstance(execution, dict)
        or set(execution) != {"cycles", "target_order", "timeout_seconds"}
        or execution.get("target_order") != list(TARGETS)
        or not isinstance(execution.get("cycles"), int)
        or isinstance(execution.get("cycles"), bool)
        or int(execution["cycles"]) < 1
        or not isinstance(execution.get("timeout_seconds"), int)
        or isinstance(execution.get("timeout_seconds"), bool)
        or int(execution["timeout_seconds"]) < 1
    ):
        raise CampaignError("campaign execution definition differs")
    return campaign


def _require_current_source(campaign: dict[str, object]) -> None:
    stored = campaign.get("heatstressbench")
    assert isinstance(stored, dict)
    try:
        current = resolve_source_identity()
    except CampaignError as error:
        raise CampaignError(
            "campaign was created with a different HeatStressBench revision"
        ) from error
    if (
        current["version"] != stored.get("version")
        or current["git_commit"] != stored.get("git_commit")
        or current["source_state"] != stored.get("source_state")
        or current["source_state"] != "clean"
    ):
        raise CampaignError("campaign was created with a different HeatStressBench revision")


def _require_resume_images(campaign: dict[str, object]) -> None:
    records = campaign["targets"]
    assert isinstance(records, dict)
    for target in TARGETS:
        record = records[target]
        assert isinstance(record, dict)
        if record.get("status") == "succeeded":
            continue
        image = record.get("image")
        assert isinstance(image, dict)
        try:
            current = inspect_image(str(image["resolved_id"]))
        except ExecutionError as error:
            raise CampaignError(
                f"campaign image is unavailable or has a different platform: {target}"
            ) from error
        if current.get("resolved_id") != image.get("resolved_id") or current.get(
            "platform"
        ) != image.get("platform"):
            raise CampaignError(
                f"campaign image is unavailable or has a different platform: {target}"
            )


def resume(root: Path, *, dataset: Path | None = None) -> dict[str, object]:
    root = root.resolve()
    try:
        format_version = read_object(root / CAMPAIGN_FILENAME).get("format_version")
    except RecordError:
        format_version = None
    if format_version == 2:
        from heatstressbench.app.campaigns_sharded import resume as resume_sharded

        return resume_sharded(root, dataset=dataset)
    if dataset is not None:
        raise CampaignError("--dataset is only supported by sharded ERA5 campaigns")
    campaign = _load(root, terminal=False)
    _require_current_source(campaign)
    if campaign["status"] == "succeeded":
        return verify(root)
    _require_resume_images(campaign)
    campaign["status"] = "running"
    campaign["completed_at_utc"] = None
    _checkpoint(root, campaign)
    return _execute(root, campaign)


def verify(root: Path, *, dataset: Path | None = None) -> dict[str, object]:
    root = root.resolve()
    try:
        format_version = read_object(root / CAMPAIGN_FILENAME).get("format_version")
    except RecordError:
        format_version = None
    if format_version == 2:
        from heatstressbench.app.campaigns_sharded import verify as verify_sharded

        return verify_sharded(root, dataset=dataset)
    if dataset is not None:
        raise CampaignError("--dataset is only supported by sharded ERA5 campaigns")
    campaign = _load(root, terminal=True)
    _require_current_source(campaign)
    targets = campaign["targets"]
    execution = campaign["execution"]
    assert isinstance(targets, dict) and isinstance(execution, dict)
    dataset = campaign.get("dataset")
    if not isinstance(dataset, dict):
        raise CampaignError("campaign dataset identity is malformed")
    profile = dataset.get("profile")
    variants = {
        "decomposition-sweep": "decomposition",
        "generator-n": "generated",
        "local-csv": "generated",
        "nasa-power": "nasa-power",
        "era5": "era5",
    }
    schemas = {
        "decomposition-sweep": "hsb-wbgt-decomposition-sweep-v1",
        "generator-n": "hsb-wbgt-input-v1",
        "local-csv": "hsb-wbgt-dataset-v1",
        "nasa-power": "hsb-wbgt-realistic-input-v1",
        "era5": "hsb-wbgt-era5-land-hourly-v1",
    }
    variant = variants.get(profile)
    executable = dataset.get("executable_artifact")
    dataset_keys = {
        "accepted_rows",
        "bundle_id",
        "classification",
        "executable_artifact",
        "manifest_sha256",
        "profile",
        "schema_id",
        "source_path",
    }
    if profile == "decomposition-sweep":
        dataset_keys.add("analysis_artifacts")
    if (
        set(dataset) != dataset_keys
        or variant is None
        or not isinstance(dataset.get("accepted_rows"), int)
        or isinstance(dataset.get("accepted_rows"), bool)
        or int(dataset["accepted_rows"]) < 1
        or dataset.get("schema_id") != schemas[profile]
        or dataset.get("classification") not in {"generated", "observed", "model-derived", "mixed"}
        or SHA256.fullmatch(str(dataset.get("manifest_sha256"))) is None
        or not isinstance(executable, dict)
        or set(executable) != {"path", "sha256"}
        or not isinstance(executable.get("path"), str)
        or SHA256.fullmatch(str(executable.get("sha256"))) is None
    ):
        raise CampaignError("campaign dataset identity differs")
    try:
        safe_relative(str(executable["path"]))
    except RecordError as error:
        raise CampaignError("campaign dataset artifact identity differs") from error
    if profile == "decomposition-sweep":
        analysis_artifacts = dataset.get("analysis_artifacts")
        expected_paths = {"dataset/design-cases.csv", "dataset/design.json"}
        if (
            not isinstance(analysis_artifacts, list)
            or {
                artifact.get("path")
                for artifact in analysis_artifacts
                if isinstance(artifact, dict)
            }
            != expected_paths
        ):
            raise CampaignError("campaign analysis artifact identity differs")
        for artifact in analysis_artifacts:
            if (
                not isinstance(artifact, dict)
                or set(artifact) != {"path", "sha256"}
                or SHA256.fullmatch(str(artifact.get("sha256"))) is None
            ):
                raise CampaignError("campaign analysis artifact identity differs")
            path = _owned_path(root, artifact.get("path"))
            if sha256_file(path) != artifact["sha256"]:
                raise CampaignError("campaign analysis artifact identity differs")
    canonical_map: bytes | None = None
    succeeded = 0
    for target in TARGETS:
        record = targets[target]
        if (
            not isinstance(record, dict)
            or set(record)
            != {
                "attempts",
                "configuration",
                "failure",
                "image",
                "projection",
                "recipe_sha256",
                "result",
                "status",
                "upstream",
            }
            or record.get("status") not in {"succeeded", "failed"}
            or not validate_upstream_identity(record.get("upstream"))
        ):
            raise CampaignError(f"campaign target record differs: {target}")
        image = record.get("image")
        configuration = record.get("configuration")
        projection = record.get("projection")
        if not all(isinstance(value, dict) for value in (image, configuration, projection)):
            raise CampaignError(f"campaign target identity is malformed: {target}")
        assert isinstance(image, dict)
        assert isinstance(configuration, dict)
        assert isinstance(projection, dict)
        if (
            not _valid_image(image)
            or set(configuration) != {"id", "path", "sha256"}
            or set(projection)
            != {
                "map_path",
                "map_sha256",
                "policy",
                "row_count",
                "workload_path",
                "workload_sha256",
            }
        ):
            raise CampaignError(f"campaign target image differs: {target}")
        checked = check_target(target)
        recipe = checked.get("recipe")
        configured = recipe.get("configurations") if isinstance(recipe, dict) else None
        expected_configuration = configured.get(variant) if isinstance(configured, dict) else None
        if (
            checked.get("recipe_sha256") != record.get("recipe_sha256")
            or checked.get("upstream") != record.get("upstream")
            or configuration.get("id") != expected_configuration
        ):
            raise CampaignError(f"campaign target recipe differs: {target}")
        _, _, expected_digest = load("configurations", str(expected_configuration))
        if configuration.get("sha256") != expected_digest:
            raise CampaignError(f"campaign target configuration differs: {target}")
        configuration_path = _owned_path(root, configuration.get("path"))
        workload_path = _owned_path(root, projection.get("workload_path"))
        map_path = _owned_path(root, projection.get("map_path"))
        if (
            sha256_file(configuration_path) != configuration.get("sha256")
            or sha256_file(workload_path) != projection.get("workload_sha256")
            or sha256_file(map_path) != projection.get("map_sha256")
            or projection.get("policy") != f"{variant}-target-projection-v1"
            or projection.get("row_count") != dataset["accepted_rows"]
        ):
            raise CampaignError(f"campaign target input digest differs: {target}")
        attempts = record.get("attempts")
        if not isinstance(attempts, list) or not attempts:
            raise CampaignError(f"campaign target attempt history differs: {target}")
        for ordinal, attempt in enumerate(attempts, start=1):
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
                or not isinstance(attempt.get("measurement"), (dict, type(None)))
            ):
                raise CampaignError(f"campaign target attempt history differs: {target}")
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
                raise CampaignError(f"campaign target measurement differs: {target}")
        map_content = map_path.read_bytes()
        if canonical_map is None:
            canonical_map = map_content
        elif map_content != canonical_map:
            raise CampaignError(f"campaign target projection identities differ: {target}")
        if record["status"] == "succeeded":
            result = record.get("result")
            if (
                not isinstance(result, dict)
                or record.get("failure") is not None
                or attempts[-1].get("failure") is not None
            ):
                raise CampaignError(f"campaign target result is malformed: {target}")
            output = _owned_path(root, result.get("results_path")).parent
            current = _result_identity(
                output,
                workload_path,
                target,
                record,
                int(execution["cycles"]),
            )
            if current != result:
                raise CampaignError(f"campaign target result identity differs: {target}")
            succeeded += 1
        elif record.get("result") is not None or not record.get("failure"):
            raise CampaignError(f"campaign failed target record differs: {target}")
    expected_status = "succeeded" if succeeded == len(TARGETS) else "failed"
    if campaign["status"] != expected_status:
        raise CampaignError("campaign aggregate status differs")
    return campaign
