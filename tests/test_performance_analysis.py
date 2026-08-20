from __future__ import annotations

import csv
import hashlib
from pathlib import Path

import pytest

from heatstressbench.app import provenance
from heatstressbench.app.analysis.performance import summarize_performance
from heatstressbench.app.config import template_yaml
from heatstressbench.app.run import performance as performance_run
from heatstressbench.app.run.service import execute_config, resume_run
from heatstressbench.errors import RunError
from heatstressbench.framework.execution import Measurement
from heatstressbench.framework.records import canonical_json, read_object


def _mount(command: list[str], destination: str) -> Path:
    value = next(item for item in command if f",dst={destination}" in item)
    return Path(value.split(",src=", 1)[1].split(",dst=", 1)[0])


def _performance_process(calls: list[str]):
    def execute(command: list[str], timeout: int, name: str, **kwargs: object) -> Measurement:
        del timeout
        target = name.split("-")[-2]
        calls.append(name)
        workload = _mount(command, "/input/workload.csv")
        output = _mount(command, "/output")
        cycles = int(command[-2])
        with workload.open(encoding="ascii", newline="") as stream:
            source_rows = list(csv.DictReader(stream))
        result = output / "results.csv"
        with result.open("w", encoding="ascii", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("cycle_ordinal", "row_id", "row_ordinal", "wbgt_status", "wbgt_c"))
            for cycle in range(1, cycles + 1):
                for ordinal, row in enumerate(source_rows, 1):
                    writer.writerow((cycle, row["row_id"], ordinal, "ok", "30"))
        (output / "result-manifest.json").write_bytes(
            canonical_json(
                {
                    "cycles": cycles,
                    "format_version": 2,
                    "result_rows": len(source_rows) * cycles,
                    "results_sha256": hashlib.sha256(result.read_bytes()).hexdigest(),
                    "results_schema_id": "hsb-wbgt-performance-results-csv-v2",
                    "target_id": target,
                }
            )
        )
        return Measurement(100, 0, False, 0)

    return execute


def test_performance_summary_uses_balanced_cyclic_schedule() -> None:
    observations = [
        {"target": target, "duration_ns": index + 1}
        for index, target in enumerate(("a", "b", "c", "b", "c", "a", "c", "a", "b"))
    ]
    result = summarize_performance(
        targets=("a", "b", "c"),
        rounds=3,
        observations=observations,
        logical_evaluations=100,
    )
    assert result["schedule"] == [
        ["a", "b", "c"],
        ["b", "c", "a"],
        ["c", "a", "b"],
    ]
    assert set(result["timing"]) == {"a", "b", "c"}


def test_performance_summary_rejects_noncyclic_observations() -> None:
    with pytest.raises(RunError, match="cyclic schedule"):
        summarize_performance(
            targets=("a", "b"),
            rounds=1,
            observations=[{"target": "b", "duration_ns": 1}],
            logical_evaluations=1,
        )


def test_performance_run_uses_standard_manifest_state_and_resume(
    tmp_path: Path, monkeypatch
) -> None:
    config = tmp_path / "performance.yaml"
    generated = template_yaml().replace("enabled: true", "enabled: false")
    generated = generated.replace("enabled: false", "enabled: true", 1)
    config.write_text(
        generated.replace("mode: comparison", "mode: performance")
        .replace("output_root: .hsb/runs", "output_root: performance-run")
        .replace("  cycles: 1\n", "")
        .replace("pairwise: true", "pairwise: false")
        + "\nperformance:\n  rounds: 2\n  warmup_rounds: 1\n  cycles: 1\n  cpu: null\n",
        encoding="utf-8",
    )
    image = {
        "reference": "hsb/heatstress:test",
        "resolved_id": "sha256:" + "1" * 64,
        "platform": {"os": "linux", "architecture": "amd64", "variant": None},
    }
    calls: list[str] = []
    phases: list[str] = []
    original_set_phase = performance_run.set_phase

    def record_phase(root: Path, phase: str, **kwargs: object) -> dict[str, object]:
        phases.append(phase)
        return original_set_phase(root, phase, **kwargs)

    monkeypatch.setattr(
        "heatstressbench.app.config.resolve._validate_environment", lambda *args: None
    )
    monkeypatch.setattr(
        "heatstressbench.app.run.resolution.resolve_images",
        lambda config, workspace: {"heatstress": image},
    )
    monkeypatch.setattr(
        provenance,
        "resolve_source_identity",
        lambda: {
            "version": "1.0.0.dev0",
            "git_commit": "a" * 40,
            "source_state": "clean",
            "source": "environment",
        },
    )
    monkeypatch.setattr(performance_run, "run_process", _performance_process(calls))
    monkeypatch.setattr(performance_run, "set_phase", record_phase)

    result = execute_config(config)

    root = Path(result["run"])
    manifest = read_object(root / "run-manifest.json")
    state = read_object(root / "state.json")
    assert manifest["mode"] == "performance"
    assert manifest["manifest_version"] == "4.0"
    assert "verification_workers" not in manifest["scheduler"]
    assert "finalizing" in phases
    assert "verifying" not in phases
    assert state["phase"] == "succeeded"
    assert len(state["units"]) == 4
    assert len(calls) == 4
    assert (root / "results/performance/observations.csv").is_file()
    assert (root / "results/performance/summary.json").is_file()
    assert (root / "bundle-manifest.json").is_file()
    assert not (root / "performance-progress.json").exists()
    state_bytes = (root / "state.json").read_bytes()
    bundle_bytes = (root / "bundle-manifest.json").read_bytes()
    resumed = resume_run(root)
    assert resumed["already_completed"] is True
    assert resumed["state"] == state
    assert len(calls) == 4
    assert (root / "state.json").read_bytes() == state_bytes
    assert (root / "bundle-manifest.json").read_bytes() == bundle_bytes
