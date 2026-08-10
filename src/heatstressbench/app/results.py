"""Run result stores selected by dataset adapters."""

from __future__ import annotations

import csv
import shutil
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter_ns
from typing import Protocol

from heatstressbench.errors import RunError
from heatstressbench.framework.records import read_object, sha256_file


def _csv_identity(
    output: Path,
    workload: Path,
    *,
    target: str,
    cycles: int,
    configuration_sha256: str,
    image_id: str | None,
    operational_timings_ns: dict[str, int] | None = None,
) -> dict[str, object]:
    from heatstressbench.app.analysis.results import read_results

    entries = list(output.iterdir())
    filenames = {entry.name for entry in entries}
    if (
        any(entry.is_symlink() or not entry.is_file() for entry in entries)
        or not {
            "result-manifest.json",
            "results.csv",
        }
        <= filenames
        or not filenames
        <= {
            "diagnostics.csv",
            "result-manifest.json",
            "results.csv",
        }
    ):
        raise RunError(f"run result artifact set differs: {target}")
    try:
        with workload.open(encoding="ascii", newline="") as stream:
            source_ids = [row["row_id"] for row in csv.DictReader(stream)]
    except (OSError, UnicodeDecodeError, csv.Error, KeyError) as error:
        raise RunError(f"run workload identities are malformed: {target}") from error
    if not source_ids or len(set(source_ids)) != len(source_ids):
        raise RunError(f"run workload identities differ: {target}")
    try:
        rows = read_results(output)
    except RunError as error:
        raise RunError(f"run result CSV is invalid: {target}") from error
    expected = [
        (cycle, row_id, ordinal)
        for cycle in range(1, cycles + 1)
        for ordinal, row_id in enumerate(source_ids, start=1)
    ]
    if [(row.cycle_ordinal, row.row_id, row.row_ordinal) for row in rows] != expected:
        raise RunError(f"run result coverage differs: {target}")
    manifest = read_object(output / "result-manifest.json")
    if (
        manifest.get("target_id") != target
        or manifest.get("cycles") != cycles
        or manifest.get("result_rows") != len(expected)
        or manifest.get("run_configuration_sha256") != configuration_sha256
        or manifest.get("image_id") not in {None, image_id}
    ):
        raise RunError(f"run result identity differs: {target}")
    def digest(path: Path) -> str:
        started = perf_counter_ns()
        value = sha256_file(path)
        if operational_timings_ns is not None:
            operational_timings_ns["hashing_ns"] = (
                operational_timings_ns.get("hashing_ns", 0) + perf_counter_ns() - started
            )
        return value

    result: dict[str, object] = {
        "manifest_path": "result-manifest.json",
        "manifest_sha256": digest(output / "result-manifest.json"),
        "results_path": "results.csv",
        "results_sha256": digest(output / "results.csv"),
        "statuses": dict(sorted(Counter(row.status for row in rows).items())),
    }
    diagnostics = output / "diagnostics.csv"
    if diagnostics.is_file():
        diagnostics_digest = digest(diagnostics)
        if (
            manifest.get("diagnostics_rows") != len(expected)
            or manifest.get("diagnostics_sha256") != diagnostics_digest
        ):
            raise RunError(f"run diagnostics identity differs: {target}")
        result.update(
            {
                "diagnostics": {"path": "diagnostics.csv"},
                "diagnostics_path": "diagnostics.csv",
                "diagnostics_sha256": diagnostics_digest,
            }
        )
    elif "diagnostics_rows" in manifest or "diagnostics_sha256" in manifest:
        raise RunError(f"run diagnostics artifact is unavailable: {target}")
    else:
        result["diagnostics"] = None
    return result


