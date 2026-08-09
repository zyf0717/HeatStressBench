"""Closed packaged target registry derived from target resources."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from heatstressbench.app.catalog import ids, load
from heatstressbench.errors import TargetError
from heatstressbench.framework.records import read_object


@dataclass(frozen=True, slots=True)
class TargetProfile:
    id: str
    order: int
    projection: str
    component_probe: str | None


def profiles() -> tuple[TargetProfile, ...]:
    result = []
    for target_id in ids("targets"):
        recipe, recipe_path, _ = load("targets", target_id)
        capability = read_object(Path(recipe_path).parent / "capabilities.json")
        execution = capability.get("execution", {})
        projection = execution.get("projection", "base") if isinstance(execution, dict) else None
        probe = execution.get("component_probe") if isinstance(execution, dict) else None
        order = recipe.get("order")
        if (
            not isinstance(order, int)
            or isinstance(order, bool)
            or order < 1
            or projection not in {"base", "julia", "legacy", "pywbgt"}
            or (probe is not None and probe not in {"c", "julia", "python", "r"})
        ):
            raise TargetError(f"target execution profile is invalid: {target_id}")
        result.append(TargetProfile(target_id, order, str(projection), probe))
    if len({item.order for item in result}) != len(result):
        raise TargetError("target catalogue order is duplicated")
    return tuple(sorted(result, key=lambda item: item.order))


def target_ids() -> tuple[str, ...]:
    return tuple(profile.id for profile in profiles())


def profile(target_id: str) -> TargetProfile:
    for item in profiles():
        if item.id == target_id:
            return item
    raise TargetError(f"unknown target: {target_id}")
