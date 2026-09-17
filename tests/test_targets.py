from __future__ import annotations

import copy
import csv
import importlib.util
import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from heatstressbench.app.commands import targets as target_commands
from heatstressbench.app.data.generator_n import generate_bundle
from heatstressbench.app.targets import service as targets
from heatstressbench.app.targets.capabilities import resolve_target_configuration
from heatstressbench.errors import RecordError, TargetError
from heatstressbench.framework.execution import Measurement


@pytest.mark.parametrize("legacy_id", ("liljegren-c", "pywbgt"))
def test_legacy_target_ids_are_rejected(legacy_id: str) -> None:
    with pytest.raises(RecordError, match="unknown packaged target"):
        targets.check(legacy_id)


@pytest.mark.parametrize("variant", ["generated", "decomposition", "nasa-power", "era5"])
def test_target_configuration_is_independent_of_run_purpose(variant: str) -> None:
    configuration = resolve_target_configuration("heatstress", variant)

    assert "purpose" not in configuration.value
    assert "execution_mode" not in configuration.value


def test_target_invocation_adapters_require_current_configuration_format() -> None:
    resources = Path(targets.__file__).parents[1] / "resources/targets"
    adapters = [
        path
        for path in resources.glob("*/adapters/adapter*")
        if path.suffix in {".R", ".jl", ".py", ".sh"}
    ]

    assert adapters
    for adapter in adapters:
        content = adapter.read_text()
        if 'source("/opt/mdljts-adapter-common.R")' in content:
            content += (adapter.parent / "adapter-common.R").read_text()
        assert (
            '"format_version":3' in content
            or '\\"format_version\\":3' in content
            or 'config.get("format_version") != 3' in content
        ), adapter


def test_single_blob_source_uses_canonical_git_bytes(monkeypatch, tmp_path: Path) -> None:
    content = b"#!/bin/sh\ncanonical bytes\n"
    commit = "a" * 40
    blob = "b" * 40
    tree = "c" * 40
    recipe = {
        "acquisition": {"mode": "git-fetch-exact-commit-verify-single-blob"},
        "revision": {
            "commit": commit,
            "file_sha256": sha256(content).hexdigest(),
            "git_blob": blob,
            "path": "src/source.c",
            "source_tree": tree,
        },
    }
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        commands.append(command)
        if command[-3:-1] == ["cat-file", "blob"]:
            return subprocess.CompletedProcess(command, 0, content, b"")
        if command[-1].endswith("^{tree}"):
            return subprocess.CompletedProcess(command, 0, f"{tree}\n", "")
        return subprocess.CompletedProcess(command, 0, f"{blob}\n", "")

    monkeypatch.setattr(targets.subprocess, "run", run)

    assert targets._verify_source(recipe, tmp_path) == ("source.c", content)
    assert commands == [
        ["git", "-C", str(tmp_path), "rev-parse", f"{commit}:src/source.c"],
        ["git", "-C", str(tmp_path), "cat-file", "blob", blob],
        ["git", "-C", str(tmp_path), "rev-parse", f"{commit}^{{tree}}"],
    ]


@pytest.mark.parametrize(
    ("recipe", "expected"),
    [
        (
            {
                "acquisition": {"mode": "pypi-exact-version", "package": "pywbgt"},
                "revision": {"version": "3.0.7"},
            },
            {"kind": "package-version", "name": "pywbgt", "value": "3.0.7"},
        ),
        (
            {
                "acquisition": {"mode": "r-github-exact-commit", "repository": "a/repo"},
                "revision": {"commit": "a" * 40},
            },
            {"kind": "git-commit", "name": "a/repo", "value": "a" * 40},
        ),
        (
            {
                "acquisition": {"mode": "git-fetch-exact-commit-verify-single-blob"},
                "revision": {"file_sha256": "b" * 64},
            },
            {"kind": "source-file-sha256", "value": "b" * 64},
        ),
    ],
)
def test_normalizes_upstream_identity(recipe: dict[str, object], expected: dict[str, str]) -> None:
    assert targets.upstream_identity(recipe) == expected


@pytest.mark.parametrize(
    "recipe",
    [
        {"acquisition": {"mode": "custom"}, "revision": {}},
        {
            "acquisition": {"mode": "custom"},
            "revision": {"version": "1", "commit": "a" * 40},
        },
        {
            "acquisition": {"mode": "r-github-exact-commit"},
            "revision": {"commit": "A" * 40},
        },
        {
            "acquisition": {"mode": "pypi-exact-version"},
            "revision": {"version": ""},
        },
        {
            "acquisition": {"mode": "git-fetch-exact-commit-verify-single-blob"},
            "revision": {"file_sha256": "a" * 63},
        },
    ],
)
def test_rejects_malformed_or_ambiguous_upstream_identity(recipe: dict[str, object]) -> None:
    with pytest.raises(TargetError, match="upstream implementation identity"):
        targets.upstream_identity(recipe)


