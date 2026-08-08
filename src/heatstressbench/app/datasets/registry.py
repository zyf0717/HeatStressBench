"""Closed dataset-provider registry for schema version 1."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ProviderDefinition:
    id: str
    executable: bool


PROVIDERS = {
    provider.id: provider
    for provider in (
        ProviderDefinition("csv", True),
        ProviderDefinition("era5", True),
        ProviderDefinition("generated", True),
        ProviderDefinition("nasa-power", True),
        ProviderDefinition("netcdf", False),
    )
}


def provider_ids() -> tuple[str, ...]:
    return tuple(sorted(PROVIDERS))
