"""Resumable global ERA5 single-level NetCDF acquisition."""

from __future__ import annotations

import argparse
import calendar
import importlib.metadata
import json
import os
import re
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from heatstressbench.app.data.era5 import (
    DATASET_ID,
    EXPECTED_UNITS,
    NETCDF_NAMES,
    RETRIEVAL_CLIENT,
    VARIABLES,
)
from heatstressbench.errors import BundleError, RecordError
from heatstressbench.framework.locking import LockUnavailableError, exclusive_file_lock
from heatstressbench.framework.records import (
    atomic_write,
    canonical_json_bytes,
    read_object,
    sha256_file,
    sha256_hex,
)

FORMAT_VERSION = 1
DEFAULT_MAXIMUM_ACTIVE_JOBS = 5
DEFAULT_POLL_SECONDS = 60
DEFAULT_MINIMUM_FREE_BYTES = 300 * 10**9
DEFAULT_DOWNLOAD_FREE_FLOOR = 50 * 10**9
DEFAULT_MAXIMUM_DOWNLOAD_ATTEMPTS = 4
REMOTE_STATES = {"accepted", "running", "successful", "failed", "rejected"}
TIME_VARIABLES = {
    "instantaneous": VARIABLES["instantaneous"],
    "accumulated": VARIABLES["accumulated"],
}


class Remote(Protocol):
    request_id: str
    status: str
    error: object

    def download(self, target: str) -> str: ...


class Client(Protocol):
    def submit(self, collection_id: str, request: dict[str, object]) -> Remote: ...

    def get_remote(self, request_id: str) -> Remote: ...


class _TransferError(BundleError):
    """A completed remote result failed during local transfer."""


@dataclass(frozen=True, slots=True)
class Era5DownloadRequest:
    group: str
    month: int | None
    path: str
    payload: dict[str, object]
    request_sha256: str

    def record(self) -> dict[str, object]:
        return {
            "group": self.group,
            "month": self.month,
            "path": self.path,
            "payload": self.payload,
            "request_sha256": self.request_sha256,
        }


@dataclass(frozen=True, slots=True)
class Era5DownloadSummary:
    output: Path
    request_count: int
    total_bytes: int


@dataclass(frozen=True, slots=True)
class VerifiedEra5Acquisition:
    root: Path
    year: int
    acquisition_sha256: str
    total_bytes: int
    artifacts: dict[str, Path]


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _days(year: int, month: int) -> list[str]:
    return [f"{day:02d}" for day in range(1, calendar.monthrange(year, month)[1] + 1)]


def _request(
    group: str, month: int | None, path: str, payload: dict[str, object]
) -> Era5DownloadRequest:
    return Era5DownloadRequest(
        group,
        month,
        path,
        payload,
        sha256_hex(canonical_json_bytes(payload)),
    )


def acquisition_requests(year: int) -> tuple[Era5DownloadRequest, ...]:
    """Return the static mask and 24 monthly global requests for one year."""

    if year < 1940:
        raise BundleError("ERA5 acquisition year must be 1940 or later")
    times = [f"{hour:02d}:00" for hour in range(24)]
    result = [
        _request(
            "land-sea-mask",
            None,
            "raw/static/land-sea-mask.nc",
            {
                "data_format": "netcdf",
                "day": ["01"],
                "download_format": "unarchived",
                "month": ["01"],
                "product_type": ["reanalysis"],
                "time": ["00:00"],
                "variable": ["land_sea_mask"],
                "year": [str(year)],
            },
        )
    ]
    for month in range(1, 13):
        for group, variables in TIME_VARIABLES.items():
            result.append(
                _request(
                    group,
                    month,
                    f"raw/{year}/{month:02d}/{group}.nc",
                    {
                        "data_format": "netcdf",
                        "day": _days(year, month),
                        "download_format": "unarchived",
                        "month": [f"{month:02d}"],
                        "product_type": ["reanalysis"],
                        "time": times,
                        "variable": list(variables),
                        "year": [str(year)],
                    },
                )
            )
    return tuple(result)


