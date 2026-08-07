"""Public manifest-driven campaign lifecycle."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any

from heatstressbench.app.campaigns import engine
from heatstressbench.app.campaigns.common import (
    resolve_images as _resolve_images,
)
from heatstressbench.app.campaigns.common import resolve_targets as resolve_targets
from heatstressbench.app.campaigns.common import valid_image, valid_platform
from heatstressbench.app.campaigns.engine import TARGETS
from heatstressbench.errors import ExecutionError as ExecutionError

CAMPAIGN_FILENAME = "campaign.json"
_valid_image = valid_image
_valid_platform = valid_platform

CampaignError = engine.CampaignError
RecordError = engine.RecordError
check_target = engine.check_target
inspect_image = engine.inspect_image
resolve_source_identity = engine.resolve_source_identity
run_process = engine.run_process
_DEFAULT_HOOKS = {
    "check_target": check_target,
    "inspect_image": inspect_image,
    "resolve_source_identity": resolve_source_identity,
    "run_process": run_process,
}


@contextmanager
def _runtime_hooks():
    """Expose public monkeypatch seams without hiding engine-level patches."""
    replaced: dict[str, object] = {}
    for name, default in _DEFAULT_HOOKS.items():
        value = globals()[name]
        if value is not default:
            replaced[name] = getattr(engine, name)
            setattr(engine, name, value)
    try:
        yield
    finally:
        for name, value in replaced.items():
            setattr(engine, name, value)


def resolve_images(
    values: list[str],
    resolver: Any = None,
    *,
    targets: tuple[str, ...] = TARGETS,
) -> dict[str, dict[str, object]]:
    return _resolve_images(
        values,
        inspect_image if resolver is None else resolver,
        targets=targets,
    )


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
    from heatstressbench.app.campaigns.api import start as dispatch

    with _runtime_hooks():
        return dispatch(
            dataset,
            output,
            images,
            cycles=cycles,
            timeout=timeout,
            maximum_rows_per_shard=maximum_rows_per_shard,
            maximum_workers=maximum_workers,
            maximum_materializers=maximum_materializers,
            verification_workers=verification_workers,
            diagnostics=diagnostics,
            date_from=date_from,
            date_to=date_to,
            target_order=target_order,
        )


def resume(
    root: Path,
    *,
    dataset: Path | None = None,
    verification_workers: int | None = None,
) -> dict[str, object]:
    from heatstressbench.app.campaigns.api import resume as dispatch

    with _runtime_hooks():
        return dispatch(root, dataset=dataset, verification_workers=verification_workers)


def verify(
    root: Path,
    *,
    dataset: Path | None = None,
    verification_workers: int | None = None,
) -> dict[str, object]:
    from heatstressbench.app.campaigns.api import verify as dispatch

    with _runtime_hooks():
        return dispatch(root, dataset=dataset, verification_workers=verification_workers)
