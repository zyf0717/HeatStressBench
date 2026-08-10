"""Bounded, resumable execution of global ERA5 acquisition plans."""

from __future__ import annotations

import importlib.metadata
import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from heatstressbench.app.data.era5.core import RETRIEVAL_CLIENT
from heatstressbench.app.data.era5.global_source import (
    DATASET_ID,
    DEFAULT_DOWNLOAD_FREE_FLOOR,
    DEFAULT_MAXIMUM_ACTIVE_JOBS,
    DEFAULT_MAXIMUM_DOWNLOAD_ATTEMPTS,
    DEFAULT_MINIMUM_FREE_BYTES,
    DEFAULT_POLL_SECONDS,
    FORMAT_VERSION,
    REMOTE_STATES,
    Client,
    Era5DownloadRequest,
    Era5DownloadSummary,
    Remote,
    _request_record,
    _TransferError,
    _utc_now,
    acquisition_requests,
    validate_netcdf,
)
from heatstressbench.errors import BundleError
from heatstressbench.framework.locking import LockUnavailableError, exclusive_file_lock
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json_bytes,
    read_object,
    sha256_file,
    sha256_hex,
)


def _write_record(path: Path, record: dict[str, object]) -> None:
    atomic_write(path, canonical_json_bytes(record))


def _retrieval_client_version() -> str:
    try:
        return importlib.metadata.version(RETRIEVAL_CLIENT)
    except importlib.metadata.PackageNotFoundError:
        return "unavailable-at-acquisition"


def _default_client() -> Client:
    try:
        from ecmwf.datastores import Client as DatastoreClient
    except ImportError as error:
        raise BundleError("ERA5 acquisition requires the 'era5' extra") from error
    return DatastoreClient(maximum_tries=1, progress=False)


def _download(
    remote: Remote,
    output: Path,
    year: int,
    request: Era5DownloadRequest,
    validator: Callable[[Path, int, Era5DownloadRequest], dict[str, object]],
    download_free_floor: int,
) -> dict[str, object]:
    target = output / request.path
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(target.suffix + ".part")
    partial.unlink(missing_ok=True)
    free = shutil.disk_usage(output).free
    if free < download_free_floor:
        raise BundleError(f"ERA5 download free-space floor reached: {free} bytes")
    print(f"download {request.path} request_id={remote.request_id}", flush=True)
    try:
        remote.download(str(partial))
    except Exception as error:
        raise _TransferError(f"ERA5 result transfer failed: {request.path}") from error
    if not partial.is_file() or partial.stat().st_size == 0:
        raise BundleError(f"ERA5 download produced no file: {request.path}")
    validation = validator(partial, year, request)
    digest = sha256_file(partial)
    size = partial.stat().st_size
    os.replace(partial, target)
    print(f"complete {request.path} bytes={size} sha256={digest}", flush=True)
    return {
        "bytes": size,
        "completed_at_utc": _utc_now(),
        "group": request.group,
        "job_id": remote.request_id,
        "month": request.month,
        "path": request.path,
        "request_sha256": request.request_sha256,
        "sha256": digest,
        "validation": validation,
    }


def _recover_download(
    target: Path,
    year: int,
    request: Era5DownloadRequest,
    request_id: str,
    validator: Callable[[Path, int, Era5DownloadRequest], dict[str, object]],
) -> dict[str, object]:
    validation = validator(target, year, request)
    digest = sha256_file(target)
    size = target.stat().st_size
    print(f"recover {request.path} bytes={size} sha256={digest}", flush=True)
    return {
        "bytes": size,
        "completed_at_utc": _utc_now(),
        "group": request.group,
        "job_id": request_id,
        "month": request.month,
        "path": request.path,
        "request_sha256": request.request_sha256,
        "sha256": digest,
        "validation": validation,
    }


def _final_record(
    year: int,
    requests: tuple[Era5DownloadRequest, ...],
    artifacts: dict[str, dict[str, object]],
    request_bytes: bytes,
    started_at: str,
) -> dict[str, object]:
    valid_time_range = _request_record(year, requests)["valid_time_range"]
    return {
        "artifacts": [artifacts[request.path] for request in requests],
        "completed_at_utc": _utc_now(),
        "dataset": DATASET_ID,
        "format_version": FORMAT_VERSION,
        "grid": ["0.25", "0.25"],
        "request_count": len(requests),
        "requests_sha256": sha256_hex(request_bytes),
        "retrieval_client": {
            "name": RETRIEVAL_CLIENT,
            "version": _retrieval_client_version(),
        },
        "source": {
            "citation": "ERA5 hourly data on single levels from 1940 to present",
            "doi": "10.24381/cds.adbb2d47",
        },
        "started_at_utc": started_at,
        "total_bytes": sum(int(record["bytes"]) for record in artifacts.values()),
        "valid_time_range": valid_time_range,
    }


