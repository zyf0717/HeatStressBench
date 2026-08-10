"""Format-v1 manifest-backed execution campaigns."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from heatstressbench.app.campaigns.common import (
    CAMPAIGN_FILENAME,
    require_current_source,
)
from heatstressbench.app.campaigns.common import (
    SHA256 as SHA256,
)
from heatstressbench.app.campaigns.common import (
    now as _now,
)
from heatstressbench.app.campaigns.common import (
    valid_image as _valid_image,
)
from heatstressbench.app.data.adapters import wbgt_bundle
from heatstressbench.app.provenance import resolve_source_identity, validate_source_identity
from heatstressbench.app.targets import check as check_target
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.errors import CampaignError, RecordError
from heatstressbench.framework.execution import inspect_image, run_process
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json,
    read_object,
    safe_relative,
    sha256_file,
)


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


def _prepare_campaign(
    dataset: Path,
    output: Path,
    images: dict[str, dict[str, object]],
    cycles: int,
    timeout: int | None,
) -> dict[str, object]:
    from heatstressbench.app.campaigns.v1.preparation import PreparationRuntime, prepare

    return prepare(
        dataset,
        output,
        images,
        cycles,
        timeout,
        PreparationRuntime(
            resolve_source_identity=resolve_source_identity,
            resolve_bundle=wbgt_bundle,
            check_target=check_target,
            checkpoint=_checkpoint,
        ),
    )


def _result_identity(
    output: Path,
    workload: Path,
    target: str,
    target_record: dict[str, object],
    cycles: int,
) -> dict[str, object]:
    from heatstressbench.app.campaigns.v1.execution import result_identity

    return result_identity(output, workload, target, target_record, cycles)


def _execution_runtime() -> object:
    from heatstressbench.app.campaigns.v1.execution import ExecutionRuntime

    return ExecutionRuntime(
        checkpoint=_checkpoint,
        owned_path=_owned_path,
        run_process=run_process,
        inspect_image=inspect_image,
        verify=verify,
    )


def _execute_target(root: Path, campaign: dict[str, object], target: str) -> None:
    from heatstressbench.app.campaigns.v1.execution import execute_target

    execute_target(root, campaign, target, _execution_runtime())


def _execute(root: Path, campaign: dict[str, object]) -> dict[str, object]:
    from heatstressbench.app.campaigns.v1.execution import execute

    return execute(root, campaign, _execution_runtime())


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
    verification_workers: int | None = None,
    diagnostics: bool = False,
    date_from: date | None = None,
    date_to: date | None = None,
    target_order: tuple[str, ...] | None = None,
) -> dict[str, object]:
    if target_order is not None and target_order != TARGETS:
        raise CampaignError("--target requires a supported sharded dataset")
    if maximum_rows_per_shard is not None:
        raise CampaignError("--max-rows-per-shard requires a supported sharded dataset")
    if maximum_workers is not None:
        raise CampaignError("--workers requires a supported sharded dataset")
    if maximum_materializers is not None:
        raise CampaignError("--materializers requires a supported sharded dataset")
    if verification_workers is not None:
        raise CampaignError("--verification-workers requires a supported sharded dataset")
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
    require_current_source(campaign, resolve_source_identity)


def _require_resume_images(campaign: dict[str, object]) -> None:
    from heatstressbench.app.campaigns.v1.execution import require_resume_images

    require_resume_images(campaign, _execution_runtime())


def resume(
    root: Path,
    *,
    dataset: Path | None = None,
    verification_workers: int | None = None,
) -> dict[str, object]:
    root = root.resolve()
    if dataset is not None:
        raise CampaignError("--dataset is only supported by sharded ERA5 campaigns")
    if verification_workers is not None:
        raise CampaignError("--verification-workers requires a supported sharded dataset")
    campaign = _load(root, terminal=False)
    _require_current_source(campaign)
    if campaign["status"] == "succeeded":
        return verify(root)
    _require_resume_images(campaign)
    campaign["status"] = "running"
    campaign["completed_at_utc"] = None
    _checkpoint(root, campaign)
    return _execute(root, campaign)


def verify(
    root: Path,
    *,
    dataset: Path | None = None,
    verification_workers: int | None = None,
) -> dict[str, object]:
    root = root.resolve()
    if dataset is not None:
        raise CampaignError("--dataset is only supported by sharded ERA5 campaigns")
    if verification_workers is not None:
        raise CampaignError("--verification-workers requires a supported sharded dataset")
    from heatstressbench.app.campaigns.v1.validation import ValidationRuntime
    from heatstressbench.app.campaigns.v1.validation import verify as verify_legacy

    return verify_legacy(
        root,
        ValidationRuntime(
            load_campaign=_load,
            owned_path=_owned_path,
            require_current_source=_require_current_source,
            result_identity=_result_identity,
            valid_image=_valid_image,
            check_target=check_target,
        ),
    )
