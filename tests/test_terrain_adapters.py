"""Execute native adapters against kernels that expose their received terrain flag."""

from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from heatstressbench.app.targets.capabilities import resolve_target_configuration
from heatstressbench.app.wbgt.realistic import BASE_HEADER, JULIA_HEADER, KWODZICKI_PYWBGT_HEADER

RESOURCES = Path(__file__).parents[1] / "src/heatstressbench/app/resources/targets"
TARGETS = ("argonne-liljegren-c", "heatstress-jl", "kwodzicki-pywbgt", "mdljts-wbgt")


@pytest.fixture(
    scope="module",
    params=[(target, purpose) for target in TARGETS for purpose in ("performance", "comparison")],
)
def adapter(request, tmp_path_factory):
    target, purpose = request.param
    components = RESOURCES.parent / "decomposition-adapters"
    root = tmp_path_factory.mktemp(target)
    source = RESOURCES / target / "adapters"
    environment = {**os.environ, "HSB_IMAGE_ID": "sha256:" + "1" * 64, "HSB_DIAGNOSTICS": "0"}
    if target == "argonne-liljegren-c":
        compiler = shutil.which("gcc")
        if compiler is None or os.name == "nt":
            pytest.skip("native C fixture requires a POSIX C compiler")
        kernel = root / "kernel.c"
        kernel.write_text("""
#include <math.h>
float esat(double temperature, int phase) { return 1.0f; }
int calc_solar_parameters(int y, int m, double d, double lat, double lon,
                         double *solar, double *cza, double *fdir) { return 0; }
double emis_atm(double t, double rh) { return 0; }
int calc_wbgt(int y, int m, int d, int h, int minute, int gmt, int avg,
    double lat, double lon, double solar, double pressure, double air, double rh,
    double wind, double height, double dT, int urban,
    float *speed, float *globe, float *wet, float *psych, float *wbgt) {
    *wbgt = *globe = *wet = 30.0f + urban;
    if (pressure == 1001) *wbgt = INFINITY;
    return 0;
}
""")
        binary = root / "adapter"
        built = subprocess.run(
            [
                compiler,
                "-std=c99",
                "-Wall",
                "-Wextra",
                str(
                    components / "decomposition-adapter.c"
                    if purpose == "comparison"
                    else source / "adapter-realistic.c"
                ),
                "-I",
                str(source),
                str(kernel),
                "-lm",
                "-o",
                str(binary),
            ],
            capture_output=True,
            text=True,
        )
        assert built.returncode == 0, built.stderr
        command = [str(binary)]
    elif target == "kwodzicki-pywbgt":
        shutil.copy(source / "adapter-era5.py", root)
        shutil.copy(source / "realistic_timestamp.py", root)
        (root / "pywbgt.py").write_text("""
import numpy as np
class Result:
    def __init__(self, value): self.magnitude = value
    def to(self, unit): return self
def wbgt(*args, urban, **kwargs):
    assert urban.dtype == np.int32
    assert len(urban) == len(args[0])
    return tuple(Result(30.0 + urban) for _ in range(4))
""")
        (root / "metpy").mkdir()
        (root / "metpy/__init__.py").write_text("")
        (root / "metpy/units.py").write_text("""
class Units:
    @staticmethod
    def Quantity(value, unit): return value
units = Units()
""")
        metadata = root / "pywbgt-3.0.7.dist-info"
        metadata.mkdir()
        (metadata / "METADATA").write_text("Name: pywbgt\nVersion: 3.0.7\n")
        command = [sys.executable, str(root / "adapter-era5.py")]
    elif target == "heatstress-jl":
        executable = shutil.which("julia")
        if executable is None:
            pytest.skip("Julia runtime is unavailable")
        package = root / "HeatStress"
        (package / "src").mkdir(parents=True)
        (package / "Project.toml").write_text(
            'name = "HeatStress"\nuuid = "69f20ea8-fd19-4058-815c-6311443ed7ad"\nversion = "0.5.0"\n'
        )
        (package / "src/HeatStress.jl").write_text("""
module HeatStress
export Urban, Rural, SolverConfig, LiljegrenConfig, LiljegrenStabilityPowerLaw, liljegren_wbgt_batch
struct Urban end
struct Rural end
SolverConfig(; kwargs...) = nothing
LiljegrenConfig(; kwargs...) = nothing
LiljegrenStabilityPowerLaw() = nothing
function liljegren_wbgt_batch(air, args...; terrain, kwargs...)
    flags = terrain isa AbstractVector ? [t isa Urban for t in terrain] : fill(terrain isa Urban, length(air))
    values = 30.0 .+ flags
    (; wbgt_c=values, globe_temperature_c=values, natural_wet_bulb_c=values)
end
end
""")
        environment["JULIA_LOAD_PATH"] = str(root) + os.pathsep + "@stdlib"
        environment["JULIA_DEPOT_PATH"] = str(root / "depot")
        command = [executable, "--startup-file=no", str(source / "adapter-era5.jl")]
    else:
        executable = shutil.which("Rscript")
        r = shutil.which("R")
        if executable is None or r is None or shutil.which("sha256sum") is None:
            pytest.skip("R and sha256sum are required for the native fixture")
        package = root / "wbgt"
        (package / "R").mkdir(parents=True)
        (package / "DESCRIPTION").write_text(
            "Package: wbgt\nVersion: 0.0.1\nTitle: Terrain Test Kernel\nDescription: Test kernel.\n"
            "License: MIT\nAuthor: Test\nMaintainer: Test <test@example.org>\n"
        )
        (package / "NAMESPACE").write_text("export(wbgt)\n")
        (package / "R/kernel.R").write_text("""
wbgt <- function(...) {
  args <- list(...)
  pressure <- args[[11L]]
  urban <- args[[17L]]
  stopifnot(all(pressure >= 800 & pressure <= 2000))
  stopifnot(is.integer(urban), length(urban) == length(args[[1L]]))
  list(status = rep.int(0L, length(urban)), Twbg = 30 + urban, Tg = 30 + urban, Tnwb = 30 + urban)
}
""")
        library = root / "library"
        library.mkdir()
        installed = subprocess.run(
            [r, "CMD", "INSTALL", "--no-docs", "--no-html", f"--library={library}", str(package)],
            capture_output=True,
            text=True,
        )
        assert installed.returncode == 0, installed.stderr
        environment["R_LIBS_USER"] = str(library)
        script = root / "adapter.R"
        # Replace only the container mount path; execute the unchanged shared implementation.
        script.write_text(
            (source / "adapter-era5.R")
            .read_text()
            .replace("/opt/mdljts-adapter-common.R", (source / "adapter-common.R").as_posix())
        )
        command = [executable, "--vanilla", str(script)]
    if purpose == "comparison":
        environment.update(HSB_COMPONENT_EVIDENCE="0", HSB_RESULT_LAYOUT="comparison")
        if target == "kwodzicki-pywbgt":
            environment["HSB_SELECTED_ADAPTER"] = str(root / "adapter-era5.py")
            shutil.copy(components / "decomposition-adapter.py", root)
            command = [sys.executable, str(root / "decomposition-adapter.py")]
        elif target == "heatstress-jl":
            shutil.copy(source / "realistic_status.jl", root)
            shutil.copy(components / "decomposition-adapter.jl", root)
            command = [executable, "--startup-file=no", str(root / "decomposition-adapter.jl")]
        elif target == "mdljts-wbgt":
            script.write_text(
                (components / "decomposition-adapter.R")
                .read_text()
                .replace("/opt/mdljts-adapter-common.R", (source / "adapter-common.R").as_posix())
            )
    return target, command, environment, purpose