def _acquire_global_era5_locked(
    year: int,
    output: Path,
    *,
    months: frozenset[int] | None = None,
    maximum_active_jobs: int = DEFAULT_MAXIMUM_ACTIVE_JOBS,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    minimum_free_bytes: int = DEFAULT_MINIMUM_FREE_BYTES,
    download_free_floor: int = DEFAULT_DOWNLOAD_FREE_FLOOR,
    maximum_download_attempts: int = DEFAULT_MAXIMUM_DOWNLOAD_ATTEMPTS,
    client: Client | None = None,
    validator: Callable[[Path, int, Era5DownloadRequest], dict[str, object]] = validate_netcdf,
    sleeper: Callable[[float], None] = time.sleep,
) -> Era5DownloadSummary:
    """Acquire selected global ERA5 months with bounded asynchronous CDS jobs."""

    requests = acquisition_requests(year, months)
    by_path = {request.path: request for request in requests}
    request_record = _request_record(year, requests)
    request_bytes = canonical_json_bytes(request_record)
    requests_path = output / "requests.json"
    progress_path = output / "acquisition-progress.json"
    if not progress_path.exists():
        unexpected = {
            path.name
            for path in output.iterdir()
            if path.name not in {".download.lock", "requests.json"}
        }
        if unexpected:
            raise BundleError("ERA5 acquisition output is not empty or resumable")
    if requests_path.exists() and requests_path.read_bytes() != request_bytes:
        raise BundleError("existing ERA5 request manifest differs")
    if not requests_path.exists():
        atomic_write(requests_path, request_bytes)

    progress = (
        read_object(progress_path)
        if progress_path.exists()
        else {
            "artifacts": {},
            "dataset": DATASET_ID,
            "format_version": FORMAT_VERSION,
            "jobs": {},
            "started_at_utc": _utc_now(),
            "status": "running",
            "year": year,
        }
    )
    if progress.get("dataset") != DATASET_ID or progress.get("format_version") != FORMAT_VERSION:
        raise BundleError("existing ERA5 acquisition progress differs")
    progress_year = progress.get("year")
    if progress_year is None:
        # Accept the original standalone downloader state when its request
        # manifest is byte-identical, then promote it to the repository schema.
        progress["year"] = year
    elif progress_year != year:
        raise BundleError("existing ERA5 acquisition year differs")
    artifacts = progress.get("artifacts")
    jobs = progress.get("jobs")
    if not isinstance(artifacts, dict) or not isinstance(jobs, dict):
        raise BundleError("existing ERA5 acquisition progress is malformed")
    if not artifacts and shutil.disk_usage(output).free < minimum_free_bytes:
        raise BundleError("insufficient free space for ERA5 acquisition")

    for path, record in artifacts.items():
        if path not in by_path or not isinstance(record, dict):
            raise BundleError(f"ERA5 completed artifact state differs: {path}")
        target = output / path
        request = by_path[path]
        if (
            record.get("path") != path
            or record.get("group") != request.group
            or record.get("month") != request.month
            or record.get("request_sha256") != request.request_sha256
            or not target.is_file()
            or target.stat().st_size != record.get("bytes")
            or sha256_file(target) != record.get("sha256")
        ):
            raise BundleError(f"ERA5 completed artifact identity differs: {path}")
        validator(target, year, request)

    progress["status"] = "running"
    progress.pop("failure", None)
    _write_record(progress_path, progress)
    remote_client = (client or _default_client()) if len(artifacts) < len(requests) else client
    while len(artifacts) < len(requests):
        assert remote_client is not None
        for path, job in list(jobs.items()):
            if path not in by_path or not isinstance(job, dict):
                raise BundleError(f"ERA5 remote job state differs: {path}")
            request_id = job.get("request_id")
            if not isinstance(request_id, str) or not request_id:
                raise BundleError(f"ERA5 remote job identity differs: {path}")
            remote = remote_client.get_remote(request_id)
            status = str(remote.status)
            if status not in REMOTE_STATES:
                raise BundleError(f"ERA5 remote job status differs: {status}")
            if job.get("status") != status:
                job["status"] = status
                job["updated_at_utc"] = _utc_now()
                _write_record(progress_path, progress)
                print(f"remote {path} status={status} request_id={request_id}", flush=True)
            if status == "successful":
                request = by_path[path]
                target = output / path
                if target.is_file():
                    artifacts[path] = _recover_download(
                        target,
                        year,
                        request,
                        request_id,
                        validator,
                    )
                else:
                    try:
                        artifacts[path] = _download(
                            remote,
                            output,
                            year,
                            request,
                            validator,
                            download_free_floor,
                        )
                    except _TransferError as error:
                        failures = int(job.get("download_failure_count", 0)) + 1
                        job["download_failure_count"] = failures
                        job["download_failure_at_utc"] = _utc_now()
                        job["download_failure_type"] = type(error.__cause__).__name__
                        _write_record(progress_path, progress)
                        print(
                            f"retry {path} transfer_attempt={failures}/{maximum_download_attempts}",
                            flush=True,
                        )
                        if failures >= maximum_download_attempts:
                            progress["status"] = "failed"
                            progress["failure"] = {
                                "at_utc": _utc_now(),
                                "message": str(error),
                                "path": path,
                                "request_id": request_id,
                                "type": type(error.__cause__).__name__,
                            }
                            _write_record(progress_path, progress)
                            raise
                        continue
                del jobs[path]
                _write_record(progress_path, progress)
            elif status in {"failed", "rejected"}:
                progress["status"] = "failed"
                progress["failure"] = {
                    "at_utc": _utc_now(),
                    "message": str(remote.error),
                    "path": path,
                    "request_id": request_id,
                    "status": status,
                }
                _write_record(progress_path, progress)
                raise BundleError(f"ERA5 remote request {status}: {path}")

        while len(jobs) < maximum_active_jobs:
            pending = next(
                (
                    request
                    for request in requests
                    if request.path not in artifacts and request.path not in jobs
                ),
                None,
            )
            if pending is None:
                break
            try:
                remote = remote_client.submit(DATASET_ID, pending.payload)
            except Exception as error:
                progress["status"] = "failed"
                progress["failure"] = {
                    "at_utc": _utc_now(),
                    "message": str(error),
                    "path": pending.path,
                    "type": type(error).__name__,
                }
                _write_record(progress_path, progress)
                raise BundleError(f"ERA5 request submission failed: {pending.path}") from error
            jobs[pending.path] = {
                "request_id": remote.request_id,
                "status": str(remote.status),
                "submitted_at_utc": _utc_now(),
            }
            _write_record(progress_path, progress)
            print(
                f"submit {pending.path} status={remote.status} request_id={remote.request_id}",
                flush=True,
            )
        if len(artifacts) < len(requests):
            sleeper(poll_seconds)

    final = _final_record(
        year,
        requests,
        artifacts,  # type: ignore[arg-type]
        request_bytes,
        str(progress["started_at_utc"]),
    )
    _write_record(output / "acquisition.json", final)
    progress["completed_at_utc"] = final["completed_at_utc"]
    progress["status"] = "completed"
    _write_record(progress_path, progress)
    return Era5DownloadSummary(output, len(requests), int(final["total_bytes"]))


