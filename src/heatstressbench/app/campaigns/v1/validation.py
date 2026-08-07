"""Closed validation for format-v1 campaigns."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from heatstressbench.app.campaigns.common import SHA256
from heatstressbench.app.catalog import load
from heatstressbench.app.targets import validate_upstream_identity
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.errors import CampaignError, RecordError
from heatstressbench.framework.records import safe_relative, sha256_file


@dataclass(frozen=True)
class ValidationRuntime:
    """Version-local operations required for closed v1 validation."""

    load_campaign: Callable[..., dict[str, object]]
    owned_path: Callable[[Path, object], Path]
    require_current_source: Callable[[dict[str, object]], None]
    result_identity: Callable[..., dict[str, object]]
    valid_image: Callable[[object], bool]
    check_target: Callable[[str], dict[str, object]]


def verify(root: Path, runtime: ValidationRuntime) -> dict[str, object]:
    campaign = runtime.load_campaign(root, terminal=True)
    runtime.require_current_source(campaign)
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
        "decomposition-sweep": {
            "hsb-wbgt-decomposition-sweep-v1",
            "hsb-wbgt-decomposition-sweep-v2",
        },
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
        or (
            dataset.get("schema_id") not in schemas[profile]
            if isinstance(schemas[profile], set)
            else dataset.get("schema_id") != schemas[profile]
        )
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
            path = runtime.owned_path(root, artifact.get("path"))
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
            not runtime.valid_image(image)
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
        checked = runtime.check_target(target)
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
        configuration_path = runtime.owned_path(root, configuration.get("path"))
        workload_path = runtime.owned_path(root, projection.get("workload_path"))
        map_path = runtime.owned_path(root, projection.get("map_path"))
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
            output = runtime.owned_path(root, result.get("results_path")).parent
            current = runtime.result_identity(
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
