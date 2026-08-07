"""Advisory comparisons between recorded manifests and the current environment."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from heatstressbench.app.campaigns.common import audit_source
from heatstressbench.app.provenance import resolve_source_identity
from heatstressbench.app.targets import check as check_target
from heatstressbench.errors import HeatStressBenchError
from heatstressbench.framework.execution import inspect_image
from heatstressbench.framework.records import read_object


def _finding(code: str, *, subject: str, detail: str | None = None) -> dict[str, object]:
    value: dict[str, object] = {"code": code, "severity": "warning", "subject": subject}
    if detail:
        value["detail"] = detail
    return value


def audit_campaign(
    root: Path,
    *,
    source_resolver: Callable[[], dict[str, str]] = resolve_source_identity,
    target_checker: Callable[[str], dict[str, object]] = check_target,
    image_inspector: Callable[[str], dict[str, object]] = inspect_image,
) -> dict[str, object]:
    """Compare reproducibility metadata without making it executable policy."""

    root = root.resolve()
    campaign = read_object(root / "campaign.json")
    findings = audit_source(campaign, source_resolver)
    targets = campaign.get("targets")
    if isinstance(targets, dict):
        for target, recorded in targets.items():
            if not isinstance(target, str) or not isinstance(recorded, dict):
                findings.append(_finding("target-metadata-invalid", subject=str(target)))
                continue
            try:
                current = target_checker(target)
            except HeatStressBenchError as error:
                findings.append(
                    _finding("current-target-unavailable", subject=target, detail=str(error))
                )
            else:
                if recorded.get("recipe_sha256") != current.get("recipe_sha256"):
                    findings.append(_finding("target-recipe-differs", subject=target))
                if recorded.get("upstream") != current.get("upstream"):
                    findings.append(_finding("target-upstream-differs", subject=target))
            image = recorded.get("image")
            if not isinstance(image, dict) or not isinstance(image.get("resolved_id"), str):
                continue
            try:
                available = image_inspector(str(image["resolved_id"]))
            except HeatStressBenchError as error:
                findings.append(
                    _finding("recorded-image-unavailable", subject=target, detail=str(error))
                )
                continue
            if available.get("platform") != image.get("platform"):
                findings.append(_finding("image-platform-differs", subject=target))
    return {
        "audit": "campaign",
        "exploratory": True,
        "findings": findings,
        "path": str(root),
    }
