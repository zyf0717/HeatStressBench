from __future__ import annotations

import csv
import hashlib
import io
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from heatstressbench.app import provenance
from heatstressbench.app.analysis.results import COMPARISON_RESULT_SCHEMA_ID, RESULT_HEADER
from heatstressbench.app.audit import audit_run
from heatstressbench.app.config import load_yaml, resolve_config, template_yaml
from heatstressbench.app.data.adapters import wbgt_bundle
from heatstressbench.app.data.decomposition import generate_decomposition_bundle
from heatstressbench.app.data.generator_n import generate_bundle
from heatstressbench.app.data.sharded import adapter_for_manifest, prepare_dataset
from heatstressbench.app.datasets.canonical import SCHEMA_ID as LOCAL_CSV_SCHEMA_ID
from heatstressbench.app.results import (
    COMPONENT_HEADER,
    COMPONENT_SCHEMA_ID,
    bind_adapter_output,
    result_store,
)
from heatstressbench.app.run import engine as runs
from heatstressbench.app.run import lifecycle as run_lifecycle
from heatstressbench.app.run import resolution as run_resolution
from heatstressbench.app.run import service as run_service
from heatstressbench.app.run import state as run_state
from heatstressbench.app.run.engine import execution as run_execution
from heatstressbench.app.run.engine import recovery as run_recovery
from heatstressbench.app.run.engine import validation as run_validation
from heatstressbench.app.run.manifests import load_run
from heatstressbench.app.run.service import execute_config, execute_manifest, resume_run
from heatstressbench.app.run.timeout import timeout_for_rows
from heatstressbench.app.targets.service import check as check_target
from heatstressbench.app.targets.versions import resolve_version
from heatstressbench.app.wbgt import realistic
from heatstressbench.app.wbgt.realistic import TARGETS, project_canonical_workload
from heatstressbench.app.wind import CONFIGURABLE_WIND_TERRAIN_TARGETS
from heatstressbench.errors import BundleError, ExecutionError, RunError
from heatstressbench.framework.execution import Measurement
from heatstressbench.framework.records import canonical_json, read_object, sha256_file


def _state(root: Path) -> dict[str, object]:
    return {**run_state.read_run_state(root), "units": dict(run_state.iter_units(root))}


def _state_bytes(root: Path) -> bytes:
    return canonical_json(_state(root))


@pytest.mark.parametrize("autocrlf", ["true", "false"])
def test_target_source_preserves_bytes_with_windows_git_defaults(
    tmp_path: Path, monkeypatch, autocrlf: str
) -> None:
    if shutil.which("git") is None:
        pytest.skip("Git is required for source acquisition")
    global_config = tmp_path / "gitconfig"
    global_config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git("-C", str(upstream), "init", "--quiet")
    git("-C", str(upstream), "config", "core.autocrlf", "false")
    git("-C", str(upstream), "config", "core.eol", "lf")
    files = {
        ".gitattributes": b"attributed.pyx text\nraw.bin -text\n",
        "WBGT.pyx": b"# pinned source\nvalue = 1\n",
        "attributed.pyx": b"# explicitly text\nvalue = 2\n",
        "raw.bin": b"\x00preserve\r\nbytes\n",
    }
    for name, content in files.items():
        (upstream / name).write_bytes(content)
    git("-C", str(upstream), "add", ".")
    git(
        "-C",
        str(upstream),
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        "Pinned source",
    )
    commit = git("-C", str(upstream), "rev-parse", "HEAD")
    global_bytes = f"[core]\n\tautocrlf = {autocrlf}\n\teol = crlf\n".encode()
    global_config.write_bytes(global_bytes)
    control = tmp_path / "control"
    git("clone", "--quiet", str(upstream), str(control))
    assert (control / "attributed.pyx").read_bytes() == files["attributed.pyx"].replace(
        b"\n", b"\r\n"
    )
    monkeypatch.setattr(
        run_resolution,
        "check_target",
        lambda *args: {
            "recipe": {
                "acquisition": {"mode": "git-exact-commit", "url": str(upstream)},
                "revision": {"commit": commit},
            }
        },
    )

    source = run_resolution.target_source("kong-huber-pywbgt", "v1.0.0", tmp_path)

    assert source is not None
    for name, content in files.items():
        assert (source / name).read_bytes() == content
    assert git("-C", str(source), "rev-parse", "HEAD") == commit
    assert global_config.read_bytes() == global_bytes