def expected_times(year: int, request: Era5DownloadRequest) -> tuple[str, ...]:
    if request.group == "land-sea-mask":
        return (f"{year}-01-01T00:00:00Z",)
    assert request.month is not None
    return tuple(
        f"{year}-{request.month:02d}-{day}T{hour:02d}:00:00Z"
        for day in _days(year, request.month)
        for hour in range(24)
    )


def _time_text(value: object) -> str:
    try:
        return (
            f"{int(value.year):04d}-{int(value.month):02d}-{int(value.day):02d}T"
            f"{int(value.hour):02d}:{int(value.minute):02d}:{int(value.second):02d}Z"
        )
    except (AttributeError, TypeError, ValueError) as error:
        raise BundleError("ERA5 NetCDF time coordinate is malformed") from error


def validate_netcdf(path: Path, year: int, request: Era5DownloadRequest) -> dict[str, object]:
    """Validate one downloaded response without loading monthly arrays."""

    try:
        import netCDF4
        import numpy as np
    except ImportError as error:
        raise BundleError("ERA5 download validation requires the 'era5' extra") from error

    names = tuple(NETCDF_NAMES[item] for item in VARIABLES[request.group])
    wanted_times = expected_times(year, request)
    try:
        dataset_context = netCDF4.Dataset(path, "r")
    except OSError as error:
        raise BundleError(f"ERA5 NetCDF is unreadable: {path}") from error
    with dataset_context as dataset:
        time_name = (
            "valid_time"
            if "valid_time" in dataset.variables
            else "time"
            if "time" in dataset.variables
            else None
        )
        if time_name is None:
            raise BundleError(f"ERA5 time coordinate is unavailable: {path}")
        latitude = np.asarray(dataset.variables["latitude"][:], dtype=np.float64)
        longitude = np.asarray(dataset.variables["longitude"][:], dtype=np.float64)
        if (
            latitude.shape != (721,)
            or not np.allclose(np.diff(latitude), -0.25)
            or not np.isclose(latitude[0], 90)
            or not np.isclose(latitude[-1], -90)
        ):
            raise BundleError(f"ERA5 latitude grid differs: {path}")
        if (
            longitude.shape != (1440,)
            or not np.allclose(np.diff(longitude), 0.25)
            or not np.isclose(longitude[-1] - longitude[0], 359.75)
        ):
            raise BundleError(f"ERA5 longitude grid differs: {path}")
        time_variable = dataset.variables[time_name]
        try:
            converted = netCDF4.num2date(
                time_variable[:],
                units=time_variable.units,
                calendar=getattr(time_variable, "calendar", "standard"),
                only_use_cftime_datetimes=True,
            )
        except (AttributeError, TypeError, ValueError) as error:
            raise BundleError(f"ERA5 time metadata differs: {path}") from error
        observed_times = tuple(_time_text(value) for value in converted)
        if observed_times != wanted_times:
            raise BundleError(f"ERA5 time coverage differs: {path}")
        chunking: dict[str, object] = {}
        for name in names:
            if name not in dataset.variables:
                raise BundleError(f"ERA5 variable is unavailable: {name}")
            variable = dataset.variables[name]
            if variable.shape != (len(wanted_times), 721, 1440):
                raise BundleError(f"ERA5 variable shape differs: {name}")
            if str(getattr(variable, "units", "")) not in EXPECTED_UNITS[name]:
                raise BundleError(f"ERA5 variable units differ: {name}")
            if request.group == "land-sea-mask":
                values = np.ma.asarray(variable[0, :, :], dtype=np.float64).compressed()
                if (
                    values.size != 721 * 1440
                    or not np.isfinite(values).all()
                    or bool(((values < 0) | (values > 1)).any())
                ):
                    raise BundleError("ERA5 land-sea mask values differ")
            else:
                samples = np.ma.asarray(
                    [variable[0, 0, 0], variable[-1, -1, -1]], dtype=np.float64
                ).compressed()
                if samples.size and not np.isfinite(samples).all():
                    raise BundleError(f"ERA5 variable contains a non-finite sample: {name}")
            chunks = variable.chunking()
            chunking[name] = chunks if isinstance(chunks, str) else list(chunks)
    return {
        "chunking": chunking,
        "latitude_count": 721,
        "longitude_count": 1440,
        "time_count": len(wanted_times),
        "time_first": wanted_times[0],
        "time_last": wanted_times[-1],
        "variables": list(names),
    }


