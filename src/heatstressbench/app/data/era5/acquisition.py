"""Resumable acquisition and verification for the ERA5 pilot source."""

from __future__ import annotations

import importlib.metadata
import json
import shutil
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from heatstressbench.app.data.era5.core import (
    DATASET_ID,
    PROFILE_ID,
    RETRIEVAL_CLIENT,
    Era5AcquisitionSummary,
    Era5Profile,
    _request_bytes,
    _Retriever,
    era5_requests,
    load_source_profile,
    request_record,
)
from heatstressbench.errors import BundleError
from heatstressbench.framework.records import canonical_json_bytes, sha256_file, sha256_hex


def _utc_text(value: datetime | None = None) -> str:
    instant = value or datetime.now(UTC).replace(microsecond=0)
    if instant.tzinfo is None or instant.utcoffset() != timedelta(0) or instant.microsecond:
        raise BundleError("ERA5 timestamp must be a whole-second UTC instant")
    return instant.strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_retriever() -> _Retriever:
    try:
        from ecmwf.datastores import Client
    except ImportError as error:
        raise BundleError("ERA5 acquisition requires the 'era5' optional dependency") from error
    client = Client(maximum_tries=1, progress=False)

    def retrieve(dataset: str, request: dict[str, object], target: Path) -> object:
        remote = client.submit(dataset, request)
        remote.download(str(target))
        return remote

    return retrieve


def _transient(error: BaseException) -> bool:
    status = getattr(error, "status_code", None) or getattr(error, "code", None)
    return isinstance(error, (ConnectionError, TimeoutError, OSError)) or status in {
        429,
        500,
        502,
        503,
        504,
    }


def _job_identifier(result: object) -> str | None:
    for attribute in ("request_id", "job_id", "id"):
        value = getattr(result, attribute, None)
        if (
            isinstance(value, str)
            and value
            and not any(token in value.lower() for token in ("key", "token"))
        ):
            return value
    return None