def test_package_prepare_passes_only_upstream_package_identity(monkeypatch) -> None:
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "sha256:" + "a" * 64 + "\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(targets.subprocess, "run", run)
    result = targets.prepare(
        "kwodzicki-pywbgt", source=None, image="hsb/kwodzicki-pywbgt:test", build_args=[]
    )
    build = next(command for command in commands if command[:2] == ["docker", "build"])
    recipe = targets.check("kwodzicki-pywbgt")["recipe"]
    assert f"TARGET_PACKAGE={recipe['acquisition']['package']}" in build
    assert f"TARGET_VERSION={recipe['revision']['version']}" in build
    assert f"TARGET_SOURCE_SHA256={recipe['acquisition']['source_sha256']}" in build
    assert f"TARGET_SOURCE_URL={recipe['acquisition']['source_url']}" in build
    assert not any("TARGET_COMMIT=" in argument for argument in build)
    assert not any("TARGET_SHA256=" in argument for argument in build)
    assert not any("PYTHON_IMAGE=" in argument for argument in build)
    assert f"{targets.TARGET_LABEL}=kwodzicki-pywbgt" in build
    assert f"{targets.IMAGE_KIND_LABEL}=normal" in build
    assert result["image_id"] == "sha256:" + "a" * 64


def test_ecosystem_package_targets_do_not_require_source(monkeypatch) -> None:
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "sha256:" + "a" * 64 + "\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(targets.subprocess, "run", run)
    for target in ("heatstress-r", "heatstress-jl"):
        targets.prepare(target, source=None, image=f"hsb/{target}:test", build_args=[])

    builds = [command for command in commands if command[:2] == ["docker", "build"]]
    assert len(builds) == 2


def test_heatstress_requires_a_verified_source_tree() -> None:
    with pytest.raises(TargetError, match="requires --source"):
        targets.prepare("heatstress", source=None, image="hsb/heatstress:test", build_args=[])


def test_user_build_arguments_cannot_override_target_identity(monkeypatch) -> None:
    monkeypatch.setattr(
        targets.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "", ""),
    )
    with pytest.raises(TargetError, match="must not override target identity"):
        targets.prepare(
            "kwodzicki-pywbgt",
            source=None,
            image="hsb/kwodzicki-pywbgt:test",
            build_args=["TARGET_SOURCE_SHA256=" + "0" * 64],
        )


