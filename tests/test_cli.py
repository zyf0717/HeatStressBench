from __future__ import annotations

import importlib
import importlib.metadata
import json
import subprocess
import sys
from pathlib import Path

import pytest

from heatstressbench import __version__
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


def test_root_version_matches_installed_package(capsys) -> None:
    with pytest.raises(SystemExit, match="0"):
        parser().parse_args(["--version"])
    assert capsys.readouterr().out.strip() == f"hsb {__version__}"
    assert importlib.metadata.version("heatstressbench") == __version__


def test_target_bom_output_is_deterministic_and_source_resolved(capsys) -> None:
    assert main(["targets", "--json"]) == 0
    first = capsys.readouterr().out
    assert main(["targets", "--json"]) == 0
    assert capsys.readouterr().out == first
    targets = json.loads(first)["targets"]
    assert len(targets) == 11
    assert all(target["catalogue_sha256"] for target in targets)
    assert all(version["source"] for target in targets for version in target["versions"])


def test_data_operations_return_artifact_local_results(tmp_path: Path, capsys) -> None:
    bundle = tmp_path / "bundle"
    assert main(["data", "build", "generator-n", str(bundle)]) == 0
    result = _payload(capsys)
    assert result["output"] == str(bundle)
    assert (bundle / "manifest.json").is_file()
    assert "record" not in result

    assert main(["data", "verify", "generator-n", str(bundle)]) == 0
    assert _payload(capsys)["row_count"] > 0


def test_generator_n_build_accepts_custom_row_count(tmp_path: Path, capsys) -> None:
    bundle = tmp_path / "bundle"
    assert main(["data", "build", "generator-n", str(bundle), "--rows", "257"]) == 0
    assert _payload(capsys)["row_count"] == 257
    assert main(["data", "verify", "generator-n", str(bundle)]) == 0
    assert _payload(capsys)["row_count"] == 257


def test_decomposition_sweep_builds_and_verifies(tmp_path: Path, capsys) -> None:
    bundle = tmp_path / "decomposition"
    assert main(["data", "build", "decomposition-sweep", str(bundle)]) == 0
    result = _payload(capsys)
    assert result["row_count"] == 8_217  # type: ignore[index]
    assert result["case_count"] == 8_234  # type: ignore[index]
    assert main(["data", "verify", "decomposition-sweep", str(bundle)]) == 0
    assert _payload(capsys)["omitted_cases"] == 578


def test_obsolete_orchestration_surfaces_are_removed() -> None:
    for command in (
        ["run", "start", "dataset", "output"],
        ["workflow", "start", "numeric-comparison"],
    ):
        with pytest.raises(SystemExit):
            parser().parse_args(command)
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("heatstressbench.app.wbgt.decomposition.matched")
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("heatstressbench.app.runs")


def test_acquisition_cli_uses_only_inclusive_year_month_range() -> None:
    parsed = parser().parse_args(
        [
            "data",
            "acquire",
            "era5-global",
            "output",
            "--from",
            "2024-12",
            "--to",
            "2025-01",
        ]
    )
    assert parsed.from_month == "2024-12"
    assert parsed.to_month == "2025-01"
    with pytest.raises(SystemExit):
        parser().parse_args(
            ["data", "acquire", "era5-global", "output", "--year", "2025", "--month", "1"]
        )
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("heatstressbench.app.runs")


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
        lambda given_output, given_source: (
            calls.append(("verify", given_output, given_source)) or {"output": given_output}
        ),
    )

    assert (
        main(
            [
                "data",
                "build",
                "era5-global",
                str(output),
                "--source",
                str(source),
            ]
        )
        == 0
    )
    _payload(capsys)
    assert (
        main(
            [
                "data",
                "verify",
                "era5-global",
                str(output),
                "--source",
                str(source),
            ]
        )
        == 0
    )
    _payload(capsys)
    assert calls == [("build", output, source), ("verify", output, source)]


def test_failed_operation_has_no_detached_record(tmp_path: Path, capsys) -> None:
    assert main(["data", "verify", "generator-n", str(tmp_path / "missing")]) == 2
    assert "BundleError" in capsys.readouterr().err


def test_removed_evidence_surface_is_rejected() -> None:
    with pytest.raises(SystemExit):
        parser().parse_args(["--evidence-root", "records", "info"])
    with pytest.raises(SystemExit):
        parser().parse_args(["evidence", "list"])
    with pytest.raises(SystemExit):
        parser().parse_args(["data", "build", "generator-n", "bundle", "--pin", "x"])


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
        "heatstressbench.app.commands.targets.resolve_image_identity",
        lambda image: "sha256:" + "a" * 64,
    )
    monkeypatch.setattr(
        "heatstressbench.app.commands.targets.execute_unit",
        lambda unit: type(
            "Execution",
            (),
            {
                "artifact": object() if returncode == 0 else None,
                "measurement": Measurement(1, returncode, False),
            },
        )(),
    )
    monkeypatch.setattr(
        "heatstressbench.app.commands.targets.validate_wbgt_performance_output",
        lambda *args: {"statuses": {"ok": 1}},
    )

    result = main(
        [
            "--work-root",
            str(work_root),
            "target",
            "run",
            "heatstress-r",
            "image",
            str(workload),
        ]
    )

    assert result == expected_exit
    captured = capsys.readouterr()
    assert captured.out if expected_exit == 0 else captured.err
    assert not work_root.exists() or not any(work_root.iterdir())


def test_verify_workers_are_invocation_scoped(tmp_path: Path, capsys, monkeypatch) -> None:
    calls: list[tuple[Path, int | None]] = []

    def verify_run(
        root: Path, *, dataset_source: Path | None = None, workers: int | None = None
    ) -> dict[str, object]:
        del dataset_source
        calls.append((root, workers))
        return {"manifest": {}, "persisted": True, "run": str(root), "status": "succeeded"}

    monkeypatch.setattr("heatstressbench.app.commands.runs.verify_run", verify_run)
    run = tmp_path / "run"

    assert main(["verify", str(run), "--workers", "3", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["persisted"] is True
    assert calls == [(run, 3)]

    with pytest.raises(SystemExit):
        parser().parse_args(["verify", str(run), "--workers", "0"])
