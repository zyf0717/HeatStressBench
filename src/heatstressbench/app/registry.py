"""Explicit registries selected by resource manifests."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from heatstressbench.errors import RecordError

Item = TypeVar("Item")


@dataclass(frozen=True, slots=True)
class Registry(Generic[Item]):
    kind: str
    items: Mapping[str, Item]

    def resolve(self, item_id: object) -> Item:
        if not isinstance(item_id, str) or item_id not in self.items:
            raise RecordError(f"unknown {self.kind}: {item_id}")
        return self.items[item_id]


def manifest_provider(value: dict[str, Any]) -> str:
    """Read the explicit provider selected by a dataset preset."""

    provider = value.get("provider")
    if not isinstance(provider, str) or not provider:
        raise RecordError("dataset preset provider is unavailable")
    return provider