def test_r_repository_prepare_passes_only_package_version(monkeypatch) -> None:
    commands: list[list[str]] = []
    checked = copy.deepcopy(targets.check("heatstress-r"))
    recipe = checked["recipe"]
    recipe["acquisition"]["source_url"] = (  # type: ignore[index]
        "https://github.com/zyf0717/HeatStressR/releases/download/v2.2.1/HeatStressR_2.2.1.tar.gz"
    )

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(command, 0, "sha256:" + "a" * 64 + "\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(targets.subprocess, "run", run)
    monkeypatch.setattr(targets, "check", lambda *args: checked)
    targets.prepare(
        "heatstress-r",
        source=None,
        image="hsb/heatstress-r:test",
        build_args=[],
    )
    build = next(command for command in commands if command[:2] == ["docker", "build"])
    assert f"TARGET_PACKAGE={recipe['acquisition']['package']}" in build
    assert f"TARGET_VERSION={recipe['revision']['version']}" in build
    assert f"TARGET_SOURCE_SHA256={recipe['acquisition']['source_sha256']}" in build
    assert f"TARGET_SOURCE_URL={recipe['acquisition']['source_url']}" in build
    assert ("TARGET_REPOSITORIES=" + ",".join(recipe["acquisition"]["repositories"])) in build
    assert not any("TARGET_COMMIT=" in argument for argument in build)
    assert not any("TARGET_REPOSITORY=" in argument for argument in build)


def test_package_targets_have_one_upstream_pin() -> None:
    for target in ("heatstress",):
        assert set(targets.check(target)["recipe"]["revision"]) == {"commit", "source_tree"}
    for target in ("mdljts-wbgt", "kong-huber-pywbgt"):
        assert set(targets.check(target)["recipe"]["revision"]) == {
            "commit",
            "source_tree",
            "version",
        }
    for target in ("heatstress-r", "meteor", "kwodzicki-pywbgt", "thermofeel"):
        assert set(targets.check(target)["recipe"]["revision"]) == {"version"}
    assert set(targets.check("heatstress-jl")["recipe"]["revision"]) == {
        "git_tree_sha1",
        "version",
    }


def test_all_packaged_targets_have_one_normalized_upstream_identity() -> None:
    expected = {
        "heatstress": "git-commit",
        "heatstress-r": "package-version",
        "heatstress-jl": "package-version",
        "argonne-liljegren-c": "source-file-sha256",
        "mdljts-wbgt": "git-commit",
        "meteor": "package-version",
        "kong-huber-pywbgt": "git-commit",
        "kwodzicki-pywbgt": "package-version",
        "thermofeel": "package-version",
    }
    assert {target: targets.check(target)["upstream"]["kind"] for target in expected} == expected


def test_normal_image_contains_all_dataset_adapters() -> None:
    targets_root = Path(targets.__file__).parents[1] / "resources" / "targets"
    for target in (
        "heatstress",
        "heatstress-r",
        "heatstress-jl",
        "argonne-liljegren-c",
        "mdljts-wbgt",
        "meteor",
        "kong-huber-pywbgt",
        "kwodzicki-pywbgt",
        "thermofeel",
    ):
        environment = targets_root / target / "environment"
        assert sorted(path.name for path in environment.glob("Dockerfile*")) == ["Dockerfile"]
        dockerfile = (environment / "Dockerfile").read_text(encoding="utf-8")
        assert "adapter-dispatch.sh" in dockerfile
        assert "adapter-realistic" in dockerfile
        assert "adapter-era5" in dockerfile


@pytest.mark.parametrize(
    "target",
    [
        "heatstress",
        "heatstress-r",
        "heatstress-jl",
        "argonne-liljegren-c",
        "mdljts-wbgt",
        "meteor",
        "kong-huber-pywbgt",
        "kwodzicki-pywbgt",
        "thermofeel",
    ],
)
def test_target_build_identity_includes_shared_adapter_dispatcher(target: str) -> None:
    checked = targets.check(target)
    files = {str(item["path"]): item for item in checked["files"]}
    dispatch = Path(targets.__file__).parents[1] / "resources/targets/adapter-dispatch.sh"

    assert files["adapter-dispatch.sh"] == {
        "path": "adapter-dispatch.sh",
        "sha256": sha256(dispatch.read_bytes()).hexdigest(),
        "size": dispatch.stat().st_size,
    }


def test_argonne_liljegren_c_native_adapter_resolves_declared_lapse_rate_control() -> None:
    adapters = Path(targets.__file__).parents[1] / "resources/targets/argonne-liljegren-c/adapters"
    source = " ".join((adapters / "adapter-realistic.c").read_text().split())
    generated_source = " ".join((adapters / "adapter.c").read_text().split())
    controls = (adapters / "native-controls.h").read_text()

    assert "native_vertical_temperature_difference_c(argv[4])" in source
    assert "native_wind_terrain_urban(argv[4])" in source
    assert "row->wind, 10.0, vertical_temperature_difference_c, row->urban," in source
    assert "row->wind_m_s, 2.0, 0.0, urban," in generated_source
    assert '\\"native_controls\\":{' in controls
    assert '\\"vertical_temperature_difference_c\\":\\"' in controls
    assert "-0.052" not in source
    assert "-0.052" not in controls

    nasa = (adapters / "adapter-realistic.sh").read_text()
    era5 = (adapters / "adapter-era5.sh").read_text()
    assert "argonne-liljegren-c-nasa-power-native-v4" in nasa
    assert "argonne-liljegren-c-era5-global-native-v5" in era5
    assert '"$3" "$4"' in nasa
    assert '"$3" "$4"' in era5
    assert "-0.052" not in nasa
    assert "-0.052" not in era5


def test_argonne_liljegren_c_native_component_helper_resolves_declared_lapse_rate_control() -> None:
    resources = Path(targets.__file__).parents[1] / "resources"
    source = " ".join(
        (resources / "decomposition-adapters/decomposition-adapter.c").read_text().split()
    )
    dispatch = (resources / "targets/adapter-dispatch.sh").read_text()

    assert "native_use ? native_vertical_temperature_difference_c(argv[5]) : 0.0" in source
    assert "native_use ? -1.0 : 0.0" not in source
    assert "-0.052" not in source
    assert '"$component_mode" "$6"' in dispatch


def test_mdljts_public_adapter_normalizes_wrapper_output_without_reinvoking_solver() -> None:
    resources = Path(targets.__file__).parents[1] / "resources/targets/mdljts-wbgt"
    adapter = (resources / "adapters/adapter-common.R").read_text()
    diagnostic = (resources / "adapters/diagnostic.c").read_text()

    assert adapter.count("wbgt::wbgt(") == 1
    assert "length(status) != n" in adapter
    assert "length(value) != n" in adapter
    assert 'rep("target-error", n)' in adapter
    assert "result$Twbg" in adapter and "result$Tg" in adapter and "result$Tnwb" in adapter
    assert "relative_humidity < -1e-9" in adapter
    assert "relative_humidity > 100 + 1e-9" in adapter
    assert "pmin(pmax(relative_humidity, 0), 100)" in adapter
    assert '"/opt/mdljts-wbgt-diagnostics"' in adapter
    assert "calc_wbgt" not in diagnostic
    assert "calc_solar_parameters" in diagnostic


def test_argonne_liljegren_c_decomposition_preserves_projected_row_ids() -> None:
    adapters = Path(targets.__file__).parents[1] / "resources/targets/argonne-liljegren-c/adapters"
    source = " ".join((adapters / "adapter.c").read_text().split())

    assert "char *row_id;" in source
    assert "(!decomposition && strcmp(fields[0], expected_id) != 0)" in source
    assert "row->row_id = strdup(fields[0]);" in source
    assert "row->minute != (native_use ? 30 : 0)" in source
    assert "(!decomposition && !native_use && direct_fraction != 0.8f)" in source
    assert "free(rows[index].row_id);" in source


def test_comparison_dispatch_runs_exactly_one_component_adapter_per_target() -> None:
    dispatch = (
        Path(targets.__file__).parents[1] / "resources/targets/adapter-dispatch.sh"
    ).read_text()

    comparison = dispatch.split('if [ "$4" = comparison ] || [ "$4" = decomposition ]', 1)[1]
    comparison = comparison.split('else\n  [ "$4" = performance ]', 1)[0]
    assert 'run_adapter "$@"' not in comparison
    assert "native_components" not in dispatch
    assert 'write_adapter_report "$target_id" "$2" "$5" "$6"' in comparison
    assert 'component_path="$2/results.csv"' in comparison
    assert 'component_path="$2/evidence.csv"' in comparison
    assert "chmod 0444" not in comparison
    assert ".components.csv.tmp" not in dispatch
    assert "awk" not in dispatch


def test_split_component_targets_compose_wbgt_without_repeating_solves() -> None:
    resources = Path(targets.__file__).parents[1] / "resources"
    r_adapter = (resources / "decomposition-adapters/decomposition-adapter.R").read_text()
    python_adapter = (resources / "decomposition-adapters/decomposition-adapter.py").read_text()

    meteor = r_adapter.split("} else {\n  suppressPackageStartupMessages(library(meteor))", 1)[1]
    thermofeel = python_adapter.split("def _thermofeel", 1)[1].split("def _kwodzicki_pywbgt", 1)[0]
    assert "compute(meteor::WBGT)" not in meteor
    assert meteor.count("compute(meteor::Tg)") == 1
    assert meteor.count("compute(meteor::Tnwb)") == 1
    assert "wbgt <- 0.7 * wet + 0.2 * globe + 0.1 * input$air_temperature_c" in meteor
    assert "adapter.calculate(arrays, timestamps)" not in thermofeel
    assert "wbgt_c = 0.1 * air_c + 0.2 * globe + 0.7 * wet" in thermofeel
    assert "thermofeel.calculate_wind_speed_2m_liljegren" in thermofeel


def test_meteor_adapters_precompute_latitude_groups_once() -> None:
    resources = Path(targets.__file__).parents[1] / "resources"
    sources = (
        (resources / "targets/meteor/adapters/adapter.R").read_text(),
        (resources / "decomposition-adapters/decomposition-adapter.R")
        .read_text()
        .split("} else {\n  suppressPackageStartupMessages(library(meteor))", 1)[1],
    )

    for source in sources:
        assert "latitude_values <- unique(input$latitude_deg_north)" in source
        assert "latitude_groups <- unname(split(" in source
        assert "match(input$latitude_deg_north, latitude_values)" in source
        assert "which(input$latitude_deg_north == latitude)" not in source


def test_r_component_serializer_is_vectorized_and_bounded() -> None:
    resources = Path(targets.__file__).parents[1] / "resources"
    adapter = (resources / "decomposition-adapters/decomposition-adapter.R").read_text()

    assert "SERIALIZATION_CHUNK_ROWS <- 50000L" in adapter
    assert "write_row <-" not in adapter
    assert 'writeLines(do.call(paste, c(columns, sep = ",")), stream)' in adapter
    assert "write_cycle(stream, cycle, result$Tg, result$Tnwb, result$data)" in adapter
    heatstress_r = adapter.split('} else if (target == "heatstress-r") {', 1)[1].split(
        "} else {", 1
    )[0]
    assert heatstress_r.count("result <- wbgt.Liljegren(") == 1


def test_r_performance_serializers_are_vectorized_and_bounded() -> None:
    resources = Path(targets.__file__).parents[1] / "resources/targets"
    adapters = [
        resources / target / "adapters" / name
        for target, names in {
            "heatstress": ("adapter.R", "adapter-realistic.R", "adapter-era5.R"),
            "heatstress-r": ("adapter-common.R", "adapter-realistic.R", "adapter-era5.R"),
            "meteor": ("adapter.R",),
        }.items()
        for name in names
    ]

    for adapter in adapters:
        source = adapter.read_text()
        assert "SERIALIZATION_CHUNK_ROWS <- 50000L" in source
        assert "by = SERIALIZATION_CHUNK_ROWS" in source
        assert 'fields[ok] <- sprintf("%.17g"' in source
        assert (
            'paste(cycle, input$row_id[ordinals], ordinals, statuses[ordinals], fields, sep = ",")'
            in source
        )


def test_heatstress_performance_adapters_retain_native_public_calls() -> None:
    resources = Path(targets.__file__).parents[1] / "resources"
    adapters = resources / "targets/heatstress/adapters"
    sources = [
        (adapters / name).read_text()
        for name in ("adapter.R", "adapter-realistic.R", "adapter-era5.R")
    ]
    for source in sources:
        assert "result <- tryCatch(calculate_batch(rows)" in source
        assert "scalar <- tryCatch(calculate_batch(ordinal)" in source
        assert "wbgt.Liljegren(" in source
        assert "MAX_CELL_BATCH_ROWS <- 24L" in source
        assert "component-kernel.R" not in source


def test_heatstress_nonperformance_purposes_use_bounded_component_kernel() -> None:
    resources = Path(targets.__file__).parents[1] / "resources"
    adapters = resources / "targets/heatstress/adapters"
    kernel = (adapters / "component-kernel.R").read_text()
    recipe = json.loads((resources / "targets/heatstress/recipe.json").read_bytes())
    dockerfile = (resources / "targets/heatstress/environment/Dockerfile").read_text()
    decomposition = (resources / "decomposition-adapters/decomposition-adapter.R").read_text()
    heatstress_decomposition = decomposition.split('if (target == "heatstress") {', 1)[1].split(
        '} else if (target == "heatstress-r") {', 1
    )[0]

    assert 'source("/opt/component-kernel.R", local = TRUE)' in heatstress_decomposition
    assert "by = COMPONENT_CHUNK_ROWS" in heatstress_decomposition
    assert "prepare_heatstress_components(input, timestamps, ordinals)" in heatstress_decomposition
    assert "calculate_heatstress_components(input, timestamps, plan)" in heatstress_decomposition
    assert "result$globe, result$wet, result$data, result$errors" in heatstress_decomposition
    assert "COMPONENT_CHUNK_ROWS <- 49152L" in kernel
    assert "rows = seq_len(nrow(input))" in kernel
    assert "humidity <- dewp2hurs(air, dew)" in kernel
    assert "calZenith(" in kernel
    assert kernel.count("fTg(") == 1
    assert kernel.count("fTnwb(") == 1
    assert "0.7 * wet + 0.2 * globe + 0.1 * air" in kernel
    assert 'sprintf("%a", input$latitude_deg_north[active_rows])' in kernel
    assert "input$longitude_deg_east[active_rows]" not in kernel
    assert recipe["component_interface"]["symbols"] == [
        "dewp2hurs",
        "calZenith",
        "fTg",
        "fTnwb",
    ]
    assert "Rscript --vanilla /opt/check-component-kernel.R" in dockerfile


def test_heatstress_decomposition_layers_evidence_on_component_kernel() -> None:
    resources = Path(targets.__file__).parents[1] / "resources"
    decomposition = (resources / "decomposition-adapters/decomposition-adapter.R").read_text()
    heatstress_decomposition = decomposition.split('if (target == "heatstress") {', 1)[1].split(
        '} else if (target == "heatstress-r") {', 1
    )[0]

    assert "if (component_evidence) {" in heatstress_decomposition
    assert "preprocess <- function(ordinal, wet)" in heatstress_decomposition
    assert "wbgt.Liljegren(" not in heatstress_decomposition


def test_target_images_enforce_component_composition_equivalence() -> None:
    root = Path(targets.__file__).parents[1] / "resources/targets"
    meteor_check = (root / "meteor/adapters/check-composition.R").read_text()
    thermofeel_check = (root / "thermofeel/adapters/check-composition.py").read_text()
    meteor_dockerfile = (root / "meteor/environment/Dockerfile").read_text()
    thermofeel_dockerfile = (root / "thermofeel/environment/Dockerfile").read_text()

    assert "stopifnot(identical(direct, composed))" in meteor_check
    assert "0.7 * wet + 0.2 * globe + 0.1 * workload$temp" in meteor_check
    assert "np.array_equal(direct_k, composed_k, equal_nan=True)" in thermofeel_check
    assert "0.1 * round_tripped_air_c + 0.2 * globe_c + 0.7 * wet_c" in thermofeel_check
    assert "Rscript --vanilla /opt/check-composition.R" in meteor_dockerfile
    assert "/opt/venv/bin/python /opt/check-composition.py" in thermofeel_dockerfile


def test_component_composition_provenance_is_explicit() -> None:
    root = Path(targets.__file__).parents[1] / "resources/targets"
    for target in ("kong-huber-pywbgt", "meteor", "thermofeel"):
        checked = targets.check(target)
        comparison = checked["recipe"]["comparison_interface"]
        capability = json.loads((root / target / "capabilities.json").read_bytes())

        assert comparison["authoritative_wbgt"] == "exact-target-defined-component-composition"
        assert "expression" in comparison
        assert capability["implementation_observations"]["authoritative_wbgt"] == (
            "exact-target-defined-component-composition"
        )


@pytest.mark.parametrize(
    ("target", "suffix"),
    [
        ("heatstress", "R"),
        ("heatstress-r", "R"),
        ("meteor", "R"),
        ("kong-huber-pywbgt", "py"),
        ("thermofeel", "py"),
        ("kwodzicki-pywbgt", "py"),
    ],
)
def test_changed_shared_adapters_are_bound_into_image_identity(target: str, suffix: str) -> None:
    checked = targets.check(target)
    files = {str(item["path"]): item for item in checked["files"]}
    adapter = (
        Path(targets.__file__).parents[1]
        / "resources/decomposition-adapters"
        / f"decomposition-adapter.{suffix}"
    )
    path = f"decomposition-adapters/decomposition-adapter.{suffix}"

    assert files[path] == {
        "path": path,
        "sha256": sha256(adapter.read_bytes()).hexdigest(),
        "size": adapter.stat().st_size,
    }


def test_build_file_inventory_matches_prepared_context(tmp_path: Path) -> None:
    root = tmp_path / "target"
    environment = root / "environment"
    adapters = root / "adapters"
    bytecode = adapters / "__pycache__"
    environment.mkdir(parents=True)
    bytecode.mkdir(parents=True)
    (environment / "Dockerfile").write_text("FROM scratch\n")
    (environment / "runtime.json").write_text("{}\n")
    (adapters / "adapter.py").write_text("pass\n")
    (bytecode / "adapter.cpython-312.pyc").write_bytes(b"generated")
    (root / "capabilities.json").write_text("{}\n")

    files = targets._build_file_inventory(root)

    assert [item["path"] for item in files] == [
        "environment/Dockerfile",
        "environment/runtime.json",
        "adapters/adapter.py",
    ]
    assert all("__pycache__" not in str(item["path"]) for item in files)
    assert all(item["path"] != "capabilities.json" for item in files)


def test_packaged_target_build_identity_excludes_generated_bytecode() -> None:
    for target in ("kong-huber-pywbgt", "kwodzicki-pywbgt", "thermofeel"):
        files = targets.check(target)["files"]

        assert not any(
            "__pycache__" in str(item["path"]) or str(item["path"]).endswith((".pyc", ".pyo"))
            for item in files
        )


def test_comparison_dispatch_only_retains_precursor_evidence_for_decomposition() -> None:
    resources = Path(targets.__file__).parents[1] / "resources"
    dispatch = (resources / "targets/adapter-dispatch.sh").read_text()

    assert "component_evidence=0" in dispatch
    purpose_case = dispatch.split("component_evidence=0", 1)[1].split(
        'case "${HSB_ADAPTER_RUNTIME}"', 1
    )[0]
    assert 'if [ "$4" = decomposition ]' in purpose_case
    assert "component_evidence=1" in purpose_case
    assert "result_layout=evidence" in purpose_case
    assert dispatch.count('HSB_COMPONENT_EVIDENCE="$component_evidence"') == 4
    assert dispatch.count('HSB_RESULT_LAYOUT="$result_layout"') == 4

    r_adapter = (resources / "decomposition-adapters/decomposition-adapter.R").read_text()
    python_adapter = (resources / "decomposition-adapters/decomposition-adapter.py").read_text()
    julia_adapter = (resources / "decomposition-adapters/decomposition-adapter.jl").read_text()
    c_adapter = (resources / "decomposition-adapters/decomposition-adapter.c").read_text()
    assert "if (component_evidence) {\n    namespace <- asNamespace" in r_adapter
    assert "if component_evidence:\n        from metpy.calc" in python_adapter
    assert "if component_evidence\n    air_vapour_pressure" in julia_adapter
    assert "if (component_evidence) {\n                double effective_solar" in c_adapter


def test_derived_direct_fraction_targets_ignore_decomposition_transport() -> None:
    resources = Path(targets.__file__).parents[1] / "resources/targets"
    kwodzicki_pywbgt = " ".join(
        (resources / "kwodzicki-pywbgt/adapters/adapter.py").read_text().split()
    )

    assert "(not decomposition and np.any(direct != 0.8))" in kwodzicki_pywbgt


def test_configurable_native_wind_terrain_reaches_each_target_adapter() -> None:
    resources = Path(targets.__file__).parents[1] / "resources"

    argonne = (resources / "targets/argonne-liljegren-c/adapters/native-controls.h").read_text()
    assert '\\"wind_terrain\\"' in argonne
    assert "native_wind_terrain_urban" in argonne

    julia = (resources / "targets/heatstress-jl/adapters/adapter-realistic.jl").read_text()
    assert "terrain = wind_terrain(config_text)" in julia
    assert "terrain=terrain" in julia

    mdljts = (resources / "targets/mdljts-wbgt/adapters/adapter-common.R").read_text()
    assert "mdljts_wind_terrain(config_text)" in mdljts

    kwodzicki = (resources / "targets/kwodzicki-pywbgt/adapters/adapter-realistic.py").read_text()
    assert "urban = wind_terrain(config)" in kwodzicki
    assert "urban=np.full(size, urban, dtype=np.int32)" in kwodzicki

    dispatch = (resources / "targets/adapter-dispatch.sh").read_text()
    assert '"$target_id" "$6"' in dispatch


def test_kong_huber_adapter_preserves_qualified_target_behavior() -> None:
    root = Path(targets.__file__).parents[1] / "resources/targets/kong-huber-pywbgt"
    adapter = (root / "adapters/adapter.py").read_text()
    dockerfile = (root / "environment/Dockerfile").read_text()
    build_wrapper = (root / "environment/build_ext.py").read_text()

    assert "coszenith.cosza(dates, latitude_radians, longitude_radians, 1.0)" in adapter
    assert "coszenith.coszda(dates, latitude_radians, longitude_radians, 1.0)" in adapter
    assert "np.where(raw_coszda <= 0.0, -0.5, raw_coszda)" in adapter
    assert "WBGT.fdir(raw_cosza, solver_cosine, solar, dates)" in adapter
    native_block = adapter.split("def _calculate_block", 1)[1].split("def _partition_plan", 1)[0]
    assert 'arrays["direct_fraction"]' not in native_block
    assert "False," in adapter.split("arguments = (", 1)[1].split(")", 1)[0]
    assert "subprocess.run(" not in adapter
    assert "np.savez(" not in adapter
    assert 'partition_axis = "location"' in adapter
    assert 'partition_axis = "timestamp"' in adapter
    assert "(location_calls, location_counts.size) <=" in adapter
    assert "MAX_BLOCK_ROWS = 262_144" in adapter
    assert "WBGT.pyx" in dockerfile and "coszenith.pyx" in dockerfile
    assert "-fopenmp" in build_wrapper and "-Ofast" in build_wrapper
    assert "-fno-finite-math-only" not in build_wrapper
    assert "target-source/src/WBGT.c" not in dockerfile
    assert "target-source/src/coszenith.c" not in dockerfile
    assert "target-source/src/WBGT.so" not in dockerfile
    assert dockerfile.count("s/^# deb /deb [check-valid-until=no] /") == 2
    assert dockerfile.count("/^deb http:/d") == 2


def test_kong_huber_adapter_selects_minimum_native_call_partition() -> None:
    path = (
        Path(targets.__file__).parents[1]
        / "resources/targets/kong-huber-pywbgt/adapters/adapter.py"
    )
    spec = importlib.util.spec_from_file_location("kong_huber_adapter", path)
    assert spec is not None and spec.loader is not None
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    size = 4
    arrays = {
        "air_temperature_c": np.full(size, 30.0),
        "dew_point_c": np.full(size, 20.0),
        "wind_speed_m_s": np.full(size, 2.0),
        "solar_radiation_w_m2": np.full(size, 500.0),
        "longitude_deg_east": np.arange(size, dtype=np.float64),
        "latitude_deg_north": np.arange(size, dtype=np.float64),
        "pressure_hpa": np.full(size, 1010.0),
        "direct_fraction": np.full(size, 0.5),
    }
    valid = adapter._valid_rows(arrays)
    one_timestamp = np.full(size, np.datetime64("2025-03-20T12:30:00", "s"))
    partition, ordered, boundaries = adapter._partition_plan(arrays, one_timestamp, valid)
    assert partition == "timestamp"
    assert sorted(ordered.tolist()) == list(range(size))
    assert boundaries.tolist() == [0, size]

    arrays["longitude_deg_east"].fill(0.0)
    arrays["latitude_deg_north"].fill(0.0)
    distinct_timestamps = one_timestamp + np.arange(size).astype("timedelta64[h]")
    partition, ordered, boundaries = adapter._partition_plan(arrays, distinct_timestamps, valid)
    assert partition == "location"
    assert sorted(ordered.tolist()) == list(range(size))
    assert boundaries.tolist() == [0, size]


def test_kong_huber_component_path_avoids_redundant_direct_solve(monkeypatch) -> None:
    path = (
        Path(targets.__file__).parents[1]
        / "resources/targets/kong-huber-pywbgt/adapters/adapter.py"
    )
    spec = importlib.util.spec_from_file_location("kong_huber_component_adapter", path)
    assert spec is not None and spec.loader is not None
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)

    calls = {"direct": 0, "globe": 0, "wet": 0}

    def direct(*arguments):
        calls["direct"] += 1
        return np.full_like(arguments[0], 302.315)

    def globe(*arguments):
        calls["globe"] += 1
        return np.full_like(arguments[0], 310.0)

    def wet(*arguments):
        calls["wet"] += 1
        return np.full_like(arguments[0], 300.0)

    target = SimpleNamespace(
        WBGT_Liljegren=direct,
        Tg_Liljegren=globe,
        Tnwb_Liljegren=wet,
        fdir=lambda cosza, cosine, solar, dates: np.full_like(solar, 0.5),
    )
    geometry = SimpleNamespace(
        cosza=lambda dates, latitude, longitude, interval: np.ones((1, 1, 2)),
        coszda=lambda dates, latitude, longitude, interval: np.ones((1, 1, 2)),
    )
    monkeypatch.setitem(sys.modules, "WBGT", target)
    monkeypatch.setitem(sys.modules, "coszenith", geometry)

    arrays = {
        "air_temperature_c": np.full(2, 30.0),
        "dew_point_c": np.full(2, 20.0),
        "wind_speed_m_s": np.full(2, 2.0),
        "solar_radiation_w_m2": np.full(2, 500.0),
        "longitude_deg_east": np.asarray([0.0, 1.0]),
        "latitude_deg_north": np.asarray([0.0, 1.0]),
        "pressure_hpa": np.full(2, 1010.0),
        "direct_fraction": np.full(2, 0.5),
    }
    timestamps = np.full(2, np.datetime64("2025-03-20T12:30:00", "s"))
    indices = np.arange(2)

    components = adapter._calculate_block(arrays, timestamps, indices, "timestamp", True)
    assert calls == {"direct": 0, "globe": 1, "wet": 1}
    assert np.allclose(components[0], 29.165)

    direct_only = adapter._calculate_block(arrays, timestamps, indices, "timestamp", False)
    assert calls == {"direct": 1, "globe": 1, "wet": 1}
    assert np.allclose(direct_only[0], 29.165)

    def unexpected_evidence(*args):
        pytest.fail("comparison must not compute precursor evidence")

    monkeypatch.setattr(adapter, "_saturation_pressure_pa", unexpected_evidence)
    monkeypatch.setattr(adapter, "_effective_wind", unexpected_evidence)
    globe, wet, wbgt, evidence, stats = adapter.calculate_components(
        arrays, timestamps, include_evidence=False
    )
    assert calls == {"direct": 1, "globe": 2, "wet": 2}
    assert stats["calls"] == 1
    assert evidence == ()
    for actual, expected in zip((wbgt, globe, wet), components[:3], strict=True):
        assert actual.tobytes() == expected.tobytes()


