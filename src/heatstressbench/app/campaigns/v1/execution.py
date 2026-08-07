"""Sequential target execution for format-v1 campaigns."""

from __future__ import annotations

import csv
import tempfile
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from heatstressbench.app.campaigns.common import now
from heatstressbench.app.wbgt.comparison import read_results
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.errors import CampaignError, ExecutionError
from heatstressbench.framework.execution import container_command, remove_tree
from heatstressbench.framework.records import read_object, sha256_file


@dataclass(frozen=True)
class ExecutionRuntime:
    """Mutable compatibility seams supplied by the v1 facade."""

    checkpoint: Callable[[Path, dict[str, object]], None]
    owned_path: Callable[[Path, object], Path]
    run_process: Callable[..., object]
    inspect_image: Callable[[str], dict[str, object]]
    verify: Callable[[Path], dict[str, object]]


def result_identity(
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


def execute_target(
    root: Path,
    campaign: dict[str, object],
    target: str,
    runtime: ExecutionRuntime,
) -> None:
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
        "started_at_utc": now(),
    }
    attempts.append(attempt)
    target_record.update({"failure": None, "result": None, "status": "running"})
    runtime.checkpoint(root, campaign)

    temporary = Path(tempfile.mkdtemp(prefix=f".{root.name}-{target}-", dir=root.parent))
    temporary.chmod(0o777)
    try:
        cycles = int(execution["cycles"])
        name = f"hsb-campaign-{target}-{uuid.uuid4().hex[:8]}"
        measurement = runtime.run_process(
            container_command(
                image=str(image["resolved_id"]),
                image_id=str(image["resolved_id"]),
                workload=runtime.owned_path(root, projection["workload_path"]),
                output=temporary,
                run_config=runtime.owned_path(root, configuration["path"]),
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
        result = result_identity(
            temporary,
            runtime.owned_path(root, projection["workload_path"]),
            target,
            target_record,
            cycles,
        )
        destination = root / "results" / target
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            remove_tree(destination)
        temporary.replace(destination)
        target_record.update({"failure": None, "result": result, "status": "succeeded"})
    except Exception as error:
        attempt["failure"] = str(error)
        target_record.update({"failure": str(error), "result": None, "status": "failed"})
    finally:
        attempt["completed_at_utc"] = now()
        remove_tree(temporary)
        runtime.checkpoint(root, campaign)


def execute(
    root: Path,
    campaign: dict[str, object],
    runtime: ExecutionRuntime,
) -> dict[str, object]:
    targets = campaign["targets"]
    assert isinstance(targets, dict)
    for target in TARGETS:
        record = targets[target]
        assert isinstance(record, dict)
        if record.get("status") != "succeeded":
            execute_target(root, campaign, target, runtime)
    succeeded = all(
        isinstance(targets[target], dict) and targets[target].get("status") == "succeeded"
        for target in TARGETS
    )
    campaign["status"] = "succeeded" if succeeded else "failed"
    campaign["completed_at_utc"] = now()
    runtime.checkpoint(root, campaign)
    if not succeeded:
        failed = [target for target in TARGETS if targets[target].get("status") != "succeeded"]
        raise CampaignError(f"campaign failed targets: {', '.join(failed)}; manifest: {root}")
    return runtime.verify(root)


def require_resume_images(
    campaign: dict[str, object], runtime: ExecutionRuntime
) -> None:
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
            current = runtime.inspect_image(str(image["resolved_id"]))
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