def acquire_era5(
    profile_path: Path,
    output: Path,
    *,
    retriever: _Retriever | None = None,
    clock: Callable[[], datetime] | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> Era5AcquisitionSummary:
    """Atomically acquire all nine pilot responses with bounded retries."""

    profile = load_source_profile(profile_path)
    output = output.expanduser().resolve()
    if output.exists() or output.is_symlink():
        raise BundleError(f"ERA5 acquisition output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    raw = temporary / "raw"
    raw.mkdir()
    now = clock or (lambda: datetime.now(UTC).replace(microsecond=0))
    retrieve = retriever or _default_retriever()
    started = _utc_text(now())
    artifacts: list[dict[str, object]] = []
    try:
        requests_payload = request_record(profile)
        requests_bytes = _request_bytes(requests_payload)
        (temporary / "requests.json").write_bytes(requests_bytes)
        for specification in era5_requests(profile):
            target = raw / specification.filename
            result: object | None = None
            retries = 0
            for attempt, delay in enumerate((0, 1, 2, 4), start=1):
                if delay:
                    sleeper(delay)
                try:
                    result = retrieve(DATASET_ID, specification.payload, target)
                    break
                except Exception as error:
                    if attempt == 4 or not _transient(error):
                        raise BundleError(
                            f"ERA5 request failed: {specification.region_id}/{specification.group_id}"
                        ) from error
                    retries += 1
            if not target.is_file() or target.is_symlink() or target.stat().st_size == 0:
                raise BundleError(
                    f"ERA5 request returned no regular file: {specification.region_id}/"
                    f"{specification.group_id}"
                )
            artifacts.append(
                {
                    "bytes": target.stat().st_size,
                    "filename": f"raw/{specification.filename}",
                    "group_id": specification.group_id,
                    "job_id": _job_identifier(result),
                    "region_id": specification.region_id,
                    "request_sha256": specification.sha256,
                    "retry_count": retries,
                    "sha256": sha256_file(target),
                    "status": "complete",
                }
            )
        acquisition = {
            "artifacts": artifacts,
            "completed_at_utc": _utc_text(now()),
            "dataset": DATASET_ID,
            "format_version": 1,
            "profile_id": PROFILE_ID,
            "profile_sha256": profile.sha256,
            "request_count": len(artifacts),
            "requests_sha256": sha256_hex(requests_bytes),
            "retrieval_client": {
                "name": RETRIEVAL_CLIENT,
                "version": importlib.metadata.version(RETRIEVAL_CLIENT),
            },
            "source": {
                "citation": "ERA5 hourly data on single levels from 1940 to present",
                "doi": "10.24381/cds.adbb2d47",
            },
            "started_at_utc": started,
        }
        acquisition_bytes = canonical_json_bytes(acquisition)
        (temporary / "acquisition.json").write_bytes(acquisition_bytes)
        temporary.replace(output)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return Era5AcquisitionSummary(
        output,
        PROFILE_ID,
        len(artifacts),
        sha256_hex(acquisition_bytes),
    )


def _load_canonical_record(path: Path, description: str) -> tuple[dict[str, object], bytes]:
    try:
        content = path.read_bytes()
        record = json.loads(content)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError(f"{description} is malformed: {path}") from error
    if not isinstance(record, dict) or content != canonical_json_bytes(record):
        raise BundleError(f"{description} is not canonical JSON: {path}")
    return record, content


def _load_request_record(path: Path) -> tuple[dict[str, object], bytes]:
    try:
        content = path.read_bytes()
        record = json.loads(content)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BundleError(f"ERA5 request record is malformed: {path}") from error
    if not isinstance(record, dict) or content != _request_bytes(record):
        raise BundleError(f"ERA5 request record is not canonical JSON: {path}")
    return record, content


def verify_acquisition(root: Path, profile: Era5Profile) -> tuple[dict[str, object], bytes]:
    root = root.resolve()
    requests_data, requests_bytes = _load_request_record(root / "requests.json")
    acquisition, acquisition_bytes = _load_canonical_record(
        root / "acquisition.json", "ERA5 acquisition record"
    )
    expected_requests = request_record(profile)
    recorded_profile_sha256 = requests_data.get("profile_sha256")
    requests_without_profile = dict(requests_data)
    expected_without_profile = dict(expected_requests)
    requests_without_profile.pop("profile_sha256", None)
    expected_without_profile.pop("profile_sha256", None)
    if (
        not isinstance(recorded_profile_sha256, str)
        or len(recorded_profile_sha256) != 64
        or requests_without_profile != expected_without_profile
    ):
        raise BundleError("ERA5 acquisition requests differ from the source profile")
    required = {
        "artifacts",
        "completed_at_utc",
        "dataset",
        "format_version",
        "profile_id",
        "profile_sha256",
        "request_count",
        "requests_sha256",
        "retrieval_client",
        "source",
        "started_at_utc",
    }
    if set(acquisition) != required or any(
        (
            acquisition.get("format_version") != 1,
            acquisition.get("dataset") != DATASET_ID,
            acquisition.get("profile_id") != PROFILE_ID,
            acquisition.get("profile_sha256") != recorded_profile_sha256,
            acquisition.get("request_count") != 9,
            acquisition.get("requests_sha256") != sha256_hex(requests_bytes),
        )
    ):
        raise BundleError("ERA5 acquisition identity differs")
    retrieval_client = acquisition.get("retrieval_client")
    if (
        not isinstance(retrieval_client, dict)
        or set(retrieval_client) != {"name", "version"}
        or retrieval_client.get("name") != RETRIEVAL_CLIENT
        or not isinstance(retrieval_client.get("version"), str)
        or not retrieval_client["version"]
    ):
        raise BundleError("ERA5 retrieval client identity differs")
    artifacts = acquisition.get("artifacts")
    expected = era5_requests(profile)
    if not isinstance(artifacts, list) or len(artifacts) != len(expected):
        raise BundleError("ERA5 acquisition artifact count differs")
    declared: set[Path] = set()
    for record, request in zip(artifacts, expected, strict=True):
        if not isinstance(record, dict):
            raise BundleError("ERA5 acquisition artifact record is malformed")
        path = (root / str(record.get("filename"))).resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise BundleError("ERA5 acquisition path escapes its root") from error
        if (
            record.get("filename") != f"raw/{request.filename}"
            or record.get("region_id") != request.region_id
            or record.get("group_id") != request.group_id
            or record.get("request_sha256") != request.sha256
            or record.get("status") != "complete"
            or not isinstance(record.get("retry_count"), int)
            or not path.is_file()
            or path.is_symlink()
            or record.get("bytes") != path.stat().st_size
            or record.get("sha256") != sha256_file(path)
        ):
            raise BundleError(f"ERA5 raw artifact differs: {request.filename}")
        declared.add(path)
    actual = {path.resolve() for path in (root / "raw").iterdir() if path.is_file()}
    if actual != declared:
        raise BundleError("ERA5 raw artifact inventory differs")
    return acquisition, acquisition_bytes