def test_generated_python_adapters_require_target_scoped_configuration() -> None:
    resources = Path(targets.__file__).parents[1] / "resources/targets"
    for target in ("kong-huber-pywbgt", "kwodzicki-pywbgt", "thermofeel"):
        adapter = (resources / f"{target}/adapters/adapter.py").read_text()
        assert f'config.get("target_id") != "{target}"' in adapter
        assert 'config.get("targets"' not in adapter


def test_target_images_use_semantic_multi_architecture_bases() -> None:
    targets_root = Path(targets.__file__).parents[1] / "resources" / "targets"
    expected = {
        "heatstress": "rocker/r-ver:4.6.1",
        "heatstress-r": "rocker/r-ver:4.6.1",
        "heatstress-jl": "julia:1.12.6",
        "argonne-liljegren-c": "gcc:16.2.0",
        "mdljts-wbgt": "rocker/r-ver:4.6.1",
        "meteor": "rocker/r-ver:4.6.1",
        "kong-huber-pywbgt": "python:3.8.12-slim-bullseye",
        "kwodzicki-pywbgt": "python:3.12.14-slim",
        "thermofeel": "python:3.12.14-slim",
    }
    for target, base in expected.items():
        dockerfile = (targets_root / target / "environment" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        assert base in dockerfile
        assert ":latest" not in dockerfile
        assert "-march=x86-64" not in dockerfile


def test_heatstress_jl_image_title_is_version_agnostic() -> None:
    dockerfile = (
        Path(targets.__file__).parents[1] / "resources/targets/heatstress-jl/environment/Dockerfile"
    ).read_text(encoding="utf-8")
    assert 'org.opencontainers.image.title="HeatStressBench HeatStress.jl target"' in dockerfile
    assert 'org.opencontainers.image.version="${TARGET_VERSION}"' in dockerfile


def test_low_level_target_run_stages_config_for_non_root_container(
    monkeypatch, tmp_path: Path
) -> None:
    bundle = tmp_path / "dataset"
    generate_bundle(bundle, row_count=1)
    observed: list[int] = []

    def execute(command: list[str], *args: object, **kwargs: object) -> Measurement:
        mount = next(item for item in command if ",dst=/input/run-config.json" in item)
        source = Path(mount.split(",src=", 1)[1].split(",dst=", 1)[0])
        observed.append(source.stat().st_mode & 0o777)
        output_mount = next(item for item in command if ",dst=/output" in item)
        output = Path(output_mount.split(",src=", 1)[1].split(",dst=", 1)[0])
        workload_mount = next(item for item in command if ",dst=/input/workload.csv" in item)
        workload = Path(workload_mount.split(",src=", 1)[1].split(",dst=", 1)[0])
        with workload.open(encoding="ascii") as stream:
            row_id = next(csv.DictReader(stream))["row_id"]
        results = (
            b"cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c\n"
            + f"1,{row_id},1,ok,30\n".encode("ascii")
        )
        (output / "results.csv").write_bytes(results)
        (output / "adapter-report.json").write_text(
            json.dumps(
                {
                    "compute_duration_ns": 1,
                    "cycles": 1,
                    "image_id": "sha256:" + "a" * 64,
                    "result_rows": 1,
                    "results_sha256": sha256(results).hexdigest(),
                    "run_configuration_sha256": sha256(source.read_bytes()).hexdigest(),
                    "target_id": "meteor",
                }
            )
            + "\n",
            encoding="ascii",
        )
        return Measurement(1, 0, False, None)

    monkeypatch.setattr(
        target_commands, "resolve_image_identity", lambda image: "sha256:" + "a" * 64
    )
    monkeypatch.setattr(target_commands, "run_process", execute)
    monkeypatch.setattr(target_commands, "validate_wbgt_performance_output", lambda *args: {})

    target_commands.target(
        SimpleNamespace(
            action="run",
            build_arg=[],
            cycles=1,
            image="hsb/meteor:test",
            source=None,
            target="meteor",
            timeout=5,
            variant="generated",
            version="0.4-5",
            workload=str(bundle / "workload.csv"),
            work_root=str(tmp_path / "work"),
        )
    )

    assert observed == [0o444]
