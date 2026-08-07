"""Explicit handler registries selected by resource manifests."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from heatstressbench.errors import RecordError

Handler = TypeVar("Handler")


@dataclass(frozen=True, slots=True)
class Registry(Generic[Handler]):
    kind: str
    handlers: Mapping[str, Handler]

    def resolve(self, handler_id: object) -> Handler:
        if not isinstance(handler_id, str) or handler_id not in self.handlers:
            raise RecordError(f"unknown {self.kind} handler: {handler_id}")
        return self.handlers[handler_id]


def manifest_handler(value: dict[str, Any]) -> str:
    """Read the explicit handler selected by a manifest."""

    handler = value.get("handler")
    if not isinstance(handler, str) or not handler:
        raise RecordError("manifest handler is unavailable")
    return handler
