from __future__ import annotations

from pathlib import Path

import pytest

from heatstressbench.framework.locking import LockUnavailableError, exclusive_file_lock


def test_exclusive_file_lock_rejects_contention(tmp_path: Path) -> None:
    path = tmp_path / "acquisition.lock"
    with (
        exclusive_file_lock(path),
        pytest.raises(LockUnavailableError),
        exclusive_file_lock(path),
    ):
        pass


def test_exclusive_file_lock_releases_after_exception(tmp_path: Path) -> None:
    path = tmp_path / "acquisition.lock"
    with pytest.raises(RuntimeError, match="failure"), exclusive_file_lock(path):
        raise RuntimeError("failure")

    with exclusive_file_lock(path):
        pass