def run_adapter(adapter, root, selection, flags, pressures=None, variant="era5"):
    target, command, environment, purpose = adapter
    root.mkdir(parents=True)
    config = resolve_target_configuration(target, variant, wind_terrain=selection)
    config_path = root / "config.json"
    config_path.write_bytes(config.content)
    header = (
        JULIA_HEADER
        if target == "heatstress-jl"
        else KWODZICKI_PYWBGT_HEADER
        if target == "kwodzicki-pywbgt"
        else BASE_HEADER
    )
    automatic = selection == "auto"
    with (root / "input.csv").open("w", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow((*header, "urban") if automatic else header)
        pressures = [1000] * len(flags) if pressures is None else pressures
        for index, (flag, pressure) in enumerate(zip(flags, pressures, strict=True)):
            row = [f"row-{index}", 30, 20, 1, 300, "2025-01-01T00:30:00Z", 0, 0, pressure, 0.5]
            if target == "heatstress-jl":
                row.append(150)
            elif target == "kwodzicki-pywbgt":
                row[5] = "2025-01-01T01:00:00Z"
                row.append("2025-01-01T00:00:00Z")
            writer.writerow([*row, flag] if automatic else row)
    output = root / "output"
    output.mkdir()
    destination = (
        output / "results.csv"
        if target == "argonne-liljegren-c" or purpose == "comparison"
        else output
    )
    extra = []
    if purpose == "comparison":
        if target == "argonne-liljegren-c":
            extra = ["native-use"]
        elif target in {"mdljts-wbgt", "kwodzicki-pywbgt"}:
            extra = [target]
    result = subprocess.run(
        [
            *command,
            str(root / "input.csv"),
            str(destination),
            "2",
            *extra,
            str(config_path),
        ],
        env=environment,
        text=True,
        capture_output=True,
        timeout=90,
    )
    if result.returncode != 0:
        return result, None
    with (output / "results.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    assert [row["row_id"] for row in rows] == [f"row-{i}" for i in range(len(flags))] * 2
    return result, [float(row["wbgt_c"]) if row["wbgt_c"] else None for row in rows]


def test_native_adapters_receive_per_row_urban_flags(adapter, tmp_path):
    result, values = run_adapter(adapter, tmp_path / "mixed", "auto", ["1", "0", "0", "1"])
    assert result.returncode == 0, result.stderr
    assert values == [31, 30, 30, 31] * 2


def test_julia_nasa_performance_completes_report(adapter, tmp_path):
    target, command, environment, purpose = adapter
    if (target, purpose) != ("heatstress-jl", "performance"):
        pytest.skip("Julia NASA performance regression")
    command = [*command[:-1], str(RESOURCES / target / "adapters/adapter-realistic.jl")]
    root = tmp_path / "nasa"
    result, values = run_adapter(
        (target, command, environment, purpose), root, "urban", ["1"], variant="nasa-power"
    )
    assert result.returncode == 0, result.stderr
    assert values == [31, 31]
    report = json.loads((root / "output/adapter-report.json").read_text())
    assert report["cycles"] == 2
    assert isinstance(report["compute_duration_ns"], int)
    assert report["compute_duration_ns"] >= 0


@pytest.mark.parametrize("selection,flag", [("urban", "1"), ("rural", "0")])
def test_uniform_auto_matches_scalar_native_input(adapter, tmp_path, selection, flag):
    scalar, expected = run_adapter(adapter, tmp_path / "scalar", selection, [flag] * 3)
    automatic, actual = run_adapter(adapter, tmp_path / "auto", "auto", [flag] * 3)
    assert scalar.returncode == automatic.returncode == 0, scalar.stderr + automatic.stderr
    assert actual == expected == [30 + int(flag)] * 6


def test_mdljts_adapter_isolates_out_of_range_pressures(adapter, tmp_path):
    target, _command, _environment, purpose = adapter
    if target != "mdljts-wbgt":
        pytest.skip("mdljts-specific pressure-domain regression")
    root = tmp_path / "pressure-domain"
    result, values = run_adapter(
        adapter,
        root,
        "auto",
        ["1", "0", "1", "0", "1"],
        pressures=[799.9, 800, 1000, 2000, 2000.1],
    )
    assert result.returncode == 0, result.stderr
    assert values == [None, 30, 31, 30, None] * 2
    with (root / "output/results.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    components = ("wbgt",) if purpose == "performance" else ("wbgt", "tg", "tnwb")
    for component in components:
        assert [row[f"{component}_status"] for row in rows] == [
            "invalid-input",
            "ok",
            "ok",
            "ok",
            "invalid-input",
        ] * 2

    invalid_root = tmp_path / "all-invalid-pressure-domain"
    result, values = run_adapter(
        adapter,
        invalid_root,
        "auto",
        ["0", "1"],
        pressures=[700, 2100],
    )
    assert result.returncode == 0, result.stderr
    assert values == [None, None] * 2
    with (invalid_root / "output/results.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    for component in components:
        assert [row[f"{component}_status"] for row in rows] == [
            "invalid-input",
            "invalid-input",
        ] * 2


def test_argonne_successful_nonfinite_result_has_nonfinite_status(adapter, tmp_path):
    if adapter[0] != "argonne-liljegren-c":
        pytest.skip("Argonne nonfinite-result regression")
    root = tmp_path / "nonfinite"
    result, values = run_adapter(adapter, root, "urban", ["1"], pressures=[1001])
    assert result.returncode == 0, result.stderr
    assert values == [None, None]
    with (root / "output/results.csv").open() as stream:
        assert [row["wbgt_status"] for row in csv.DictReader(stream)] == ["non-finite"] * 2


@pytest.mark.parametrize("flag", ["", "true", "1.0", "2", "-1"])
def test_native_adapters_reject_nonboolean_urban_flags(adapter, tmp_path, flag):
    result, values = run_adapter(adapter, tmp_path / "invalid", "auto", [flag])
    assert result.returncode != 0
    assert values is None
    assert "urban flag differs" in result.stderr
