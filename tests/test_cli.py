from __future__ import annotations

import importlib
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from heatstressbench.app.cli import main, parser
from heatstressbench.framework.execution import Measurement


def test_cli_does_not_eagerly_import_global_era5() -> None:
    command = [
        sys.executable,
        "-c",
        "import sys; import heatstressbench.app.cli; "
        "assert 'heatstressbench.app.data.era5.global_source' not in sys.modules",
    ]
    assert subprocess.run(command, check=False).returncode == 0


def _payload(capsys) -> dict[str, object]:
    return json.loads(capsys.readouterr().out)


def test_data_operations_return_artifact_local_results(tmp_path: Path, capsys) -> None:
    bundle = tmp_path / "bundle"
    assert main(["data", "build", "generator-n", str(bundle)]) == 0
    result = _payload(capsys)
    assert result["exploratory"] is True
    assert result["result"]["output"] == str(bundle)  # type: ignore[index]
    assert (bundle / "manifest.json").is_file()
    assert "record" not in result

    assert main(["data", "verify", "generator-n", str(bundle)]) == 0
    assert _payload(capsys)["result"]["row_count"] > 0  # type: ignore[index]


def test_generator_n_build_accepts_custom_row_count(tmp_path: Path, capsys) -> None:
    bundle = tmp_path / "bundle"
    assert main(["data", "build", "generator-n", str(bundle), "--rows", "257"]) == 0
    assert _payload(capsys)["result"]["row_count"] == 257  # type: ignore[index]
    assert main(["data", "verify", "generator-n", str(bundle)]) == 0
    assert _payload(capsys)["result"]["row_count"] == 257  # type: ignore[index]


def test_decomposition_sweep_builds_and_verifies(tmp_path: Path, capsys) -> None:
    bundle = tmp_path / "decomposition"
    assert main(["data", "build", "decomposition-sweep", str(bundle)]) == 0
    result = _payload(capsys)["result"]
    assert result["row_count"] == 8_217  # type: ignore[index]
    assert result["case_count"] == 8_234  # type: ignore[index]
    assert main(["data", "verify", "decomposition-sweep", str(bundle)]) == 0
    assert _payload(capsys)["result"]["omitted_cases"] == 578  # type: ignore[index]