def acquire_global_era5(
    year: int,
    output: Path,
    *,
    months: frozenset[int] | None = None,
    maximum_active_jobs: int = DEFAULT_MAXIMUM_ACTIVE_JOBS,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    minimum_free_bytes: int = DEFAULT_MINIMUM_FREE_BYTES,
    download_free_floor: int = DEFAULT_DOWNLOAD_FREE_FLOOR,
    maximum_download_attempts: int = DEFAULT_MAXIMUM_DOWNLOAD_ATTEMPTS,
    client: Client | None = None,
    validator: Callable[[Path, int, Era5DownloadRequest], dict[str, object]] = validate_netcdf,
    sleeper: Callable[[float], None] = time.sleep,
) -> Era5DownloadSummary:
    """Acquire selected global ERA5 months under an exclusive output lock."""

    if not 1 <= maximum_active_jobs <= 10:
        raise BundleError("ERA5 maximum active jobs must be between 1 and 10")
    if maximum_download_attempts < 1:
        raise BundleError("ERA5 maximum download attempts must be positive")
    if poll_seconds < 0 or minimum_free_bytes < 0 or download_free_floor < 0:
        raise BundleError("ERA5 timing and free-space limits must be non-negative")
    resolved_output = output.expanduser()
    if resolved_output.is_symlink():
        raise BundleError(f"ERA5 acquisition output cannot be a symlink: {resolved_output}")
    resolved_output = resolved_output.resolve()
    if resolved_output.exists() and not resolved_output.is_dir():
        raise BundleError(f"ERA5 acquisition output is not a directory: {resolved_output}")
    resolved_output.mkdir(parents=True, exist_ok=True)
    try:
        with exclusive_file_lock(resolved_output / ".download.lock"):
            return _acquire_global_era5_locked(
                year,
                resolved_output,
                months=months,
                maximum_active_jobs=maximum_active_jobs,
                poll_seconds=poll_seconds,
                minimum_free_bytes=minimum_free_bytes,
                download_free_floor=download_free_floor,
                maximum_download_attempts=maximum_download_attempts,
                client=client,
                validator=validator,
                sleeper=sleeper,
            )
    except LockUnavailableError as error:
        raise BundleError("another ERA5 downloader holds the acquisition lock") from error
