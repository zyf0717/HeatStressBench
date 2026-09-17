"""Behavioral regressions for adapter configuration, controls, and native results."""

from __future__ import annotations

import csv
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from heatstressbench.app.targets.capabilities import resolve_target_configuration

RESOURCES = Path(__file__).parents[1] / "src/heatstressbench/app/resources"


def load_python_adapter(target, name, monkeypatch):
    directory = RESOURCES / "targets" / target / "adapters"
    monkeypatch.syspath_prepend(str(directory))
    monkeypatch.setitem(sys.modules, "pywbgt", SimpleNamespace())
    monkeypatch.setitem(
        sys.modules, "metpy.units", SimpleNamespace(units=SimpleNamespace(Quantity=lambda v, u: v))
    )
    spec = importlib.util.spec_from_file_location("regression_adapter", directory / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("purpose", ["comparison", "decomposition", "performance"])
@pytest.mark.parametrize(
    "changes",
    [
        None,
        {"format_version": 30},
        {"target_id": "meteor"},
        {"operation_id": "wrong"},
        {"mode": "wrong"},
    ],
)
def test_dispatch_rejects_configuration_before_target_execution(tmp_path, purpose, changes):
    shell = shutil.which("sh")
    if shell is None:
        pytest.skip("POSIX shell is unavailable")
    config = dict(resolve_target_configuration("thermofeel", "era5").value)
    config = {} if changes is None else {**config, **changes}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config, separators=(",", ":")))
    result = subprocess.run(
        [
            shell,
            str(RESOURCES / "targets/adapter-dispatch.sh"),
            "missing-input",
            str(tmp_path),
            "thermofeel",
            purpose,
            "1",
            str(path),
        ],
        env={
            "PATH": str(Path(shell).parent),
            "HSB_ADAPTER_RUNTIME": "python",
            "HSB_ADAPTER_SUFFIX": "py",
            "HSB_WORKLOAD_PROFILE": "era5-base",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "run configuration" in result.stderr
    assert not (tmp_path / "adapter-report.json").exists()


@pytest.mark.parametrize("target", ["thermofeel", "kwodzicki-pywbgt", "kong-huber-pywbgt"])
def test_python_components_reject_empty_configuration(tmp_path, target, monkeypatch):
    path = RESOURCES / "decomposition-adapters/decomposition-adapter.py"
    spec = importlib.util.spec_from_file_location("component_regression", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config = tmp_path / "config.json"
    config.write_text("{}")
    monkeypatch.setattr(
        sys, "argv", [str(path), "missing", str(tmp_path / "result.csv"), "1", target, str(config)]
    )
    with pytest.raises(RuntimeError, match="run configuration differs"):
        module.main()


@pytest.mark.parametrize("variant", ["generated", "decomposition", "era5"])
def test_mdljts_preserves_row_pressure_when_configured(tmp_path, variant):
    executable = shutil.which("Rscript")
    if executable is None:
        pytest.skip("R runtime is unavailable")
    config = tmp_path / "config.json"
    config.write_bytes(
        resolve_target_configuration("mdljts-wbgt", variant, wind_terrain="urban").content
    )
    result = subprocess.run(
        [
            executable,
            "--vanilla",
            "-e",
            """
args <- commandArgs(trailingOnly = TRUE)
source(args[[1]])
text <- paste(readLines(args[[2]]), collapse = "")
native <- grepl('\"mode\":\"native-use\"', text, fixed = TRUE)
controls <- mdljts_controls(data.frame(pressure_hpa = c(700, 850, 1010, 1100)), native, text)
cat(controls$pressure, sep = ",")
""",
            str(RESOURCES / "targets/mdljts-wbgt/adapters/adapter-common.R"),
            str(config),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == (
        "1010,1010,1010,1010" if variant == "generated" else "700,850,1010,1100"
    )


@pytest.mark.parametrize("name", ["adapter-era5.py", "adapter-realistic.py"])
def test_kwodzicki_native_calculation_preserves_solar_input(monkeypatch, name):
    adapter = load_python_adapter("kwodzicki-pywbgt", name, monkeypatch)
    arrays = {
        field: np.ones(2)
        for field in adapter.HEADER[1:]
        if field not in {"timestamp_utc", "source_interval_start_utc"}
    }
    arrays["solar_radiation_w_m2"] = np.array([2000.0, 200.0])
    seen = []

    def calculate(*args, **kwargs):
        seen.append(args[3].copy())
        args[3][:] = 0
        result = SimpleNamespace(to=lambda unit: SimpleNamespace(magnitude=np.full(2, 30.0)))
        return (result,) * 4

    adapter.pywbgt.wbgt = calculate
    times = np.full(2, np.datetime64("2025-01-01T01:00:00"))
    for _ in range(2):
        adapter.calculate(arrays, times, 1)
    np.testing.assert_array_equal(arrays["solar_radiation_w_m2"], [2000, 200])
    assert all(np.array_equal(value, [2000, 200]) for value in seen)


@pytest.mark.parametrize("target", ["thermofeel", "kwodzicki-pywbgt"])
@pytest.mark.parametrize("name", ["adapter-era5.py", "adapter-realistic.py"])
def test_native_python_statuses_distinguish_infinity(tmp_path, monkeypatch, target, name):
    adapter = load_python_adapter(target, name, monkeypatch)
    values = np.array([30.0, np.nan, np.inf, -np.inf])
    loaded = ([f"row-{i}" for i in range(4)], {}, np.zeros(4))
    if target == "kwodzicki-pywbgt":
        loaded = (*loaded, np.zeros(4))
    monkeypatch.setattr(adapter, "load", lambda *a, **k: loaded)
    monkeypatch.setattr(adapter, "calculate", lambda *a: values)
    monkeypatch.setattr(adapter.importlib.metadata, "version", lambda name: "test")
    monkeypatch.setenv("HSB_IMAGE_ID", "sha256:" + "1" * 64)
    config = tmp_path / "config.json"
    variant = "era5" if name == "adapter-era5.py" else "nasa-power"
    config.write_bytes(
        resolve_target_configuration(
            target, variant, wind_terrain="urban" if target == "kwodzicki-pywbgt" else None
        ).content
    )
    adapter.main(["unused.csv", str(tmp_path), "1", str(config)])
    with (tmp_path / "results.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    assert [row["wbgt_status"] for row in rows] == [
        "ok",
        "non-convergent",
        "non-finite",
        "non-finite",
    ]
    assert [row["wbgt_c"] for row in rows] == ["30.0", "", "", ""]


def test_mdljts_diagnostic_helper_receives_each_rows_terrain(tmp_path):
    compiler = shutil.which("gcc")
    if compiler is None or sys.platform == "win32":
        pytest.skip("POSIX C compiler is unavailable")
    (tmp_path / "wbgt.h").write_text("""
#define REF_HEIGHT 2.0
#define MIN_SPEED 0.13
static void calc_solar_parameters(int y, int m, double d, double lat, double lon,
                                 double *solar, double *cosine, double *direct) {
    *cosine = 0.5; *direct = 0.5;
}
static int stab_srdt(int day, double wind, double solar, double dT) { return 3; }
static double est_wind_speed(double wind, double height, int stability, int urban) {
    return wind + urban;
}
static double esat(double temperature, int phase) { return 1; }
static double emis_atm(double temperature, double humidity) { return 1; }
""")
    binary = tmp_path / "diagnostic"
    subprocess.run(
        [
            compiler,
            "-std=c11",
            "-I",
            str(tmp_path),
            str(RESOURCES / "targets/mdljts-wbgt/adapters/diagnostic.c"),
            "-lm",
            "-o",
            str(binary),
        ],
        check=True,
        capture_output=True,
    )
    payload = tmp_path / "input.csv"
    header = (
        "row_id,year,month,day,hour,minute,latitude_deg_north,longitude_deg_east,"
        "air_temperature_c,relative_humidity_percent,wind_speed_m_s,"
        "solar_radiation_w_m2,pressure_hpa,tnwb_status,tnwb_c,urban\n"
    )
    payload.write_text(
        header
        + "rural,2025,1,1,12,30,0,0,30,50,2,500,1010,ok,25,0\n"
        + "urban,2025,1,1,12,30,0,0,30,50,2,500,1010,ok,25,1\n"
    )
    output = tmp_path / "output.csv"
    command = [str(binary), str(payload), str(output), "10", "-0.052"]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    with output.open() as stream:
        assert [float(row["effective_wind_speed_m_s"]) for row in csv.DictReader(stream)] == [2, 3]
    payload.write_text(header + "bad,2025,1,1,12,30,0,0,30,50,2,500,1010,ok,25,2\n")
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 2
    assert "diagnostic terrain differs" in result.stderr


@pytest.mark.parametrize(
    "target",
    [
        "heatstress",
        "heatstress-r",
        "meteor",
        "heatstress-jl",
        "mdljts-wbgt",
        "argonne-liljegren-c",
        "thermofeel",
        "kwodzicki-pywbgt",
        "kong-huber-pywbgt",
    ],
)
@pytest.mark.parametrize("variant", ["generated", "decomposition"])
def test_dispatch_does_not_confuse_control_modes_with_root_mode(tmp_path, target, variant):
    config = tmp_path / "config.json"
    config.write_bytes(
        resolve_target_configuration(
            target,
            variant,
            wind_terrain="rural"
            if target in {"heatstress-jl", "mdljts-wbgt", "argonne-liljegren-c", "kwodzicki-pywbgt"}
            else None,
        ).content
    )
    result = subprocess.run(
        [
            "sh",
            str(RESOURCES / "targets/adapter-dispatch.sh"),
            "unused.csv",
            str(tmp_path),
            target,
            "comparison",
            "1",
            str(config),
        ],
        env={
            "PATH": "/usr/bin:/bin",
            "HSB_WORKLOAD_PROFILE": "canonical-2m",
            "HSB_ADAPTER_RUNTIME": "validation-sentinel",
            "HSB_ADAPTER_SUFFIX": "unused",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "image runtime is invalid" in result.stderr