def _request_record(year: int, requests: tuple[Era5DownloadRequest, ...]) -> dict[str, object]:
    return {
        "dataset": DATASET_ID,
        "format_version": FORMAT_VERSION,
        "grid": ["0.25", "0.25"],
        "request_count": len(requests),
        "requests": [request.record() for request in requests],
        "valid_time_range": [
            f"{year}-01-01T00:00:00Z",
            f"{year}-12-31T23:00:00Z",
        ],
    }


def verify_global_era5_acquisition(
    root: Path,
    *,
    validator: Callable[[Path, int, Era5DownloadRequest], dict[str, object]] = validate_netcdf,
) -> VerifiedEra5Acquisition:
    """Verify a completed full-year acquisition and every declared NetCDF artifact."""

    if root.is_symlink():
        raise BundleError(f"ERA5 acquisition root cannot be a symlink: {root}")
    root = root.resolve()
    acquisition_path = root / "acquisition.json"
    progress_path = root / "acquisition-progress.json"
    requests_path = root / "requests.json"
    try:
        acquisition = read_object(acquisition_path)
        progress = read_object(progress_path)
        request_record = read_object(requests_path)
    except (OSError, RecordError) as error:
        raise BundleError(f"ERA5 acquisition records are invalid: {root}") from error
    for path, record in (
        (acquisition_path, acquisition),
        (progress_path, progress),
        (requests_path, request_record),
    ):
        if path.read_bytes() != canonical_json_bytes(record):
            raise BundleError(f"ERA5 acquisition record is not canonical JSON: {path.name}")
    expected_keys = {
        "artifacts",
        "completed_at_utc",
        "dataset",
        "format_version",
        "grid",
        "request_count",
        "requests_sha256",
        "retrieval_client",
        "source",
        "started_at_utc",
        "total_bytes",
        "valid_time_range",
    }
    time_range = acquisition.get("valid_time_range")
    match = (
        re.fullmatch(r"(\d{4})-01-01T00:00:00Z", str(time_range[0]))
        if isinstance(time_range, list) and len(time_range) == 2
        else None
    )
    if (
        set(acquisition) != expected_keys
        or acquisition.get("dataset") != DATASET_ID
        or acquisition.get("format_version") != FORMAT_VERSION
        or acquisition.get("grid") != ["0.25", "0.25"]
        or match is None
        or time_range[1] != f"{match.group(1)}-12-31T23:00:00Z"
    ):
        raise BundleError("ERA5 acquisition identity differs")
    year = int(match.group(1))
    requests = acquisition_requests(year)
    expected_request_record = _request_record(year, requests)
    request_bytes = canonical_json_bytes(expected_request_record)
    if (
        request_record != expected_request_record
        or acquisition.get("requests_sha256") != sha256_hex(request_bytes)
        or acquisition.get("request_count") != len(requests)
    ):
        raise BundleError("ERA5 acquisition request identity differs")
    records = acquisition.get("artifacts")
    progress_artifacts = progress.get("artifacts")
    if (
        not isinstance(records, list)
        or len(records) != len(requests)
        or not isinstance(progress_artifacts, dict)
        or progress.get("dataset") != DATASET_ID
        or progress.get("format_version") != FORMAT_VERSION
        or progress.get("year") != year
        or progress.get("status") != "completed"
        or progress.get("jobs") != {}
    ):
        raise BundleError("ERA5 acquisition completion state differs")
    paths: dict[str, Path] = {}
    total_bytes = 0
    artifact_keys = {
        "bytes",
        "completed_at_utc",
        "group",
        "job_id",
        "month",
        "path",
        "request_sha256",
        "sha256",
        "validation",
    }
    for request, record in zip(requests, records, strict=True):
        if (
            not isinstance(record, dict)
            or set(record) != artifact_keys
            or record.get("path") != request.path
            or record.get("group") != request.group
            or record.get("month") != request.month
            or record.get("request_sha256") != request.request_sha256
            or progress_artifacts.get(request.path) != record
            or not isinstance(record.get("bytes"), int)
            or isinstance(record.get("bytes"), bool)
            or int(record["bytes"]) < 1
            or not isinstance(record.get("sha256"), str)
        ):
            raise BundleError(f"ERA5 acquisition artifact record differs: {request.path}")
        path = root / request.path
        if (
            not path.is_file()
            or path.stat().st_size != record["bytes"]
            or sha256_file(path) != record["sha256"]
            or validator(path, year, request) != record.get("validation")
        ):
            raise BundleError(f"ERA5 acquisition artifact differs: {request.path}")
        paths[request.path] = path
        total_bytes += int(record["bytes"])
    if total_bytes != acquisition.get("total_bytes"):
        raise BundleError("ERA5 acquisition total byte count differs")
    return VerifiedEra5Acquisition(
        root,
        year,
        sha256_file(acquisition_path),
        total_bytes,
        paths,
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
        "valid_time_range": [
            f"{year}-01-01T00:00:00Z",
            f"{year}-12-31T23:00:00Z",
        ],
    }


