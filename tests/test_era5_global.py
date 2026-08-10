from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from heatstressbench.app.data.era5 import global_source
from heatstressbench.app.data.era5.global_source import (
    Era5DownloadRequest,
    acquire_global_era5,
    acquire_global_era5_range,
    acquisition_content_id,
    acquisition_requests,
    expected_times,
    verify_global_era5_acquisition,
)
from heatstressbench.errors import BundleError
from heatstressbench.framework.locking import exclusive_file_lock


def test_acquisition_rejects_concurrent_writer(tmp_path: Path) -> None:
    tmp_path.mkdir(exist_ok=True)
    with (
        exclusive_file_lock(tmp_path / ".download.lock"),
        pytest.raises(BundleError, match="another ERA5 downloader"),
    ):
        acquire_global_era5(2025, tmp_path)


def test_requests_cover_full_common_and_leap_years() -> None:
    common = acquisition_requests(2025)
    leap = acquisition_requests(2024)
    assert len(common) == len(leap) == 25
    assert common[0].path == "raw/static/land-sea-mask.nc"
    assert common[1].path == "raw/2025/01/instantaneous.nc"
    assert common[-1].path == "raw/2025/12/accumulated.nc"
    assert "area" not in common[1].payload
    assert sum(len(expected_times(2025, request)) for request in common[1::2]) == 8760
    assert sum(len(expected_times(2024, request)) for request in leap[1::2]) == 8784
    assert len(common[3].payload["day"]) == 28  # type: ignore[arg-type]
    assert len(leap[3].payload["day"]) == 29  # type: ignore[arg-type]


def test_requests_support_any_available_month() -> None:
    requests = acquisition_requests(1940, frozenset({2}))
    assert [request.path for request in requests] == [
        "raw/static/land-sea-mask.nc",
        "raw/1940/02/instantaneous.nc",
        "raw/1940/02/accumulated.nc",
    ]
    with pytest.raises(BundleError, match="1940 or later"):
        acquisition_requests(1939, frozenset({12}))


class _Remote:
    error = None

    def __init__(self, client: _Client, request_id: str, status: str) -> None:
        self.client = client
        self.request_id = request_id
        self.status = status

    def download(self, target: str) -> str:
        attempts = self.client.download_attempts.get(self.request_id, 0) + 1
        self.client.download_attempts[self.request_id] = attempts
        Path(target).write_bytes(self.request_id.encode("ascii"))
        if self.request_id == "request-01" and attempts == 1:
            raise ConnectionError("simulated interrupted transfer")
        self.client.outstanding.remove(self.request_id)
        return target


class _Client:
    def __init__(self) -> None:
        self.counter = 0
        self.maximum_outstanding = 0
        self.outstanding: set[str] = set()
        self.download_attempts: dict[str, int] = {}

    def submit(self, _collection_id: str, _request: dict[str, object]) -> _Remote:
        self.counter += 1
        request_id = f"request-{self.counter:02d}"
        self.outstanding.add(request_id)
        self.maximum_outstanding = max(self.maximum_outstanding, len(self.outstanding))
        return _Remote(self, request_id, "accepted")

    def get_remote(self, request_id: str) -> _Remote:
        assert request_id in self.outstanding
        return _Remote(self, request_id, "successful")


def _validate(path: Path, _year: int, request: Era5DownloadRequest) -> dict[str, object]:
    assert path.is_file()
    return {"group": request.group}


class _RecoveryRemote:
    error = None
    status = "successful"

    def __init__(self, request_id: str) -> None:
        self.request_id = request_id

    def download(self, _target: str) -> str:
        raise AssertionError("finalized orphan must not be downloaded again")


class _RecoveryClient:
    def __init__(self, request_id: str) -> None:
        self.request_id = request_id
        self.counter = 0

    def submit(self, _collection_id: str, _request: dict[str, object]) -> _RecoveryRemote:
        self.counter += 1
        raise AssertionError("no new request should be submitted")

    def get_remote(self, request_id: str) -> _RecoveryRemote:
        assert request_id == self.request_id
        return _RecoveryRemote(request_id)


