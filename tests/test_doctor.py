from __future__ import annotations

import json
import subprocess
from pathlib import Path

from heatstressbench.app import doctor
from heatstressbench.app.cli import main


def _check(report: dict[str, object], check_id: str) -> dict[str, object]:
    return next(item for item in report["checks"] if item["id"] == check_id)  # type: ignore[index]


def test_packaged_resources_are_ready() -> None:
    assert doctor._resources().status == "ok"


def test_runtime_rejects_versions_outside_the_supported_range(monkeypatch) -> None:
    monkeypatch.setattr(doctor.sys, "version_info", (3, 15, 0))
    result = doctor._runtime()
    assert result.status == "error"
    assert result.remediation == "Install CPython 3.11 through 3.14."


def test_global_diagnosis_is_read_only_and_advisory(tmp_path: Path, monkeypatch) -> None:
    work_root = tmp_path / "missing" / "work"
    monkeypatch.setattr(doctor, "_docker", lambda required: doctor.Check("docker", "warning", "x"))
    monkeypatch.setattr(doctor, "_missing_modules", lambda modules: list(modules))
    monkeypatch.setattr(
        doctor,
        "capture_source_identity",
        lambda: {
            "git_commit": None,
            "source": "unavailable",
            "source_state": "unknown",
            "version": "test",
        },
    )

    report = doctor.diagnose(work_root)

    assert report["ready"] is True
    assert report["summary"] == {"ok": 3, "warning": 2, "error": 0, "skipped": 3}
    assert _check(report, "source")["status"] == "warning"
    assert _check(report, "extra:parquet")["status"] == "skipped"
    assert not work_root.exists()


def test_era5_preset_requires_docker_and_era5_extra(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(doctor, "_missing_modules", lambda modules: list(modules))
    monkeypatch.setattr(
        doctor, "_docker", lambda required: doctor.Check("docker", "error", "unavailable")
    )

    report = doctor.diagnose(tmp_path, "era5-global")

    assert report["ready"] is False
    assert report["summary"]["error"] == 2  # type: ignore[index]
    assert _check(report, "preset")["status"] == "ok"
    era5 = _check(report, "extra:era5")
    assert era5["status"] == "error"
    assert era5["remediation"] == "Run `uv sync --extra era5`."


def test_non_era5_preset_does_not_require_pyarrow(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(doctor, "_missing_modules", lambda modules: list(modules))
    monkeypatch.setattr(doctor, "_docker", lambda required: doctor.Check("docker", "ok", "ready"))

    report = doctor.diagnose(tmp_path, "generator-n")

    assert report["ready"] is True
    assert _check(report, "extra:parquet")["status"] == "skipped"
    assert _check(report, "extra:era5")["status"] == "skipped"


def test_nasa_preset_requires_parquet_extra(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(doctor, "_missing_modules", lambda modules: list(modules))
    monkeypatch.setattr(doctor, "_docker", lambda required: doctor.Check("docker", "ok", "ready"))

    report = doctor.diagnose(tmp_path, "nasa-power")

    assert report["ready"] is False
    parquet = _check(report, "extra:parquet")
    assert parquet["status"] == "error"
    assert parquet["remediation"] == "Run `uv sync --extra parquet`."


def test_docker_check_reports_linux_daemon(monkeypatch) -> None:
    monkeypatch.setattr(
        doctor.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, stdout="28.3.3 linux amd64\n", stderr=""
        ),
    )

    result = doctor._docker(required=True)

    assert result.status == "ok"
    assert "linux/amd64" in result.summary


def test_doctor_cli_emits_report_and_uses_readiness_exit_code(capsys, monkeypatch) -> None:
    report = {
        "checks": [{"id": "test", "status": "error", "summary": "not ready"}],
        "context": {"preset": "generator-n"},
        "ready": False,
        "summary": {"ok": 0, "warning": 0, "error": 1, "skipped": 0},
    }
    monkeypatch.setattr(doctor, "diagnose", lambda work_root, preset, **kwargs: report)

    assert main(["doctor", "--json"]) == 2
    assert json.loads(capsys.readouterr().out) == report
