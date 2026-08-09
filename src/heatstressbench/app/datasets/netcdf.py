"""Schema boundary for deferred NetCDF imports."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class NetCdfProviderConfig:
    path: Path
    variables: dict[str, str]
    dimensions: dict[str, str]


class NetCdfUnsupportedError(RuntimeError):
    pass


def prepare(_config: NetCdfProviderConfig) -> None:
    raise NetCdfUnsupportedError(
        "NetCDF input is defined by schema version 1 but is not executable in this release."
    )