def test_decomposition_analysis_cli_routes_options(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    calls = {}

    def analyze(campaign, *, docker):
        calls["analyze"] = (campaign, docker)
        return "analysis"

    def write(analysis, output, *, overwrite):
        calls["write"] = (analysis, output, overwrite)
        return {"output": str(output)}

    monkeypatch.setattr(
        "heatstressbench.app.wbgt.decomposition.analyze_decomposition", analyze
    )
    monkeypatch.setattr(
        "heatstressbench.app.wbgt.decomposition.write_decomposition_analysis", write
    )
    campaign = tmp_path / "campaign"
    output = tmp_path / "analysis"
    docker = tmp_path / "docker"
    assert (
        main(
            [
                "campaign",
                "analyze-decomposition",
                str(campaign),
                "--output",
                str(output),
                "--docker",
                str(docker),
                "--overwrite",
            ]
        )
        == 0
    )
    assert calls["analyze"] == (campaign, docker)
    assert calls["write"] == ("analysis", output, True)
    assert _payload(capsys)["result"]["output"] == str(output)


def test_matched_state_cli_and_public_module_are_removed() -> None:
    with pytest.raises(SystemExit):
        parser().parse_args(
            ["campaign", "analyze-decomposition", "campaign", "--matched-top-n", "3"]
        )
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("heatstressbench.app.wbgt.decomposition.matched")


def test_global_era5_profile_builds_and_verifies_monthly_descriptor(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    source = tmp_path / "acquired"
    output = tmp_path / "dataset"
    calls: list[tuple[str, Path, Path | None]] = []
    monkeypatch.setattr(
        "heatstressbench.app.data.era5.monthly.build_monthly_era5_bundle",
        lambda given_source, given_output: (
            calls.append(("build", given_output, given_source)) or {"output": given_output}
        ),
    )
    monkeypatch.setattr(
        "heatstressbench.app.data.era5.monthly.verify_monthly_era5_bundle",
        lambda given_output: (
            calls.append(("verify", given_output, None)) or {"output": given_output}
        ),
    )

    assert (
        main(
            [
                "data",
                "build",
                "era5-global-2025",
                str(output),
                "--source",
                str(source),
            ]
        )
        == 0
    )
    _payload(capsys)
    assert main(["data", "verify", "era5-global-2025", str(output)]) == 0
    _payload(capsys)
    assert calls == [("build", output, source), ("verify", output, None)]


def test_failed_operation_has_no_detached_record(tmp_path: Path, capsys) -> None:
    assert main(["data", "verify", "generator-n", str(tmp_path / "missing")]) == 2
    result = _payload(capsys)
    assert result["type"] == "BundleError"
    assert "record" not in result


def test_removed_evidence_surface_is_rejected() -> None:
    with pytest.raises(SystemExit):
        parser().parse_args(["--evidence-root", "records", "info"])
    with pytest.raises(SystemExit):
        parser().parse_args(["evidence", "list"])
    with pytest.raises(SystemExit):
        parser().parse_args(["data", "build", "generator-n", "bundle", "--pin", "x"])


def test_run_defaults_to_durable_root_and_uses_direct_input_binding(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    source = tmp_path / "input"
    source.mkdir()
    captured: dict[str, object] = {}

    def fake_start(definition, inputs, workspace):
        captured.update({"definition": definition, "inputs": inputs, "workspace": workspace})
        return {"workspace": workspace}

    monkeypatch.setattr("heatstressbench.app.cli.runs.start", fake_start)
    assert (
        main(
            [
                "--work-root",
                str(tmp_path / "work"),
                "run",
                "start",
                "numeric-comparison",
                "--input",
                f"dataset={source}",
            ]
        )
        == 0
    )
    _payload(capsys)
    assert captured["inputs"] == {"dataset": source.resolve()}
    assert Path(captured["workspace"]).parent == Path(".hsb/runs")  # type: ignore[arg-type]


@pytest.mark.parametrize(("returncode", "expected_exit"), [(0, 0), (2, 2)])
def test_target_execution_check_always_cleans_workspace(
    tmp_path: Path,
    capsys,
    monkeypatch,
    returncode: int,
    expected_exit: int,
) -> None:
    workload = tmp_path / "workload.csv"
    workload.write_text(
        "row_id,air_temperature_c,dew_point_c,wind_speed_m_s,solar_radiation_w_m2,"
        "timestamp_utc,longitude_deg_east,latitude_deg_north,pressure_hpa,direct_fraction\n"
        "row-1,30,20,2,500,2025-03-21T12:00:00Z,103,1,1010,0.8\n",
        encoding="ascii",
    )
    work_root = tmp_path / "work"
    monkeypatch.setattr(
        "heatstressbench.app.cli.resolve_image_identity", lambda image: "sha256:" + "a" * 64
    )
    monkeypatch.setattr(
        "heatstressbench.app.cli.run_process",
        lambda command, timeout, name: Measurement(1, returncode, False),
    )
    monkeypatch.setattr(
        "heatstressbench.app.cli.validate_wbgt_performance_output",
        lambda *args: {"statuses": {"ok": 1}},
    )

    result = main(
        [
            "--work-root",
            str(work_root),
            "target",
            "check",
            "heatstress-r",
            "--image",
            "image",
            "--workload",
            str(workload),
            "--configuration",
            "generated-common",
        ]
    )

    assert result == expected_exit
    _payload(capsys)
    assert not work_root.exists() or not any(work_root.iterdir())


def test_campaign_cli_resolves_images_before_start(tmp_path: Path, capsys, monkeypatch) -> None:
    resolved = {"target": {"reference": "tag", "resolved_id": "sha256:" + "a" * 64}}
    monkeypatch.setattr("heatstressbench.app.cli.campaigns.resolve_images", lambda values: resolved)
    monkeypatch.setattr(
        "heatstressbench.app.cli.campaigns.start",
        lambda dataset, output, images, cycles, timeout: {
            "cycles": cycles,
            "dataset": str(dataset),
            "images": images,
            "output": str(output),
            "timeout": timeout,
        },
    )
    assert (
        main(
            [
                "campaign",
                "start",
                str(tmp_path / "data"),
                str(tmp_path / "campaign"),
                "--image",
                "target=tag",
                "--cycles",
                "2",
                "--timeout",
                "7",
            ]
        )
        == 0
    )
    result = _payload(capsys)["result"]
    assert result["images"] == resolved  # type: ignore[index]
    assert result["timeout"] == 7  # type: ignore[index]


def test_campaign_cli_uses_row_scaled_timeout_by_default(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    monkeypatch.setattr("heatstressbench.app.cli.campaigns.resolve_images", lambda values: {})
    monkeypatch.setattr(
        "heatstressbench.app.cli.campaigns.start",
        lambda dataset, output, images, cycles, timeout: {"timeout": timeout},
    )

    assert (
        main(
            [
                "campaign",
                "start",
                str(tmp_path / "data"),
                str(tmp_path / "campaign"),
                "--image",
                "target=tag",
            ]
        )
        == 0
    )

    assert _payload(capsys)["result"]["timeout"] is None  # type: ignore[index]


@pytest.mark.parametrize("action", ["resume", "verify"])
def test_campaign_cli_lifecycle_paths(tmp_path: Path, capsys, monkeypatch, action: str) -> None:
    output = tmp_path / "campaign"
    called: list[Path] = []
    monkeypatch.setattr(
        f"heatstressbench.app.cli.campaigns.{action}",
        lambda path: called.append(path) or {"status": "succeeded"},
    )
    assert main(["campaign", action, str(output)]) == 0
    assert _payload(capsys)["result"] == {"status": "succeeded"}
    assert called == [output]


def test_campaign_cli_forwards_sharded_era5_options(tmp_path: Path, monkeypatch) -> None:
    resolved = {"target": {"reference": "tag", "resolved_id": "sha256:" + "a" * 64}}
    captured: dict[str, object] = {}
    monkeypatch.setattr("heatstressbench.app.cli.campaigns.resolve_images", lambda values: resolved)

    def start(dataset: Path, output: Path, images: object, **options: object) -> dict[str, str]:
        captured.update({"dataset": dataset, "images": images, "output": output, **options})
        return {"status": "succeeded"}

    monkeypatch.setattr("heatstressbench.app.cli.campaigns.start", start)
    assert (
        main(
            [
                "campaign",
                "start",
                str(tmp_path / "dataset"),
                str(tmp_path / "campaign"),
                "--image",
                "target=tag",
                "--max-rows-per-shard",
                "240",
                "--workers",
                "4",
                "--materializers",
                "2",
                "--verification-workers",
                "3",
                "--diagnostics",
                "--date-from",
                "2025-01-02",
                "--date-to",
                "2025-01-03",
            ]
        )
        == 0
    )
    assert captured["maximum_rows_per_shard"] == 240
    assert captured["maximum_workers"] == 4
    assert captured["maximum_materializers"] == 2
    assert captured["verification_workers"] == 3
    assert captured["diagnostics"] is True
    assert captured["date_from"] == date(2025, 1, 2)
    assert captured["date_to"] == date(2025, 1, 3)

    rebound: list[tuple[Path, Path, int]] = []
    monkeypatch.setattr(
        "heatstressbench.app.cli.campaigns.verify",
        lambda output, dataset, verification_workers: (
            rebound.append((output, dataset, verification_workers))
            or {"status": "succeeded"}
        ),
    )
    assert (
        main(
            [
                "campaign",
                "verify",
                str(tmp_path / "campaign"),
                "--dataset",
                str(tmp_path / "moved"),
                "--verification-workers",
                "3",
            ]
        )
        == 0
    )
    assert rebound == [(tmp_path / "campaign", tmp_path / "moved", 3)]


def test_campaign_cli_forwards_selected_targets(tmp_path: Path, monkeypatch) -> None:
    selected = ("heatstress-r", "pywbgt")
    resolved = {target: {"reference": target} for target in selected}
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        "heatstressbench.app.cli.campaigns.resolve_images",
        lambda values, *, targets: resolved if targets == selected else {},
    )
    monkeypatch.setattr(
        "heatstressbench.app.cli.campaigns.start",
        lambda dataset, output, images, **options: captured.update(options)
        or {"status": "succeeded"},
    )

    assert main(
        [
            "campaign",
            "start",
            str(tmp_path / "dataset"),
            str(tmp_path / "campaign"),
            "--target",
            "pywbgt",
            "--target",
            "heatstress-r",
            "--image",
            "heatstress-r=image-r",
            "--image",
            "pywbgt=image-py",
        ]
    ) == 0
    assert captured["target_order"] == selected


@pytest.mark.parametrize("workers", ["0", "-1"])
def test_campaign_cli_rejects_nonpositive_workers(
    tmp_path: Path, capsys, monkeypatch, workers: str
) -> None:
    monkeypatch.setattr(
        "heatstressbench.app.cli.campaigns.resolve_images",
        lambda values: pytest.fail("images must not be resolved"),
    )

    assert (
        main(
            [
                "campaign",
                "start",
                str(tmp_path / "dataset"),
                str(tmp_path / "campaign"),
                "--image",
                "target=tag",
                "--workers",
                workers,
            ]
        )
        == 2
    )
    assert _payload(capsys)["error"] == "--workers must be a positive integer"


@pytest.mark.parametrize("materializers", ["0", "-1"])
def test_campaign_cli_rejects_nonpositive_materializers(
    tmp_path: Path, capsys, monkeypatch, materializers: str
) -> None:
    monkeypatch.setattr(
        "heatstressbench.app.cli.campaigns.resolve_images",
        lambda values: pytest.fail("images must not be resolved"),
    )

    assert (
        main(
            [
                "campaign",
                "start",
                str(tmp_path / "dataset"),
                str(tmp_path / "campaign"),
                "--image",
                "target=tag",
                "--materializers",
                materializers,
            ]
        )
        == 2
    )
    assert _payload(capsys)["error"] == "--materializers must be a positive integer"


@pytest.mark.parametrize("action", ["start", "resume", "verify"])
def test_campaign_cli_rejects_nonpositive_verification_workers(
    tmp_path: Path, capsys, monkeypatch, action: str
) -> None:
    monkeypatch.setattr(
        "heatstressbench.app.cli.campaigns.resolve_images",
        lambda values: pytest.fail("images must not be resolved"),
    )
    command = ["campaign", action, str(tmp_path / "campaign")]
    if action == "start":
        command.extend([str(tmp_path / "output"), "--image", "target=tag"])
    command.extend(["--verification-workers", "0"])

    assert main(command) == 2
    assert _payload(capsys)["error"] == "--verification-workers must be a positive integer"
