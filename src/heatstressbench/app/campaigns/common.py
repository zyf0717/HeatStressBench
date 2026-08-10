"""Shared campaign definition and manifest infrastructure."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from heatstressbench.app.provenance import resolve_source_identity
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.errors import CampaignError, RecordError
from heatstressbench.framework.execution import inspect_image
from heatstressbench.framework.records import atomic_write, canonical_json, read_object

CAMPAIGN_FILENAME = "campaign.json"
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
PLATFORM_VALUE = re.compile(r"[a-z0-9][a-z0-9._-]*\Z")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def valid_platform(value: object) -> bool:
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


def valid_image(value: object) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"platform", "reference", "resolved_id"}
        and isinstance(value.get("reference"), str)
        and bool(value["reference"])
        and IMAGE_ID.fullmatch(str(value.get("resolved_id"))) is not None
        and valid_platform(value.get("platform"))
    )


def resolve_images(
    values: list[str],
    resolver: Callable[[str], dict[str, object]] = inspect_image,
    *,
    targets: tuple[str, ...] = TARGETS,
) -> dict[str, dict[str, object]]:
    references: dict[str, str] = {}
    for value in values:
        target, separator, reference = value.partition("=")
        if not separator or not target or not reference or target in references:
            raise CampaignError("campaign images must be distinct TARGET=IMAGE mappings")
        references[target] = reference
    if set(references) != set(targets):
        raise CampaignError("campaign image mappings must identify every selected target")
    resolved = {}
    for target in targets:
        image = resolver(references[target])
        if not valid_image(image) or image["reference"] != references[target]:
            raise CampaignError(f"campaign image identity differs: {target}")
        resolved[target] = image
    return resolved


def resolve_targets(values: list[str] | None) -> tuple[str, ...]:
    if values is None:
        return TARGETS
    if not values or len(values) != len(set(values)) or not set(values).issubset(TARGETS):
        raise CampaignError("campaign targets must be distinct packaged target IDs")
    return tuple(target for target in TARGETS if target in values)


def write_manifest(path: Path, value: dict[str, object]) -> None:
    atomic_write(path, canonical_json(value))


def format_version(root: Path) -> int | None:
    try:
        value = read_object(root.resolve() / CAMPAIGN_FILENAME).get("format_version")
    except RecordError:
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def require_current_source(
    campaign: dict[str, object],
    resolver: Callable[[], dict[str, str]] = resolve_source_identity,
) -> None:
    stored = campaign.get("heatstressbench")
    assert isinstance(stored, dict)
    try:
        current = resolver()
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