def test_acquisition_is_bounded_checkpointed_and_resumable(tmp_path: Path) -> None:
    client = _Client()
    sleeps: list[float] = []
    result = acquire_global_era5(
        2025,
        tmp_path,
        maximum_active_jobs=2,
        poll_seconds=0,
        minimum_free_bytes=0,
        download_free_floor=0,
        client=client,
        validator=_validate,
        sleeper=sleeps.append,
    )
    assert result.request_count == 25
    assert client.counter == 25
    assert client.maximum_outstanding == 2
    assert client.download_attempts["request-01"] == 2
    assert sleeps
    progress = json.loads((tmp_path / "acquisition-progress.json").read_text())
    acquisition = json.loads((tmp_path / "acquisition.json").read_text())
    assert progress["status"] == "completed"
    assert progress["jobs"] == {}
    assert len(progress["artifacts"]) == 25
    assert acquisition["request_count"] == 25
    verified = verify_global_era5_acquisition(tmp_path, validator=_validate)
    assert verified.year == 2025
    assert verified.total_bytes == result.total_bytes
    assert len(verified.artifacts) == 25

    orphan_path = "raw/2025/12/accumulated.nc"
    orphan = progress["artifacts"].pop(orphan_path)
    progress["jobs"][orphan_path] = {
        "request_id": orphan["job_id"],
        "status": "running",
    }
    progress.pop("year")
    (tmp_path / "acquisition-progress.json").write_text(json.dumps(progress), encoding="utf-8")
    resumed_client = _RecoveryClient(orphan["job_id"])
    resumed = acquire_global_era5(
        2025,
        tmp_path,
        minimum_free_bytes=0,
        download_free_floor=0,
        client=resumed_client,
        validator=_validate,
        sleeper=lambda _: None,
    )
    assert resumed.total_bytes == result.total_bytes
    assert resumed_client.counter == 0


def test_cross_year_month_range_is_composed_and_verified(tmp_path: Path) -> None:
    client = _Client()
    result = acquire_global_era5_range(
        date(2024, 12, 1),
        date(2025, 1, 31),
        tmp_path,
        maximum_active_jobs=2,
        poll_seconds=0,
        minimum_free_bytes=0,
        download_free_floor=0,
        client=client,
        validator=_validate,
        sleeper=lambda _: None,
    )
    verified = verify_global_era5_acquisition(tmp_path, validator=_validate)

    assert result.request_count == 6
    assert verified.periods == frozenset({(2024, 12), (2025, 1)})
    assert set(verified.artifacts) == {
        "raw/static/land-sea-mask.nc",
        "raw/2024/12/instantaneous.nc",
        "raw/2024/12/accumulated.nc",
        "raw/2025/01/instantaneous.nc",
        "raw/2025/01/accumulated.nc",
    }


def test_acquisition_content_id_ignores_location_and_session_metadata() -> None:
    artifact = {
        "bytes": 17,
        "completed_at_utc": "2025-01-01T00:00:00Z",
        "job_id": "first-job",
        "path": "raw/2025/01/instantaneous.nc",
        "request_sha256": "a" * 64,
        "sha256": "b" * 64,
    }
    relocated = {
        **artifact,
        "completed_at_utc": "2026-02-03T04:05:06Z",
        "job_id": "second-job",
    }

    assert acquisition_content_id(2025, [artifact]) == acquisition_content_id(2025, [relocated])
    assert acquisition_content_id(2025, [artifact]) != acquisition_content_id(
        2025, [{**artifact, "sha256": "c" * 64}]
    )


def test_selected_month_verification_reads_only_required_payloads(
    tmp_path: Path, monkeypatch
) -> None:
    acquire_global_era5(
        2025,
        tmp_path,
        maximum_active_jobs=2,
        poll_seconds=0,
        minimum_free_bytes=0,
        download_free_floor=0,
        client=_Client(),
        validator=_validate,
        sleeper=lambda _: None,
    )
    hashed: list[str] = []
    validated: list[str] = []
    original_sha256_file = global_source.sha256_file

    def track_hash(path: Path) -> str:
        hashed.append(path.relative_to(tmp_path).as_posix())
        return original_sha256_file(path)

    def track_validation(path: Path, year: int, request: Era5DownloadRequest) -> dict[str, object]:
        validated.append(request.path)
        return _validate(path, year, request)

    monkeypatch.setattr(global_source, "sha256_file", track_hash)

    verified = verify_global_era5_acquisition(
        tmp_path, months=frozenset({1}), validator=track_validation
    )

    selected = {
        "raw/static/land-sea-mask.nc",
        "raw/2025/01/instantaneous.nc",
        "raw/2025/01/accumulated.nc",
    }
    assert set(validated) == selected
    assert set(hashed) == {*selected, "acquisition.json"}
    assert len(verified.artifacts) == 25