def _acquire_global_era5_locked(
    year: int,
    output: Path,
    *,
    maximum_active_jobs: int = DEFAULT_MAXIMUM_ACTIVE_JOBS,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    minimum_free_bytes: int = DEFAULT_MINIMUM_FREE_BYTES,
    download_free_floor: int = DEFAULT_DOWNLOAD_FREE_FLOOR,
    maximum_download_attempts: int = DEFAULT_MAXIMUM_DOWNLOAD_ATTEMPTS,
    client: Client | None = None,
    validator: Callable[[Path, int, Era5DownloadRequest], dict[str, object]] = validate_netcdf,
    sleeper: Callable[[float], None] = time.sleep,
) -> Era5DownloadSummary:
    """Acquire one full global year with bounded asynchronous CDS jobs."""

    requests = acquisition_requests(year)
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
    maximum_active_jobs: int = DEFAULT_MAXIMUM_ACTIVE_JOBS,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    minimum_free_bytes: int = DEFAULT_MINIMUM_FREE_BYTES,
    download_free_floor: int = DEFAULT_DOWNLOAD_FREE_FLOOR,
    maximum_download_attempts: int = DEFAULT_MAXIMUM_DOWNLOAD_ATTEMPTS,
    client: Client | None = None,
    validator: Callable[[Path, int, Era5DownloadRequest], dict[str, object]] = validate_netcdf,
    sleeper: Callable[[float], None] = time.sleep,
) -> Era5DownloadSummary:
    """Acquire one full global year under an exclusive output lock."""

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


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="hsb-era5-download")
    result.add_argument("year", type=int)
    result.add_argument("output", type=Path)
    result.add_argument(
        "--max-active-jobs", type=int, default=DEFAULT_MAXIMUM_ACTIVE_JOBS, metavar="N"
    )
    result.add_argument("--poll-seconds", type=float, default=DEFAULT_POLL_SECONDS, metavar="N")
    result.add_argument(
        "--minimum-free-gb",
        type=int,
        default=DEFAULT_MINIMUM_FREE_BYTES // 10**9,
        metavar="N",
    )
    result.add_argument(
        "--download-free-floor-gb",
        type=int,
        default=DEFAULT_DOWNLOAD_FREE_FLOOR // 10**9,
        metavar="N",
    )
    result.add_argument(
        "--max-download-attempts",
        type=int,
        default=DEFAULT_MAXIMUM_DOWNLOAD_ATTEMPTS,
        metavar="N",
    )
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        summary = acquire_global_era5(
            args.year,
            args.output,
            maximum_active_jobs=args.max_active_jobs,
            poll_seconds=args.poll_seconds,
            minimum_free_bytes=args.minimum_free_gb * 10**9,
            download_free_floor=args.download_free_floor_gb * 10**9,
            maximum_download_attempts=args.max_download_attempts,
        )
    except (BundleError, OSError, ValueError) as error:
        print(f"hsb-era5-download: {error}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "output": str(summary.output),
                "request_count": summary.request_count,
                "total_bytes": summary.total_bytes,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
