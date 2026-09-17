"""Behavioral regressions for adapter configuration, controls, and native results."""

from __future__ import annotations

import csv
import hashlib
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
            str(RESOURCES / "adapter-shared/adapter-dispatch.sh"),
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
    path = RESOURCES / "adapter-shared/runner.py"
    spec = importlib.util.spec_from_file_location("component_regression", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config = tmp_path / "config.json"
    config.write_text("{}")
    monkeypatch.setattr(
        sys, "argv", [str(path), "missing", str(tmp_path), target, "comparison", "1", str(config)]
    )
    with pytest.raises(SystemExit):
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
            str(RESOURCES / "targets/mdljts-wbgt/adapters/adapter.R"),
            str(config),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == (
        "1010,1010,1010,1010" if variant == "generated" else "700,850,1010,1100"
    )


@pytest.mark.parametrize("averaging_period", [1.0, 60.0])
def test_kwodzicki_native_calculation_preserves_solar_input(monkeypatch, averaging_period):
    adapter = load_python_adapter("kwodzicki-pywbgt", "adapter.py", monkeypatch)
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
        adapter.calculate(arrays, times, 1, averaging_period)
    np.testing.assert_array_equal(arrays["solar_radiation_w_m2"], [2000, 200])
    assert all(np.array_equal(value, [2000, 200]) for value in seen)


@pytest.mark.parametrize("purpose", ["performance", "comparison", "decomposition"])
def test_python_runner_preserves_statuses_and_execution_frequency(tmp_path, monkeypatch, purpose):
    import runner

    calls = {"performance": 0, "components": 0}
    values = np.array([30.0, np.nan, np.inf, -np.inf])

    def performance(workload):
        calls["performance"] += 1
        return values, None

    def components(workload, evidence):
        calls["components"] += 1
        assert evidence == (purpose == "decomposition")
        return values, values, values, (values,) * 9 if evidence else ()

    target = SimpleNamespace(
        TARGET_ID="thermofeel",
        prepare=lambda *args: (["a", "b", "c", "d"],),
        performance=performance,
        components=components,
        metadata=lambda *args: {},
    )
    monkeypatch.setattr(runner, "load_target", lambda: target)
    monkeypatch.setenv("HSB_IMAGE_ID", "sha256:" + "1" * 64)
    config = tmp_path / "config.json"
    config.write_bytes(resolve_target_configuration("thermofeel", "era5").content)
    runner.main(["unused", str(tmp_path), "thermofeel", purpose, "3", str(config)])
    with (
        tmp_path / ("evidence.csv" if purpose == "decomposition" else "results.csv")
    ).open() as stream:
        rows = list(csv.DictReader(stream))
    assert [row["wbgt_status"] for row in rows] == [
        "ok",
        "non-convergent",
        "non-finite",
        "non-finite",
    ] * 3
    assert [row["wbgt_c"] for row in rows] == ["30.0", "", "", ""] * 3
    assert calls == (
        {"performance": 3, "components": 0}
        if purpose == "performance"
        else {"performance": 0, "components": 1}
    )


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
            str(RESOURCES / "adapter-shared/adapter-dispatch.sh"),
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
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "image runtime is invalid" in result.stderr


@pytest.mark.parametrize("purpose", ["performance", "comparison", "decomposition"])
def test_r_runner_serializes_chunk_boundaries_and_reexecutes_cycles(tmp_path, purpose):
    executable = shutil.which("Rscript")
    if executable is None:
        pytest.skip("R runtime is unavailable")
    adapter = tmp_path / "adapter.R"
    adapter.write_text("""
TARGET_ID <- "test"
prepare <- function(...) {
  n <- 50003L
  calls <- 0L
  values <- rep(30.123456789012345, n)
  values[50000:50003] <- c(NA_real_, Inf, -Inf, 1.2345678901234567)
  result <- component_result(values, values, values, errors = seq_len(n) == 1L,
                             evidence = function(ordinal, wet) rep(as.numeric(ordinal), 9L))
  list(row_ids = sprintf("row-%d", seq_len(n)), metadata = '"target_version":"test"',
       performance = function() { calls <<- calls + 1L; result$duration <- calls; result },
       components = function(emit) { calls <<- calls + 1L;
         writeLines(as.character(calls), "CALL_COUNT_PATH"); emit(seq_len(n), result) })
}
""")
    adapter.write_text(
        adapter.read_text().replace("CALL_COUNT_PATH", (tmp_path / "calls").as_posix())
    )
    script = tmp_path / "runner.R"
    script.write_text(
        (RESOURCES / "adapter-shared/runner.R")
        .read_text()
        .replace("/opt/adapter.R", adapter.as_posix())
    )
    # A backslash exercises checksum filename escaping across supported hosts.
    config = tmp_path / "config\\input.json"
    config.parent.mkdir(exist_ok=True)
    config.write_text("{}")
    process = subprocess.run(
        [
            executable,
            "--vanilla",
            str(script),
            "unused",
            str(tmp_path),
            "test",
            purpose,
            "2",
            str(config),
        ],
        env={"PATH": "/usr/bin:/bin", "HSB_IMAGE_ID": "sha256:" + "1" * 64},
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert process.returncode == 0, process.stderr
    artifact = "evidence.csv" if purpose == "decomposition" else "results.csv"
    with (tmp_path / artifact).open() as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 100006
    for cycle in range(2):
        chunk = rows[cycle * 50003 : (cycle + 1) * 50003]
        assert [int(row["row_ordinal"]) for row in chunk] == list(range(1, 50004))
        assert all(row["cycle_ordinal"] == str(cycle + 1) for row in chunk)
        assert [row["wbgt_status"] for row in chunk[-4:]] == [
            "non-convergent",
            "non-finite",
            "non-finite",
            "ok",
        ]
        assert [row["wbgt_c"] for row in chunk[-4:-1]] == ["", "", ""]
        assert float(chunk[-1]["wbgt_c"]) == 1.2345678901234567
        assert float(chunk[1]["wbgt_c"]) == 30.123456789012345
        assert chunk[0]["wbgt_status"] == "target-error"
        if purpose == "decomposition":
            assert chunk[-1]["effective_pressure_hpa"] == "50003"
    if purpose == "performance":
        report = json.loads((tmp_path / "adapter-report.json").read_text())
        assert report["compute_duration_ns"] == 3  # First call returns 1; second returns 2.
        assert report["run_configuration_sha256"] == hashlib.sha256(config.read_bytes()).hexdigest()
        assert (
            report["results_sha256"]
            == hashlib.sha256((tmp_path / artifact).read_bytes()).hexdigest()
        )
    else:
        assert (tmp_path / "calls").read_text().strip() == "2"