def test_external_dataset_source_is_resolved_by_content_identity(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "run"
    descriptor = root / "dataset" / "manifest.json"
    descriptor.parent.mkdir(parents=True)
    content_id = "sha256:" + "a" * 64
    descriptor.write_bytes(
        canonical_json(
            {
                "source": {
                    "content_id": content_id,
                    "date_from": "2025-01",
                    "date_to": "2025-01",
                    "kind": "era5-global-acquisition",
                }
            }
        )
    )
    manifest = {"reproduction": {"dataset": "external-content-addressed"}}
    cached_root = tmp_path / "acquired"
    cached = cached_root / "2025-01_to_2025-01"
    cached.mkdir(parents=True)
    monkeypatch.setattr(run_resolution, "DEFAULT_GLOBAL_ERA5_SOURCE", cached_root)
    assert run_resolution.external_dataset_source(root, manifest, None) == cached

    relocated = tmp_path / "relocated"
    relocated.mkdir()
    assert run_resolution.external_dataset_source(root, manifest, relocated) == relocated

    cached.rmdir()
    with pytest.raises(RunError, match="--dataset-source PATH"):
        run_resolution.external_dataset_source(root, manifest, None)


SOURCE_IDENTITY = {
    "version": "1.0.0.dev0",
    "git_commit": "a" * 40,
    "source_state": "clean",
    "source": "environment",
}
PLATFORM = {"os": "linux", "architecture": "amd64", "variant": None}


@pytest.fixture(autouse=True)
def _stable_provenance(monkeypatch, request) -> None:
    if request.node.name.startswith("test_source_identity"):
        return
    monkeypatch.setattr(provenance, "resolve_source_identity", lambda: dict(SOURCE_IDENTITY))

    def inspect(reference: str) -> dict[str, object]:
        return {"reference": reference, "resolved_id": reference, "platform": dict(PLATFORM)}

    monkeypatch.setattr(run_recovery, "inspect_image", inspect)


def _images() -> dict[str, dict[str, str]]:
    return {
        target: {
            "reference": f"hsb/{target}:test",
            "resolved_id": f"sha256:{index:064x}",
            "platform": dict(PLATFORM),
        }
        for index, target in enumerate(TARGETS, start=1)
    }


def _mount(command: list[str], destination: str) -> Path:
    value = next(item for item in command if f",dst={destination}" in item)
    return Path(value.split(",src=", 1)[1].split(",dst=", 1)[0])


def _fake_process(
    fail: set[str] | None = None,
    calls: list[str] | None = None,
    missing_evidence: bool = False,
):
    failures = fail if fail is not None else set()

    def execute(command: list[str], timeout: int, name: str, **kwargs: object) -> Measurement:
        del timeout
        target = next(
            target
            for target in sorted(TARGETS, key=len, reverse=True)
            if name.startswith(f"hsb-run-{target}-")
        )
        if calls is not None:
            calls.append(target)
        if target in failures:
            return Measurement(1, 1, False, 0)
        output = _mount(command, "/output")
        workload = _mount(command, "/input/workload.csv")
        configuration = _mount(command, "/input/run-config.json")
        output.mkdir(parents=True, exist_ok=True)
        cycles = int(command[-2])
        with workload.open(encoding="ascii", newline="") as stream:
            workload_rows = list(csv.DictReader(stream))
        purpose = command[-3]
        decomposition = purpose == "decomposition"
        lines = [",".join(RESULT_HEADER) + "\n"]
        for cycle in range(1, cycles + 1):
            for ordinal, row in enumerate(workload_rows, 1):
                tg = float(row["air_temperature_c"]) if decomposition else 30.0
                tnwb = (30.0 - 0.3 * tg) / 0.7 if decomposition else 30.0
                lines.append(f"{cycle},{row['row_id']},{ordinal},ok,30,ok,{tg!r},ok,{tnwb!r}\n")
        results = "".join(lines).encode("ascii")
        if decomposition:
            component_lines = [",".join(COMPONENT_HEADER) + "\n"]
            for cycle in range(1, cycles + 1):
                for ordinal, row in enumerate(workload_rows, start=1):
                    air = float(row["air_temperature_c"])
                    globe = air
                    wet = (30.0 - 0.3 * air) / 0.7
                    component_lines.append(
                        ",".join(
                            (
                                str(cycle),
                                row["row_id"],
                                str(ordinal),
                                "ok",
                                "30.0",
                                "ok",
                                repr(globe),
                                "ok",
                                repr(wet),
                                "50.0",
                                "10.0",
                                "0.5",
                                row["solar_radiation_w_m2"],
                                row["direct_fraction"],
                                row["wind_speed_m_s"],
                                row["pressure_hpa"],
                                "0.8",
                                "" if missing_evidence else "20.0",
                            )
                        )
                        + "\n"
                    )
            (output / "evidence.csv").write_text(
                "".join(component_lines), encoding="ascii", newline="\n"
            )
        else:
            (output / "results.csv").write_bytes(results)
        image_id = next(
            item.removeprefix("HSB_IMAGE_ID=")
            for item in command
            if item.startswith("HSB_IMAGE_ID=")
        )
        report = {
            "cycles": cycles,
            "image_id": image_id,
            "run_configuration_sha256": sha256_file(configuration),
            "target_id": target,
        }
        (output / "adapter-report.json").write_bytes(canonical_json(report))
        return Measurement(1, 0, False, 0)

    return execute


def _canonical_row(row_id: str = "source-1") -> dict[str, str]:
    return {
        "row_id": row_id,
        "air_temperature_c": "30",
        "dew_point_c": "24",
        "wind_speed_m_s": "2",
        "solar_radiation_w_m2": "600",
        "timestamp_utc": "2025-03-01T00:00:00Z",
        "longitude_deg_east": "103.8",
        "latitude_deg_north": "1.3",
        "pressure_hpa": "999",
        "direct_fraction": "0.2",
    }


def _write_rows(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="ascii", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _generic_bundle(root: Path, artifacts: object) -> None:
    root.mkdir()
    data = ",".join(_canonical_row().values()).encode("ascii") + b"\n"
    (root / "data.csv").write_bytes(data)
    manifest = {
        "artifacts": artifacts,
        "bundle_id": "sha256:" + "a" * 64,
        "classification": "generated",
        "counts": {"accepted_rows": 1, "rejected_rows": 0},
        "format_version": 1,
        "immutable_inputs": {},
        "schema_id": LOCAL_CSV_SCHEMA_ID,
        "source": {},
        "transformation": {},
    }
    (root / "manifest.json").write_bytes(canonical_json(manifest))


def test_source_identity_from_clean_environment(monkeypatch) -> None:
    monkeypatch.setenv("HEATSTRESSBENCH_GIT_COMMIT", "b" * 40)
    monkeypatch.setenv("HEATSTRESSBENCH_SOURCE_STATE", "clean")
    monkeypatch.setattr(provenance.metadata, "version", lambda name: "1.2.3")
    assert provenance.resolve_source_identity() == {
        "version": "1.2.3",
        "git_commit": "b" * 40,
        "source_state": "clean",
        "source": "environment",
    }


@pytest.mark.parametrize(
    ("commit", "state"),
    [("B" * 40, "clean"), ("b" * 39, "clean"), ("b" * 40, None)],
)
def test_source_identity_rejects_malformed_environment(
    monkeypatch, commit: str, state: str | None
) -> None:
    monkeypatch.setenv("HEATSTRESSBENCH_GIT_COMMIT", commit)
    if state is None:
        monkeypatch.delenv("HEATSTRESSBENCH_SOURCE_STATE", raising=False)
    else:
        monkeypatch.setenv("HEATSTRESSBENCH_SOURCE_STATE", state)
    with pytest.raises(RunError, match="source revision is unavailable"):
        provenance.resolve_source_identity()


@pytest.mark.parametrize(("status", "state"), [("", "clean"), ("?? new.py\n", "dirty")])
def test_source_identity_from_git(monkeypatch, status: str, state: str) -> None:
    monkeypatch.delenv("HEATSTRESSBENCH_GIT_COMMIT", raising=False)
    results = iter(
        [
            subprocess.CompletedProcess([], 0, "c" * 40 + "\n", ""),
            subprocess.CompletedProcess([], 0, status, ""),
        ]
    )
    monkeypatch.setattr(provenance.subprocess, "run", lambda *args, **kwargs: next(results))
    identity = provenance.resolve_source_identity()
    assert identity["git_commit"] == "c" * 40
    assert identity["source_state"] == state
    assert identity["source"] == "git"


def test_source_identity_rejects_unavailable_git(monkeypatch) -> None:
    monkeypatch.delenv("HEATSTRESSBENCH_GIT_COMMIT", raising=False)

    def unavailable(*args: object, **kwargs: object) -> object:
        raise FileNotFoundError

    monkeypatch.setattr(provenance.subprocess, "run", unavailable)
    with pytest.raises(RunError, match="source revision is unavailable"):
        provenance.resolve_source_identity()


def test_execution_source_requires_exact_dirty_patch(tmp_path: Path, monkeypatch) -> None:
    patch = b"dirty source\n"
    path = tmp_path / "diagnostics/source.patch"
    path.parent.mkdir()
    path.write_bytes(patch)
    digest = hashlib.sha256(patch).hexdigest()
    recorded = {
        **SOURCE_IDENTITY,
        "source": "git",
        "source_state": "dirty",
        "patch": {"path": "diagnostics/source.patch", "sha256": digest},
    }
    current = {key: value for key, value in recorded.items() if key != "patch"}
    monkeypatch.setattr(provenance, "dirty_patch_bytes", lambda: patch)

    assert (
        provenance.require_execution_source(recorded, root=tmp_path, resolver=lambda: current)
        == current
    )

    monkeypatch.setattr(provenance, "dirty_patch_bytes", lambda: b"different\n")
    with pytest.raises(RunError, match="dirty source patch differs"):
        provenance.require_execution_source(recorded, root=tmp_path, resolver=lambda: current)


def test_run_creation_requires_available_source(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(
        provenance,
        "resolve_source_identity",
        lambda: (_ for _ in ()).throw(RunError("source unavailable")),
    )
    monkeypatch.setattr(run_execution, "run_process", _fake_process())

    output = tmp_path / "run"
    with pytest.raises(RunError, match="source unavailable"):
        runs.start(
            prepare_dataset(dataset),
            output,
            _images(),
            cycles=1,
            timeout=5,
            wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
        )

    assert not output.exists()


def test_prepared_dataset_handoff_skips_second_verification(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    adapter = adapter_for_manifest(dataset / "manifest.json")
    assert adapter is not None
    prepared = prepare_dataset(dataset)
    monkeypatch.setattr(
        type(adapter),
        "verify_dataset",
        lambda *_args: pytest.fail("prepared dataset must not be verified twice"),
    )
    monkeypatch.setattr(run_execution, "run_process", _fake_process())

    result = runs.start(
        prepared,
        tmp_path / "run",
        _images(),
        cycles=1,
        timeout=5,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )

    assert result["status"] == "succeeded"


@pytest.mark.parametrize("case", ["absolute", "duplicate", "traversal", "missing", "malformed"])
def test_bundle_resolver_rejects_unsafe_executable_declarations(tmp_path: Path, case: str) -> None:
    digest = hashlib.sha256(",".join(_canonical_row().values()).encode("ascii") + b"\n").hexdigest()
    artifact: object = {"path": "data.csv", "role": "data", "sha256": digest}
    artifacts: object = [artifact]
    if case == "absolute":
        artifacts = [
            {"path": str((tmp_path / "outside.csv").resolve()), "role": "data", "sha256": digest}
        ]
    elif case == "duplicate":
        artifacts = [artifact, {"path": "other.csv", "role": "data", "sha256": digest}]
    elif case == "traversal":
        artifacts = [{"path": "../outside.csv", "role": "data", "sha256": digest}]
    elif case == "missing":
        artifacts = [{"path": "missing.csv", "role": "data", "sha256": digest}]
    elif case == "malformed":
        artifacts = {"data": artifact}
    root = tmp_path / case
    _generic_bundle(root, artifacts)
    if case == "duplicate":
        (root / "other.csv").write_bytes((root / "data.csv").read_bytes())
    with pytest.raises(BundleError):
        wbgt_bundle(root)


def test_bundle_resolver_rejects_symlinked_executable(tmp_path: Path, symlink_or_skip) -> None:
    content = ",".join(_canonical_row().values()).encode("ascii") + b"\n"
    root = tmp_path / "bundle"
    digest = hashlib.sha256(content).hexdigest()
    _generic_bundle(root, [{"path": "data.csv", "role": "data", "sha256": digest}])
    (root / "data.csv").unlink()
    (root / "real.csv").write_bytes(content)
    symlink_or_skip(root / "data.csv", root / "real.csv")
    with pytest.raises(BundleError, match="unsafe"):
        wbgt_bundle(root)


def test_bundle_resolver_rejects_unsupported_schema(tmp_path: Path) -> None:
    root = tmp_path / "unsupported"
    root.mkdir()
    (root / "manifest.json").write_bytes(canonical_json({"schema_id": "unknown-v1"}))
    with pytest.raises(BundleError, match="unsupported"):
        wbgt_bundle(root)


def test_non_era5_bundle_selects_single_shard_csv_results(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)

    adapter = adapter_for_manifest(dataset / "manifest.json")

    assert adapter is not None
    assert adapter.result_format == "csv"
    assert len(adapter.execution_shards(adapter.verify_dataset(dataset), 1)) == 1


def test_multiple_shards_require_parquet_results() -> None:
    assert result_store("csv", shard_count=1).id == "csv"
    assert result_store("parquet", shard_count=2).id == "parquet"
    with pytest.raises(RunError, match="multi-shard runs require"):
        result_store("csv", shard_count=2)


@pytest.mark.parametrize(
    ("row_count", "expected"),
    [(1, 240), (100_000, 240), (100_001, 480), (200_000, 480), (200_001, 720)],
)
def test_run_target_timeout_scales_by_row_count(row_count: int, expected: int) -> None:
    assert timeout_for_rows(row_count) == expected


def test_run_default_timeout_uses_projected_row_count(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(run_execution, "run_process", _fake_process())

    run = runs.start(
        prepare_dataset(dataset),
        tmp_path / "run",
        _images(),
        cycles=1,
        timeout=None,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )

    assert run["execution"]["timeout_seconds"] == 240  # type: ignore[index]


def test_execution_makes_projected_workloads_container_readable(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    original_projector = realistic.project_canonical_workload

    def restrictive_projector(source: Path, output: Path, row_map: Path, target: str) -> object:
        projected = original_projector(source, output, row_map, target)
        output.chmod(0o600)
        return projected

    modes: list[int] = []
    execute = _fake_process()

    def inspect_mode(command: list[str], timeout: int, name: str, **kwargs: object) -> Measurement:
        modes.append(_mount(command, "/input/workload.csv").stat().st_mode & 0o777)
        return execute(command, timeout, name, **kwargs)

    monkeypatch.setattr(realistic, "project_canonical_workload", restrictive_projector)
    monkeypatch.setattr(run_execution, "run_process", inspect_mode)

    runs.start(
        prepare_dataset(dataset),
        tmp_path / "run",
        _images(),
        cycles=1,
        timeout=5,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )

    assert modes == [0o444] * len(TARGETS)


def test_run_finalization_does_not_chmod_retained_results(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    output = tmp_path / "run"
    original_chmod = Path.chmod

    def reject_result_chmod(path: Path, mode: int) -> None:
        if path.is_relative_to(output / "results") or path in {
            output / "bundle-manifest.json",
            output / "run-manifest.json",
            output / "state.sqlite",
        }:
            pytest.fail(f"retained run output must not be chmodded: {path}")
        original_chmod(path, mode)

    monkeypatch.setattr(Path, "chmod", reject_result_chmod)
    monkeypatch.setattr(run_execution, "run_process", _fake_process())

    result = runs.start(
        prepare_dataset(dataset),
        output,
        _images(),
        cycles=1,
        timeout=5,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )
    finalized = run_lifecycle.finalize(output, pairwise=False)

    assert result["status"] == "succeeded"
    assert "state" not in finalized
    assert run_state.read_run_state(output)["phase"] == "succeeded"


def test_run_success_resume_verify_and_closed_inventory(
    tmp_path: Path, monkeypatch, symlink_or_skip
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(run_execution, "run_process", _fake_process())
    execution_phases: list[str] = []
    original_execution_phase = run_execution.set_phase

    def record_execution_phase(root: Path, phase: str, **kwargs: object) -> dict[str, object]:
        execution_phases.append(phase)
        return original_execution_phase(root, phase, **kwargs)

    monkeypatch.setattr(run_execution, "set_phase", record_execution_phase)
    output = tmp_path / "run"
    result = runs.start(
        prepare_dataset(dataset),
        output,
        _images(),
        cycles=1,
        timeout=5,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )
    state = _state(output)
    assert state["format_version"] == 4
    assert state["phase"] == "finalizing"
    assert state["verification"]["coverage_sha256"]
    assert all(unit["verification"]["status"] == "succeeded" for unit in state["units"].values())
    assert run_service.status(output)["units"] == {
        "planned": len(TARGETS),
        "pending": 0,
        "failed": 0,
        "running": 0,
        "succeeded": len(TARGETS),
    }
    assert result["status"] == "succeeded"
    assert "finalizing" in execution_phases
    assert "verifying" not in execution_phases
    assert runs.resume(output)["status"] == "succeeded"
    verification_phases: list[str] = []
    original_verification_phase = run_validation.set_phase

    def record_verification_phase(root: Path, phase: str, **kwargs: object) -> dict[str, object]:
        verification_phases.append(phase)
        return original_verification_phase(root, phase, **kwargs)

    monkeypatch.setattr(run_validation, "set_phase", record_verification_phase)
    phase_before_verify = run_state.read_run_state(output)["phase"]
    assert runs.verify(output)["status"] == "succeeded"
    assert verification_phases[0] == "verifying"
    assert run_state.read_run_state(output)["phase"] == phase_before_verify
    state_before_read_only_verify = _state_bytes(output)
    monkeypatch.setattr(
        provenance,
        "resolve_source_identity",
        lambda: {**SOURCE_IDENTITY, "git_commit": "d" * 40},
    )
    monkeypatch.setattr(run_resolution, "external_dataset_source", lambda *_args: None)
    verification = run_service.verify_run(output)
    assert verification["persisted"] is False
    assert _state_bytes(output) == state_before_read_only_verify
    monkeypatch.setattr(provenance, "resolve_source_identity", lambda: dict(SOURCE_IDENTITY))
    assert result["manifest_type"] == "run"
    assert result["execution"]["result_format"] == "csv"  # type: ignore[index]
    assert result["dataset"]["verification"] == {  # type: ignore[index]
        "method": "adapter-schema-and-content-v1",
        "scope": {"kind": "complete"},
    }
    assert result["heatstressbench"] == SOURCE_IDENTITY
    assert all(record["upstream"] for record in result["targets"].values())  # type: ignore[union-attr]
    assert all(record["image"]["platform"] == PLATFORM for record in result["targets"].values())  # type: ignore[union-attr,index]
    assert not any(
        Path(value).is_absolute()
        for value in result["heatstressbench"].values()  # type: ignore[union-attr]
        if isinstance(value, str)
    )
    manifest_path = output / "run-manifest.json"
    manifest_bytes = manifest_path.read_bytes()
    with pytest.raises(RunError, match="structure differs"):
        run_state.update_run_state(output, lambda state: state.update(research_note="unsupported"))
    assert runs.verify(output)["status"] == "succeeded"
    assert manifest_path.read_bytes() == manifest_bytes

    extra = output / "unowned.txt"
    extra.write_text("unexpected", encoding="ascii")
    assert runs.verify(output)["status"] == "succeeded"
    extra.unlink()

    link = output / "linked-results.csv"
    symlink_or_skip(link, output / "results" / "all" / "0001" / TARGETS[0] / "results.csv")
    assert runs.verify(output)["status"] == "succeeded"
    link.unlink()

    results = output / "results" / "all" / "0001" / TARGETS[0] / "results.csv"
    original = results.read_bytes()
    results.chmod(0o644)
    results.write_bytes(original + b"tamper")
    with pytest.raises(RunError, match="result"):
        runs.verify(output)
    results.write_bytes(original)
    results.chmod(0o444)
    assert runs.verify(output)["status"] == "succeeded"


def test_v5_run_manifests_are_rejected_by_all_run_interfaces(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(run_execution, "run_process", _fake_process())
    output = tmp_path / "run"
    runs.start(
        prepare_dataset(dataset),
        output,
        _images(),
        cycles=1,
        timeout=5,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )
    manifest_path = output / "run-manifest.json"
    manifest = read_object(manifest_path)
    manifest["manifest_version"] = "5.0"
    manifest_path.chmod(0o644)
    manifest_path.write_bytes(canonical_json(manifest))

    operations = (
        lambda: load_run(output),
        lambda: run_service.status(output),
        lambda: resume_run(output),
        lambda: run_service.verify_run(output),
        lambda: run_service.analyze(output),
        lambda: audit_run(output),
        lambda: execute_manifest(manifest_path),
        lambda: runs.resume(output),
        lambda: runs.verify(output),
    )
    for operation in operations:
        with pytest.raises(RunError, match="run manifest is invalid"):
            operation()

    manifest["manifest_version"] = "3.0"
    scheduler = manifest["scheduler"]
    assert isinstance(scheduler, dict)
    scheduler["verification_workers"] = 1
    manifest_path.write_bytes(canonical_json(manifest))
    with pytest.raises(RunError, match="run manifest is invalid"):
        run_service.status(output)


def test_shared_run_loader_cross_validates_state_and_rejects_symlink_root(
    tmp_path: Path, monkeypatch, symlink_or_skip
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(run_execution, "run_process", _fake_process())
    root = tmp_path / "run"
    runs.start(
        prepare_dataset(dataset),
        root,
        _images(),
        cycles=1,
        timeout=5,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )

    loaded = load_run(root)
    assert loaded.root == root.resolve()
    assert loaded.state["run_id"] == loaded.manifest["id"]

    state = run_state.read_run_state(root)
    original_run_id = state["run_id"]
    run_state.update_run_state(root, lambda value: value.update(run_id="run-different"))
    with pytest.raises(RunError, match="identities differ"):
        load_run(root)
    run_state.update_run_state(root, lambda value: value.update(run_id=original_run_id))

    link = tmp_path / "linked-run"
    symlink_or_skip(link, root)
    with pytest.raises(RunError, match="unsafe"):
        load_run(link)


def test_user_config_run_writes_immutable_reproducible_bundle(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "run.yaml"
    original = (
        template_yaml()
        .replace("  output_root: .hsb/runs", "  output_root: result")
        .replace("  pairwise: true", "  pairwise: false")
    ).encode()
    config.write_bytes(original)
    monkeypatch.setattr(
        "heatstressbench.app.config.resolve._validate_environment", lambda *args: None
    )
    monkeypatch.setattr(
        "heatstressbench.app.run.resolution.resolve_images", lambda config, workspace: _images()
    )
    monkeypatch.setattr(run_execution, "run_process", _fake_process())

    result = execute_config(config)

    root = Path(result["run"])
    assert root.parent == tmp_path / "result"
    assert root.name.startswith("wbgt-comparison-")
    manifest = load_run(root).manifest
    state = _state(root)
    bundle = read_object(root / "bundle-manifest.json")
    assert result["run"] == str(root)
    assert (root / "input.yaml").read_bytes() == original
    assert yaml.safe_load(original)["schema_version"] == manifest["manifest_version"] == "9.0"
    assert "status" not in manifest
    assert manifest["input"]["sha256"] == sha256_file(root / "input.yaml")
    assert manifest["execution"]["wind_height_m"] == {
        target: 2 if target in {"heatstress", "heatstress-r", "meteor"} else 10
        for target in TARGETS
    }
    assert manifest["execution"]["wind_terrain"] == {
        target: "urban"
        for target in TARGETS
        if target
        in {
            "argonne-liljegren-c",
            "heatmetrics",
            "heatstress-jl",
            "kwodzicki-pywbgt",
            "lwbgt",
            "mdljts-wbgt",
        }
    }
    assert manifest["reproduction"] == {
        "dataset": "bundled",
        "format_version": 1,
        "runtime_images": "external-content-addressed",
        "upstream_sources": "external-identified",
    }
    assert {
        target: record["version"]["source"] for target, record in manifest["targets"].items()
    } == {target: resolve_version(target).source for target in TARGETS}
    assert state["phase"] == "succeeded"
    assert state["analysis"]["status"] == "skipped"
    assert not (root / "state").exists()
    assert bundle["run_manifest_sha256"] == sha256_file(root / "run-manifest.json")
    assert bundle["input_yaml_sha256"] == sha256_file(root / "input.yaml")
    assert len(bundle["artifacts"]["targets"]) == len(TARGETS)
    assert not (root / "run.json").exists()

    original_bundle = (root / "bundle-manifest.json").read_bytes()
    second = execute_config(config)
    second_root = Path(second["run"])
    assert second_root.parent == root.parent
    assert second_root != root
    assert (root / "bundle-manifest.json").read_bytes() == original_bundle

    rerun = execute_manifest(root / "run-manifest.json")
    rerun_root = Path(rerun["run"])
    rerun_manifest = load_run(rerun_root).manifest
    assert (rerun_root / "input.yaml").read_bytes() == original
    assert rerun_manifest["execution"] == manifest["execution"]
    assert rerun_manifest["scheduler"] == manifest["scheduler"]
    assert [sha256_file(rerun_root / "targets" / f"{target}.json") for target in TARGETS] == [
        sha256_file(root / "targets" / f"{target}.json") for target in TARGETS
    ]


def test_verified_unlisted_version_writes_replacement_catalogue_candidate(
    tmp_path: Path, monkeypatch
) -> None:
    config = tmp_path / "run.yaml"
    content = template_yaml().replace("enabled: true", "enabled: false")
    content = (
        content.replace(
            "  - id: meteor\n    version: 0.4-5\n    supports: [wbgt]\n    wind_height_m: 2\n    enabled: false",
            "  - id: meteor\n    version: 0.4-6\n    supports: [wbgt]\n    wind_height_m: 2\n    enabled: true",
        )
        .replace("  output_root: .hsb/runs", "  output_root: result")
        .replace("  pairwise: true", "  pairwise: false")
    )
    config.write_text(content, encoding="utf-8")
    checked = check_target("meteor", "0.4-6")
    version = dict(checked["version"])
    version["source_artifact"] = {
        "filename": "meteor_0.4-6.tar.gz",
        "sha256": "b" * 64,
        "url": "https://cloud.r-project.org/src/contrib/meteor_0.4-6.tar.gz",
    }
    image = {
        **_images()["meteor"],
        "target_version": "0.4-6",
        "version_resolution": version,
    }
    catalogue_path = resolve_version("meteor").catalogue_path
    packaged_catalogue = catalogue_path.read_bytes()
    monkeypatch.setattr(
        "heatstressbench.app.config.resolve._validate_environment", lambda *args: None
    )
    monkeypatch.setattr(
        "heatstressbench.app.run.resolution.resolve_images",
        lambda config, workspace: {"meteor": image},
    )
    monkeypatch.setattr(run_execution, "run_process", _fake_process())

    result = execute_config(config)

    assert catalogue_path.read_bytes() == packaged_catalogue
    assert len(result["contributions"]) == 1
    contribution = result["contributions"][0]
    root = Path(result["run"])
    replacement = root / "contribution/targets/meteor/versions.yaml"
    candidate = yaml.safe_load(replacement.read_bytes())
    assert candidate["versions"]["0.4-6"] == {
        "revision": {"version": "0.4-6"},
        "adapter_profile": "meteor-wbgt-v3",
        "tested": {"datasets": ["generator-n"], "purposes": ["comparison"]},
        "acquisition": {
            "source_sha256": "b" * 64,
            "source_url": "https://cloud.r-project.org/src/contrib/meteor_0.4-6.tar.gz",
        },
    }
    assert contribution["issue_url"].startswith("https://github.com/")
    assert contribution["pr_url"].endswith("/meteor/versions.yaml")
    assert "contribution/targets/meteor/versions.yaml" in {
        item["path"]
        for item in read_object(root / "bundle-manifest.json")["artifacts"]["contribution"]
    }


def test_interrupted_unlisted_version_finalization_is_resumable(
    tmp_path: Path, monkeypatch
) -> None:
    config = tmp_path / "run.yaml"
    content = template_yaml().replace("enabled: true", "enabled: false")
    config.write_text(
        content.replace(
            "  - id: meteor\n    version: 0.4-5\n    supports: [wbgt]\n    wind_height_m: 2\n    enabled: false",
            "  - id: meteor\n    version: 0.4-6\n    supports: [wbgt]\n    wind_height_m: 2\n    enabled: true",
        )
        .replace("  output_root: .hsb/runs", "  output_root: result")
        .replace("  pairwise: true", "  pairwise: false"),
        encoding="utf-8",
    )
    checked = check_target("meteor", "0.4-6")
    version = dict(checked["version"])
    version["source_artifact"] = {
        "filename": "meteor_0.4-6.tar.gz",
        "sha256": "b" * 64,
        "url": "https://cloud.r-project.org/src/contrib/meteor_0.4-6.tar.gz",
    }
    image = {
        **_images()["meteor"],
        "target_version": "0.4-6",
        "version_resolution": version,
    }
    monkeypatch.setattr(
        "heatstressbench.app.config.resolve._validate_environment", lambda *args: None
    )
    monkeypatch.setattr(
        "heatstressbench.app.run.resolution.resolve_images",
        lambda config, workspace: {"meteor": image},
    )
    monkeypatch.setattr(run_execution, "run_process", _fake_process())
    write_bundle = run_lifecycle.write_bundle_manifest
    interrupted = True

    def interrupt_once(root: Path, *, verification: str) -> dict[str, object]:
        nonlocal interrupted
        if interrupted:
            interrupted = False
            raise OSError("interrupted after contribution publication")
        return write_bundle(root, verification=verification)

    monkeypatch.setattr(run_lifecycle, "write_bundle_manifest", interrupt_once)

    with pytest.raises(OSError, match="interrupted"):
        execute_config(config)

    root = next((tmp_path / "result").iterdir())
    assert run_state.read_run_state(root)["phase"] == "finalizing"
    assert (root / "contribution/targets/meteor/versions.yaml").is_file()
    assert not (root / "bundle-manifest.json").exists()

    result = resume_run(root)

    assert "state" not in result
    assert run_state.read_run_state(root)["phase"] == "succeeded"
    assert len(result["contributions"]) == 1
    assert run_lifecycle.write_bundle_manifest(root, verification="succeeded") == result["bundle"]


def test_finalize_source_mismatch_leaves_verified_run_finalizing(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(run_execution, "run_process", _fake_process())
    output = tmp_path / "run"
    runs.start(
        prepare_dataset(dataset),
        output,
        _images(),
        cycles=1,
        timeout=5,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )
    state_before = _state_bytes(output)
    monkeypatch.setattr(
        provenance,
        "resolve_source_identity",
        lambda: {**SOURCE_IDENTITY, "git_commit": "d" * 40},
    )

    with pytest.raises(RunError, match="source identity differs"):
        run_lifecycle.finalize(output, pairwise=False)

    state = _state(output)
    assert _state_bytes(output) == state_before
    assert state["phase"] == "finalizing"
    assert state["execution"]["status"] == "succeeded"
    assert state["verification"]["status"] == "succeeded"
    assert state["analysis"]["status"] == "pending"


def test_unlisted_cran_image_records_downloaded_source_identity(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    config_path = tmp_path / "run.yaml"
    content = template_yaml().replace("enabled: true", "enabled: false")
    config_path.write_text(
        content.replace(
            "  - id: meteor\n    version: 0.4-5\n    supports: [wbgt]\n    wind_height_m: 2\n    enabled: false",
            "  - id: meteor\n    version: 0.4-6\n    supports: [wbgt]\n    wind_height_m: 2\n    enabled: true",
        ),
        encoding="utf-8",
    )
    config = resolve_config(load_yaml(config_path), check_environment=False)
    artifact = {
        "filename": "meteor_0.4-6.tar.gz",
        "sha256": "c" * 64,
        "url": "https://cloud.r-project.org/src/contrib/meteor_0.4-6.tar.gz",
    }
    builds: list[dict[str, object]] = []
    inspections = 0

    def inspect(reference: str) -> dict[str, object]:
        nonlocal inspections
        inspections += 1
        if inspections == 1:
            raise ExecutionError("not built")
        return {"reference": reference, "resolved_id": "sha256:" + "d" * 64, "platform": PLATFORM}

    monkeypatch.setattr(run_resolution, "r_source_identity", lambda *args: artifact)
    monkeypatch.setattr(run_resolution, "inspect_image", inspect)
    monkeypatch.setattr(
        run_resolution, "prepare_target", lambda *args, **kwargs: builds.append(kwargs)
    )
    monkeypatch.setattr(run_resolution, "target_source", lambda *args: None)

    images = run_resolution.resolve_images(config, tmp_path)

    checked = check_target("meteor", "0.4-6")
    adapter_build_sha256 = hashlib.sha256(canonical_json(checked["files"])).hexdigest()
    expected_tag = hashlib.sha256(
        canonical_json(
            {
                "adapter_build_sha256": adapter_build_sha256,
                "recipe": checked["recipe"],
                "source_artifact": artifact,
            }
        )
    ).hexdigest()[:12]
    assert builds == [
        {
            "version": "0.4-6",
            "source": None,
            "image": images["meteor"]["reference"],
            "build_args": [],
            "source_artifact": artifact,
        }
    ]
    assert images["meteor"]["reference"] == f"heatstressbench/meteor:{expected_tag}"
    assert images["meteor"]["target_version"] == "0.4-6"
    progress = capsys.readouterr().err
    assert "[images 1/1] meteor 0.4-6: building..." in progress
    assert "[images 1/1] meteor 0.4-6: ready" in progress
    assert "Images ready: 1/1" in progress
    assert images["meteor"]["version_resolution"]["source_artifact"] == artifact


def test_image_resolution_reports_cached_targets(tmp_path: Path, capsys, monkeypatch) -> None:
    config_path = tmp_path / "run.yaml"
    config_path.write_text(template_yaml(), encoding="utf-8")
    config = resolve_config(load_yaml(config_path), check_environment=False)

    monkeypatch.setattr(
        run_resolution,
        "inspect_image",
        lambda reference: {
            "reference": reference,
            "resolved_id": "sha256:" + "d" * 64,
            "platform": PLATFORM,
        },
    )
    monkeypatch.setattr(
        run_resolution,
        "prepare_target",
        lambda *args, **kwargs: pytest.fail("cached targets must not be rebuilt"),
    )

    images = run_resolution.resolve_images(config, tmp_path)

    first = config.enabled_targets[0]
    progress = capsys.readouterr().err
    assert len(images) == 11
    assert f"[images 1/11] {first.id} {first.requested_version}: cached" in progress
    assert "building" not in progress
    assert progress.endswith("Images ready: 11/11\n")


def test_r_source_identity_falls_back_to_cran_archive(monkeypatch) -> None:
    content = b"source archive bytes"
    calls: list[str] = []

    def open_url(url: str, timeout: int):
        calls.append(url)
        if "/src/contrib/meteor_0.4-4" in url:
            raise OSError("not current")
        assert timeout == 30
        return io.BytesIO(content)

    monkeypatch.setattr(run_resolution.urllib.request, "urlopen", open_url)

    result = run_resolution.r_source_identity("meteor", "0.4-4", ["https://cloud.r-project.org"])

    assert calls == [
        "https://cloud.r-project.org/src/contrib/meteor_0.4-4.tar.gz",
        "https://cloud.r-project.org/src/contrib/Archive/meteor/meteor_0.4-4.tar.gz",
    ]
    assert result == {
        "filename": "meteor_0.4-4.tar.gz",
        "sha256": hashlib.sha256(content).hexdigest(),
        "url": calls[-1],
    }


def test_r_source_identity_uses_r_universe_after_cran_archive(monkeypatch) -> None:
    content = b"source archive bytes"
    calls: list[str] = []

    def open_url(url: str, timeout: int):
        calls.append(url)
        if "cloud.r-project.org" in url:
            raise OSError("not current")
        assert timeout == 30
        return io.BytesIO(content)

    monkeypatch.setattr(run_resolution.urllib.request, "urlopen", open_url)

    result = run_resolution.r_source_identity(
        "HeatStressR",
        "2.3.0",
        ["https://cloud.r-project.org", "https://zyf0717.r-universe.dev"],
    )

    assert calls == [
        "https://cloud.r-project.org/src/contrib/HeatStressR_2.3.0.tar.gz",
        "https://cloud.r-project.org/src/contrib/Archive/HeatStressR/HeatStressR_2.3.0.tar.gz",
        "https://zyf0717.r-universe.dev/src/contrib/HeatStressR_2.3.0.tar.gz",
    ]
    assert result == {
        "filename": "HeatStressR_2.3.0.tar.gz",
        "sha256": hashlib.sha256(content).hexdigest(),
        "url": calls[-1],
    }


def test_run_output_uses_local_timestamp_and_numeric_collision_suffix(
    tmp_path: Path, monkeypatch
) -> None:
    config_path = tmp_path / "run.yaml"
    config_path.write_text(template_yaml(), encoding="utf-8")
    config = resolve_config(load_yaml(config_path), check_environment=False)
    monkeypatch.setattr(run_resolution, "run_timestamp", lambda: "20250102-030405")

    first, first_reservation = run_resolution.reserve_output(config)
    second, second_reservation = run_resolution.reserve_output(config)

    assert first.name == "wbgt-comparison-20250102-030405"
    assert second.name == "wbgt-comparison-20250102-030405-1"
    first.mkdir()
    first_reservation.unlink()
    second_reservation.unlink()
    third, third_reservation = run_resolution.reserve_output(config)
    assert third.name == "wbgt-comparison-20250102-030405-1"
    third_reservation.unlink()


def test_era5_existing_nested_file_is_reused_as_acquisition(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    acquisition = tmp_path / "acquired"
    nested = acquisition / "raw" / "2025" / "01" / "instantaneous.nc"
    nested.parent.mkdir(parents=True)
    nested.touch()
    (acquisition / "acquisition.json").write_text("{}\n", encoding="ascii")
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        template_yaml().replace(
            "dataset:\n  preset: generator-n",
            "dataset:\n"
            "  preset: era5-global\n"
            "  path: acquired/raw/2025/01/instantaneous.nc\n"
            "  date_from: 2025-01-01\n"
            "  date_to: 2025-01-07",
        ),
        encoding="utf-8",
    )
    config = resolve_config(load_yaml(config_path), check_environment=False)
    sources: list[Path | None] = []
    prepared_values: list[object] = []

    def prepare(output: Path, inputs, start, end) -> object:
        sources.append(inputs.source)
        assert start.isoformat() == "2025-01-01"
        assert end.isoformat() == "2025-01-07"
        generate_bundle(output, row_count=1)
        adapter = adapter_for_manifest(output / "manifest.json")
        assert adapter is not None
        value = adapter.verify_dataset(output)
        prepared_values.append(value)
        return value

    provider = SimpleNamespace(
        acquire=None,
        build=lambda *_args: pytest.fail("run preparation must use the verified handoff"),
        prepare=prepare,
    )
    monkeypatch.setattr(run_resolution, "data_provider", lambda provider_id: provider)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    resolved = run_resolution.resolve_dataset(config, workspace)
    prepared, classification, metadata = resolved.prepared, resolved.availability, resolved.metadata

    assert prepared.root == (workspace / "dataset").resolve()
    assert classification == "external-content-addressed"
    assert sources == [acquisition]
    assert metadata["input_source"] == {"kind": "acquisition"}
    assert prepared.value is prepared_values[0]
    assert "remote acquisition" not in capsys.readouterr().err


def test_era5_automatic_acquisition_uses_durable_default(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        template_yaml().replace(
            "preset: generator-n",
            "preset: era5-global\n  date_from: 2025-01-01\n  date_to: 2025-01-31",
        ),
        encoding="utf-8",
    )
    config = resolve_config(load_yaml(config_path), check_environment=False)
    durable_root = tmp_path / "acquired" / "era5-global"
    durable = durable_root / "2025-01_to_2025-01"
    acquired: list[Path] = []

    def acquire(_preset: Path, output: Path, _start, _end) -> None:
        acquired.append(output)
        output.mkdir(parents=True)

    def prepare(output: Path, inputs, _start, _end) -> object:
        assert inputs.source == durable
        generate_bundle(output, row_count=1)
        adapter = adapter_for_manifest(output / "manifest.json")
        assert adapter is not None
        return adapter.verify_dataset(output)

    monkeypatch.setattr(run_resolution, "DEFAULT_GLOBAL_ERA5_SOURCE", durable_root)
    monkeypatch.setattr(
        run_resolution,
        "data_provider",
        lambda _provider_id: SimpleNamespace(
            acquire=acquire,
            build=lambda *_args: pytest.fail("prepare should build the dataset"),
            prepare=prepare,
        ),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    classification = run_resolution.resolve_dataset(config, workspace).availability

    assert acquired == [durable]
    assert classification == "external-content-addressed"
    progress = capsys.readouterr().err
    assert (
        "Starting or resuming ERA5 remote acquisition "
        "(2025-01-01 through 2025-01-31)..." in progress
    )
    assert f"Acquisition path: {durable}" in progress


def test_failed_run_bundle_is_preserved_across_resume(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "run.yaml"
    content = template_yaml().replace("enabled: true", "enabled: false")
    heatstress = content.index("  - id: heatstress\n")
    enabled = content.index("    enabled: false", heatstress)
    content = content[:enabled] + content[enabled:].replace(
        "    enabled: false", "    enabled: true", 1
    )
    content = content.replace("  output_root: .hsb/runs", "  output_root: resumable").replace(
        "  pairwise: true", "  pairwise: false"
    )
    config.write_text(content, encoding="utf-8")
    failures = {"heatstress"}
    monkeypatch.setattr(
        "heatstressbench.app.config.resolve._validate_environment", lambda *args: None
    )
    monkeypatch.setattr(
        "heatstressbench.app.run.resolution.resolve_images",
        lambda config, workspace: {"heatstress": _images()["heatstress"]},
    )
    monkeypatch.setattr(run_execution, "run_process", _fake_process(failures))

    with pytest.raises(RunError, match="failed execution units"):
        execute_config(config)

    roots = tuple((tmp_path / "resumable").iterdir())
    assert len(roots) == 1
    root = roots[0]
    failed_bundle = (root / "bundle-manifest.json").read_bytes()
    state_before_mismatch = _state_bytes(root)
    monkeypatch.setattr(
        provenance,
        "resolve_source_identity",
        lambda: {**SOURCE_IDENTITY, "git_commit": "d" * 40},
    )
    with pytest.raises(RunError, match="source identity differs"):
        resume_run(root)
    assert _state_bytes(root) == state_before_mismatch
    monkeypatch.setattr(provenance, "resolve_source_identity", lambda: dict(SOURCE_IDENTITY))
    failures.clear()
    result = resume_run(root)
    assert "state" not in result
    assert run_state.read_run_state(root)["phase"] == "succeeded"
    assert (root / "diagnostics/failed-bundle-001.json").read_bytes() == failed_bundle
    assert (root / "bundle-manifest.json").is_file()


def test_decomposition_run_runs_once_per_target_serially(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "decomposition"
    generate_decomposition_bundle(dataset)
    calls: list[str] = []
    monkeypatch.setattr(
        run_execution,
        "run_process",
        _fake_process(calls=calls),
    )

    result = runs.start(
        prepare_dataset(dataset),
        tmp_path / "run",
        _images(),
        cycles=1,
        timeout=5,
        purpose="decomposition",
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )

    assert result["manifest_version"] == "9.0"
    assert result["purpose"] == "decomposition"
    assert calls == list(TARGETS)
    assert result["execution"]["result_format"] == "csv"  # type: ignore[index]
    assert result["dataset"]["preset"] == "decomposition-sweep"  # type: ignore[index]
    assert {
        artifact["path"]
        for artifact in result["dataset"]["analysis_artifacts"]  # type: ignore[index,union-attr]
    } == {"dataset/design-cases.csv", "dataset/design.json"}
    state = _state(tmp_path / "run")
    for target in TARGETS:
        directory = tmp_path / "run" / "results" / "all" / "0001" / target
        manifest = read_object(directory / "result-manifest.json")
        unit = state["units"][f"decomposition-sweep-all::{target}"]
        assert not (directory / "results.csv").exists()
        assert (directory / "evidence.csv").is_file()
        assert manifest["results_schema_id"] == COMPONENT_SCHEMA_ID
        artifacts = unit["result"]["artifacts"]
        evidence = next(artifact for artifact in artifacts if artifact["role"] == "evidence")
        assert evidence["sha256"] == manifest["results_sha256"]
        assert {artifact["path"] for artifact in artifacts} == {
            "evidence.csv",
            "result-manifest.json",
        }
        assert all(len(artifact["sha256"]) == 64 for artifact in artifacts)
        assert all(
            artifact["size_bytes"] == (directory / artifact["path"]).stat().st_size
            for artifact in artifacts
        )


def test_decomposition_fast_resume_defers_same_size_tamper_to_verify(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = tmp_path / "decomposition"
    generate_decomposition_bundle(dataset)
    calls: list[str] = []
    monkeypatch.setattr(run_execution, "run_process", _fake_process(calls=calls))
    output = tmp_path / "run"
    images = _images()
    selected_targets = ("heatstress", "heatstress-r")
    runs.start(
        prepare_dataset(dataset),
        output,
        {target: images[target] for target in selected_targets},
        cycles=1,
        timeout=5,
        target_order=selected_targets,
        purpose="decomposition",
        wind_terrains=dict.fromkeys(
            CONFIGURABLE_WIND_TERRAIN_TARGETS.intersection(selected_targets), "urban"
        ),
    )
    run_lifecycle.finalize(output, pairwise=False)
    calls.clear()

    component = output / "results" / "all" / "0001" / "heatstress" / "evidence.csv"
    component.write_bytes(component.read_bytes().replace(b",30.0,", b",31.0,", 1))
    with pytest.raises(RunError, match="result CSV"):
        runs.verify(output, persist=False)

    resumed = resume_run(output)

    assert resumed["already_completed"] is True
    assert "state" not in resumed
    assert run_state.read_run_state(output)["phase"] == "succeeded"
    assert calls == []
    state = _state(output)
    assert len(state["units"]["decomposition-sweep-all::heatstress"]["attempts"]) == 1
    assert not (output / "diagnostics" / "recovery-bundle-001.json").exists()


@pytest.mark.parametrize("missing_evidence", [False, True])
def test_decomposition_finalize_always_writes_run_owned_analysis(
    tmp_path: Path, monkeypatch, missing_evidence: bool
) -> None:
    dataset = tmp_path / "decomposition"
    generate_decomposition_bundle(dataset)
    output = tmp_path / "run"
    monkeypatch.setattr(
        run_execution, "run_process", _fake_process(missing_evidence=missing_evidence)
    )
    images = _images()
    runs.start(
        prepare_dataset(dataset),
        output,
        {target: images[target] for target in TARGETS[:2]},
        cycles=1,
        timeout=5,
        target_order=TARGETS[:2],
        pairwise=False,
        purpose="decomposition",
        wind_terrains=dict.fromkeys(
            CONFIGURABLE_WIND_TERRAIN_TARGETS.intersection(TARGETS[:2]), "urban"
        ),
    )

    finalized = run_lifecycle.finalize(output, pairwise=False)

    assert set(finalized["analyses"]) == {"decomposition"}
    assert (output / "analysis" / "decomposition" / "report.md").is_file()
    assert not (output / "analysis" / "pairwise").exists()
    runs.verify(output, workers=1, persist=False)


def test_decomposition_analysis_failure_resumes_without_rerunning_targets(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = tmp_path / "decomposition"
    generate_decomposition_bundle(dataset)
    output = tmp_path / "run"
    calls: list[str] = []
    monkeypatch.setattr(run_execution, "run_process", _fake_process(calls=calls))
    images = _images()
    runs.start(
        prepare_dataset(dataset),
        output,
        {target: images[target] for target in TARGETS[:2]},
        cycles=1,
        timeout=5,
        target_order=TARGETS[:2],
        pairwise=False,
        purpose="decomposition",
        wind_terrains=dict.fromkeys(
            CONFIGURABLE_WIND_TERRAIN_TARGETS.intersection(TARGETS[:2]), "urban"
        ),
    )
    analyze = run_lifecycle.analyze_decomposition
    monkeypatch.setattr(
        run_lifecycle,
        "analyze_decomposition",
        lambda _root: (_ for _ in ()).throw(RuntimeError("simulated analysis failure")),
    )
    with pytest.raises(RuntimeError, match="simulated analysis failure"):
        run_lifecycle.finalize(output, pairwise=False)
    monkeypatch.setattr(run_lifecycle, "analyze_decomposition", analyze)
    calls.clear()

    resumed = resume_run(output)

    assert resumed["already_completed"] is False
    assert calls == []
    assert (output / "analysis" / "decomposition" / "report.md").is_file()
    assert (output / "diagnostics" / "failed-bundle-001.json").is_file()


def test_run_attempts_all_targets_then_resumes_only_failure(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    calls: list[str] = []
    failures = {"heatstress-jl"}
    monkeypatch.setattr(run_execution, "run_process", _fake_process(failures, calls))
    output = tmp_path / "run"
    with pytest.raises(RunError, match="failed execution units"):
        runs.start(
            prepare_dataset(dataset),
            output,
            _images(),
            cycles=1,
            timeout=5,
            wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
        )
    assert calls == list(TARGETS)
    partial = runs.verify(output)
    assert partial["status"] == "failed"
    failed_state = run_state.unit(output, "generator-n-all::heatstress-jl")
    assert failed_state is not None
    assert failed_state["status"] == "failed"

    failures.clear()
    calls.clear()
    resumed = runs.resume(output)
    assert calls == ["heatstress-jl"]
    assert resumed["status"] == "succeeded"
    retried_state = run_state.unit(output, "generator-n-all::heatstress-jl")
    assert retried_state is not None
    assert len(retried_state["attempts"]) == 2


def test_interrupt_after_all_units_complete_is_terminal_and_resumable(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    calls: list[str] = []
    monkeypatch.setattr(run_execution, "run_process", _fake_process(calls=calls))
    output = tmp_path / "run"
    record_summary = run_execution.record_scheduler_summary

    def interrupt_after_scheduler(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise KeyboardInterrupt

    monkeypatch.setattr(run_execution, "record_scheduler_summary", interrupt_after_scheduler)
    with pytest.raises(KeyboardInterrupt):
        runs.start(
            prepare_dataset(dataset),
            output,
            _images(),
            cycles=1,
            timeout=5,
            wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
        )

    state = _state(output)
    assert calls == list(TARGETS)
    assert state["phase"] == "failed"
    assert state["finished_at_utc"] is not None
    assert state["execution"]["status"] == "failed"
    assert state["execution"]["failure"] == "KeyboardInterrupt"
    assert {unit["status"] for unit in state["units"].values()} == {"succeeded"}

    run_state.set_phase(output, "running", section="execution", status="running")
    with pytest.raises(RunError, match="execution is not terminal"):
        runs.resume(output)

    run_state.set_phase(
        output,
        "failed",
        section="execution",
        status="failed",
        failure="KeyboardInterrupt",
        terminal=True,
    )
    monkeypatch.setattr(run_execution, "record_scheduler_summary", record_summary)
    calls.clear()
    resumed = runs.resume(output)

    assert resumed["resumed_execution"] is False
    assert resumed["status"] == "succeeded"
    assert calls == []


def test_resume_rejects_stale_source_and_audit_reports_it(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    calls: list[str] = []
    failures = {"heatstress-jl"}
    monkeypatch.setattr(run_execution, "run_process", _fake_process(failures, calls))
    output = tmp_path / "run"
    with pytest.raises(RunError):
        runs.start(
            prepare_dataset(dataset),
            output,
            _images(),
            cycles=1,
            timeout=5,
            wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
        )
    failures.clear()
    calls.clear()

    def current() -> dict[str, str]:
        return {**SOURCE_IDENTITY, "git_commit": "d" * 40}

    monkeypatch.setattr(provenance, "resolve_source_identity", current)
    with pytest.raises(RunError, match="source identity differs"):
        runs.resume(output)
    assert calls == []
    codes = {item["code"] for item in audit_run(output, source_resolver=current)["findings"]}
    assert "source-identity-differs" in codes


def test_verify_ignores_stale_source(tmp_path: Path, monkeypatch) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(run_execution, "run_process", _fake_process())
    output = tmp_path / "run"
    runs.start(
        prepare_dataset(dataset),
        output,
        _images(),
        cycles=1,
        timeout=5,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )
    assert runs.verify(output)["status"] == "succeeded"
    audit = audit_run(
        output,
        source_resolver=lambda: {**SOURCE_IDENTITY, "git_commit": "e" * 40},
    )
    assert audit["findings"][0]["code"] == "source-identity-differs"  # type: ignore[index]


def test_verify_ignores_changed_upstream_identity_but_audit_reports_it(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    monkeypatch.setattr(run_execution, "run_process", _fake_process())
    output = tmp_path / "run"
    runs.start(
        prepare_dataset(dataset),
        output,
        _images(),
        cycles=1,
        timeout=5,
        wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
    )
    original = check_target

    def changed(target: str) -> dict[str, object]:
        checked = original(target)
        if target == "kwodzicki-pywbgt":
            checked["upstream"] = {"kind": "package-version", "name": "pywbgt", "value": "9.9.9"}
        return checked

    assert runs.verify(output)["status"] == "succeeded"
    findings = audit_run(output, target_checker=changed)["findings"]
    assert any(item["code"] == "target-upstream-differs" for item in findings)  # type: ignore[index]


@pytest.mark.parametrize(("mode", "blocked"), [("absent", True), ("platform", False)])
def test_resume_requires_image_availability_but_not_recorded_platform(
    tmp_path: Path, monkeypatch, mode: str, blocked: bool
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    failures = {"heatstress-jl"}
    monkeypatch.setattr(run_execution, "run_process", _fake_process(failures))
    output = tmp_path / "run"
    with pytest.raises(RunError):
        runs.start(
            prepare_dataset(dataset),
            output,
            _images(),
            cycles=1,
            timeout=5,
            wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
        )

    def inspect(reference: str) -> dict[str, object]:
        if mode == "absent":
            raise ExecutionError("missing")
        return {
            "reference": reference,
            "resolved_id": reference,
            "platform": {**PLATFORM, "architecture": "arm64"},
        }

    monkeypatch.setattr(run_recovery, "inspect_image", inspect)
    failures.clear()
    if blocked:
        with pytest.raises(RunError, match="unavailable"):
            runs.resume(output)
    else:
        assert runs.resume(output)["status"] == "succeeded"


def test_resume_inspects_stored_ids_without_resolving_mutable_tags(
    tmp_path: Path, monkeypatch
) -> None:
    dataset = tmp_path / "dataset"
    generate_bundle(dataset)
    failures = {"heatstress-jl"}
    monkeypatch.setattr(run_execution, "run_process", _fake_process(failures))
    output = tmp_path / "run"
    with pytest.raises(RunError):
        runs.start(
            prepare_dataset(dataset),
            output,
            _images(),
            cycles=1,
            timeout=5,
            wind_terrains=dict.fromkeys(CONFIGURABLE_WIND_TERRAIN_TARGETS, "urban"),
        )
    failures.clear()
    inspected: list[str] = []

    def inspect(reference: str) -> dict[str, object]:
        inspected.append(reference)
        return {"reference": reference, "resolved_id": reference, "platform": dict(PLATFORM)}

    monkeypatch.setattr(run_recovery, "inspect_image", inspect)
    runs.resume(output)
    heatstress_jl_image = TARGETS.index("heatstress-jl") + 1
    assert inspected == ["sha256:" + f"{heatstress_jl_image:064x}"]


def test_canonical_projection_is_deterministic_and_normalizes_fixed_controls(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.csv"
    _write_rows(source, [_canonical_row("original")])
    left = project_canonical_workload(
        source, tmp_path / "left.csv", tmp_path / "left-map.csv", TARGETS[0]
    )
    right = project_canonical_workload(
        source, tmp_path / "right.csv", tmp_path / "right-map.csv", TARGETS[1]
    )
    assert left.input_sha256 == right.input_sha256
    row = next(csv.DictReader((tmp_path / "left.csv").open(encoding="ascii")))
    assert row["row_id"] == "wbgt-row-00000001"
    assert row["pressure_hpa"] == "1010" and row["direct_fraction"] == "0.8"
    assert (tmp_path / "left-map.csv").read_text() == (
        "projected_row_id,source_row_id\nwbgt-row-00000001,original\n"
    )


def test_run_result_identity_preserves_non_success_status(tmp_path: Path) -> None:
    workload = tmp_path / "workload.csv"
    _write_rows(workload, [_canonical_row("row-1")])
    output = tmp_path / "output"
    output.mkdir()
    results = (
        b"cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c,tg_status,tg_c,"
        b"tnwb_status,tnwb_c\n1,row-1,1,non-convergent,,non-convergent,,"
        b"non-convergent,\n"
    )
    (output / "results.csv").write_bytes(results)
    configuration_digest = "b" * 64
    manifest = {
        "cycles": 1,
        "format_version": 3,
        "image_id": "sha256:" + "a" * 64,
        "result_rows": 1,
        "results_sha256": hashlib.sha256(results).hexdigest(),
        "results_schema_id": COMPARISON_RESULT_SCHEMA_ID,
        "run_configuration_sha256": configuration_digest,
        "target_id": "kwodzicki-pywbgt",
    }
    (output / "result-manifest.json").write_bytes(canonical_json(manifest))
    identity = result_store("csv").verify(output, workload=workload, cycles=1)
    assert identity["statuses"] == {
        component: {"non-convergent": 1} for component in ("wbgt", "tg", "tnwb")
    }


def test_adapter_output_rejects_controller_manifest_as_adapter_report(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    (output / "results.csv").write_text(
        ",".join(RESULT_HEADER) + "\n1,row-1,1,ok,30,ok,30,ok,30\n",
        encoding="ascii",
    )
    (output / "result-manifest.json").write_bytes(canonical_json({"target_id": "kwodzicki-pywbgt"}))

    with pytest.raises(RunError, match="adapter report is unavailable"):
        bind_adapter_output(
            output,
            target="kwodzicki-pywbgt",
            cycles=1,
            configuration_sha256="b" * 64,
            image_id="sha256:" + "a" * 64,
            purpose="comparison",
            workload=tmp_path / "workload.csv",
        )