class ResultStore(Protocol):
    id: str
    supports_multiple_shards: bool

    def finalize(
        self,
        adapter_output: Path,
        destination: Path,
        workload: Path,
        *,
        target: str,
        cycles: int,
        configuration_sha256: str,
        image_id: str,
        workload_sha256: str,
        operational_timings_ns: dict[str, int] | None = None,
    ) -> dict[str, object]: ...

    def verify(
        self, root: Path, *, workload: Path | None = None, cycles: int | None = None
    ) -> dict[str, object]: ...


@dataclass(frozen=True, slots=True)
class _Store:
    id: str
    supports_multiple_shards: bool
    finalize_result: Callable[..., dict[str, object]]
    verify_result: Callable[..., dict[str, object]]

    def finalize(
        self,
        adapter_output: Path,
        destination: Path,
        workload: Path,
        **identity: object,
    ) -> dict[str, object]:
        return self.finalize_result(adapter_output, destination, workload, **identity)

    def verify(
        self, root: Path, *, workload: Path | None = None, cycles: int | None = None
    ) -> dict[str, object]:
        return self.verify_result(root, workload=workload, cycles=cycles)


def _parquet_store() -> ResultStore:
    from heatstressbench.app.parquet import convert_adapter_result, verify_parquet_result

    return _Store("parquet", True, convert_adapter_result, verify_parquet_result)


def _csv_finalize(
    adapter_output: Path,
    destination: Path,
    workload: Path,
    *,
    target: str,
    cycles: int,
    configuration_sha256: str,
    image_id: str,
    workload_sha256: str,
    operational_timings_ns: dict[str, int] | None = None,
) -> dict[str, object]:
    started = perf_counter_ns()
    hashing_before = (
        operational_timings_ns.get("hashing_ns", 0)
        if operational_timings_ns is not None
        else 0
    )
    result = _csv_identity(
        adapter_output,
        workload,
        target=target,
        cycles=cycles,
        configuration_sha256=configuration_sha256,
        image_id=image_id,
        operational_timings_ns=operational_timings_ns,
    )
    if operational_timings_ns is not None:
        hashing_duration = operational_timings_ns.get("hashing_ns", 0) - hashing_before
        operational_timings_ns["csv_validation_ns"] = (
            perf_counter_ns() - started - hashing_duration
        )
    result.update(
        {
            "configuration_sha256": configuration_sha256,
            "cycles": cycles,
            "format": "csv",
            "image_id": image_id,
            "target_id": target,
            "workload_sha256": workload_sha256,
        }
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(adapter_output, destination)
    return result


def _csv_verify(
    root: Path, *, workload: Path | None = None, cycles: int | None = None
) -> dict[str, object]:
    if workload is None or cycles is None:
        raise RunError("CSV result verification requires its workload and cycles")
    manifest = read_object(root / "result-manifest.json")
    target = manifest.get("target_id")
    configuration = manifest.get("run_configuration_sha256")
    image_id = manifest.get("image_id")
    if not all(isinstance(item, str) and item for item in (target, configuration)):
        raise RunError("CSV result manifest identity is incomplete")
    record = _csv_identity(
        root,
        workload,
        target=str(target),
        cycles=cycles,
        configuration_sha256=str(configuration),
        image_id=str(image_id) if isinstance(image_id, str) else None,
    )
    record.update(
        {
            "configuration_sha256": configuration,
            "cycles": cycles,
            "format": "csv",
            "image_id": image_id,
            "target_id": target,
            "workload_sha256": sha256_file(workload),
        }
    )
    return record


_STORES: Mapping[str, Callable[[], ResultStore]] = {
    "csv": lambda: _Store("csv", False, _csv_finalize, _csv_verify),
    "parquet": _parquet_store,
}


def result_store(format_id: object, *, shard_count: int = 1) -> ResultStore:
    """Resolve an adapter-declared store and enforce scalable shard output."""

    factory = _STORES.get(format_id) if isinstance(format_id, str) else None
    if factory is None:
        raise RunError(f"unknown run result format: {format_id}")
    store = factory()
    if shard_count > 1 and not store.supports_multiple_shards:
        raise RunError("multi-shard runs require the Parquet result format")
    return store
