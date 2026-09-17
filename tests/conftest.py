from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_production_gurs_download(monkeypatch):
    """Tests must supply a local raster or HTTP fixture, never acquire global data."""
    import urllib.request

    open_url = urllib.request.urlopen

    def guarded(request, *args, **kwargs):
        url = request.full_url if isinstance(request, urllib.request.Request) else request
        if isinstance(url, str) and url.startswith("https://zenodo.org/records/11160893/"):
            raise AssertionError("production GURS downloads are forbidden in tests")
        return open_url(request, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", guarded)


@pytest.fixture
def symlink_or_skip() -> Callable[[Path, Path], None]:
    def create(link: Path, target: Path) -> None:
        try:
            link.symlink_to(target)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                pytest.skip("Windows symlink privilege is unavailable")
            raise

    return create


@pytest.fixture(autouse=True)
def _adapter_runtime_imports(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).parents[1] / "src/heatstressbench/app/resources/adapter-shared")
    )
