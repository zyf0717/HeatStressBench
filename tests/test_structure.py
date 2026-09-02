from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from heatstressbench.app.catalog import ids, index, load

ROOT = Path(__file__).resolve().parents[1]


def test_resource_index_is_complete() -> None:
    assert ids("metrics") == ["wbgt"]
    assert set(ids("targets")) == {
        "heatstress",
        "heatstress-jl",
        "heatstress-r",
        "argonne-liljegren-c",
        "mdljts-wbgt",
        "meteor",
        "kong-huber-pywbgt",
        "kwodzicki-pywbgt",
        "thermofeel",
    }
    assert set(ids("presets")) == {
        "decomposition-sweep",
        "era5-global",
        "generator-n",
        "nasa-power",
    }
    assert index()["format_version"] == 1
    assert set(index()) == {"format_version", "metrics", "presets", "targets"}
    for target in ids("targets"):
        recipe = index()["targets"][target]
        payload = json.loads((ROOT / "src/heatstressbench/app/resources" / recipe).read_text())
        assert "configurations" not in payload
    for item in ids("presets"):
        definition = load("presets", item)[0]
        assert isinstance(definition.get("provider"), str)
        assert "handler" not in definition and "workflow" not in definition


def test_framework_does_not_import_application() -> None:
    for path in (ROOT / "src/heatstressbench/framework").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
        assert not any(name.startswith("heatstressbench.app") for name in imports), path


def test_obsolete_orchestration_architecture_is_absent() -> None:
    removed = (
        ROOT / "src/heatstressbench/app" / ("cam" + "paigns"),
        ROOT / "src/heatstressbench/app/runs",
        ROOT / "src/heatstressbench/app/runs.py",
        ROOT / "src/heatstressbench/framework/runs.py",
        ROOT / "src/heatstressbench/app/resources/runs",
        ROOT / "src/heatstressbench/app/resources/configurations",
        ROOT / "src/heatstressbench/app/resources/wbgt",
        ROOT / "scripts/scenario_pairwise_report.py",
        ROOT / "scripts/component_decomposition_report.py",
    )
    assert not any(path.exists() for path in removed)
    assert "runs" not in index()


def test_run_architecture_has_one_state_system_and_no_obsolete_vocabulary() -> None:
    python = [
        path
        for root in (ROOT / "src/heatstressbench", ROOT / "scripts")
        for path in root.rglob("*.py")
        if "__pycache__" not in path.parts
    ]
    combined = "\n".join(path.read_text(encoding="utf-8").casefold() for path in python)
    assert ("cam" + "paign") not in combined
    assert ("work" + "flow") not in combined
    assert '"run.' + 'json"' not in combined
    assert "performance-progress.json" not in combined
    assert sum("STATE_FILENAME =" in path.read_text(encoding="utf-8") for path in python) == 1


def test_every_target_has_exactly_one_normal_dockerfile() -> None:
    targets = ROOT / "src/heatstressbench/app/resources/targets"
    for environment in targets.glob("*/environment"):
        dockerfiles = sorted(path.name for path in environment.glob("Dockerfile*"))
        assert dockerfiles == ["Dockerfile"]


def test_no_instruction_files_or_obsolete_top_level_layers() -> None:
    forbidden_names = {
        "ag" + "ents.md",
        "clau" + "de.md",
        "cop" + "ilot-instructions.md",
        "co" + "dex.md",
        "instruc" + "tions.md",
    }
    files = [
        path
        for path in ROOT.rglob("*")
        if path.is_file() and not {".git", ".venv", ".hsb"}.intersection(path.parts)
    ]
    assert not {path.name.casefold() for path in files}.intersection(forbidden_names)
    assert not any((ROOT / name).exists() for name in ("specs", "studies", "targets", "suites"))


def test_documentation_local_links_resolve() -> None:
    pattern = re.compile(r"\[[^]]+\]\(([^)]+)\)")
    for path in [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]:
        for target in pattern.findall(path.read_text(encoding="utf-8")):
            if "://" not in target and not target.startswith("#"):
                assert (path.parent / target.split("#", 1)[0]).resolve().exists(), (path, target)


def test_target_recipes_contain_no_lifecycle_fields() -> None:
    forbidden = {
        "execution" + "_gate",
        "eligibility" + "_gate",
        "authorizing" + "_specification",
        "approval",
        "review" + "er",
        "publication" + "_profile",
        "repository" + "_commit",
    }
    for path in (ROOT / "src/heatstressbench/app/resources/targets").glob("*/recipe.json"):
        payload = json.loads(path.read_text())
        stack = [payload]
        keys = set()
        while stack:
            value = stack.pop()
            if isinstance(value, dict):
                keys.update(value)
                stack.extend(value.values())
            elif isinstance(value, list):
                stack.extend(value)
        assert not keys.intersection(forbidden), path


def test_target_versions_are_separate_from_stable_recipes() -> None:
    targets = ROOT / "src/heatstressbench/app/resources/targets"
    for target in ids("targets"):
        root = targets / target
        recipe = json.loads((root / "recipe.json").read_text())
        assert "revision" not in recipe
        assert (root / "versions.yaml").is_file()


def test_target_environments_have_informational_runtime_records_without_locks() -> None:
    targets = ROOT / "src/heatstressbench/app/resources/targets"
    forbidden = {"Manifest.toml", "renv.lock", "requirements.lock", "resolution-policy.json"}
    for environment in targets.glob("*/environment"):
        runtime = json.loads((environment / "runtime.json").read_text())
        assert runtime["format_version"] == 1
        assert runtime["informational"] is True
        assert isinstance(runtime["tested"], dict)
        assert not forbidden.intersection(path.name for path in environment.iterdir())
        dockerfile = (environment / "Dockerfile").read_text()
        assert "--require-hashes" not in dockerfile


def test_adapters_validate_operation_without_fixed_configuration_digest() -> None:
    for path in (ROOT / "src/heatstressbench/app/resources/targets").glob("*/adapters/adapter*"):
        if path.suffix == ".c":
            continue
        content = path.read_text(encoding="utf-8")
        if 'source("/opt/mdljts-adapter-common.R")' in content:
            content += (path.parent / "adapter-common.R").read_text(encoding="utf-8")
        assert "EXPECTED_CONFIG" not in content
        assert "liljegren-outdoor-wbgt-v1" in content


def test_adapter_reports_bind_immutable_image_identity() -> None:
    adapters = ROOT / "src/heatstressbench/app/resources/targets"
    for path in adapters.glob("*/adapters/adapter*"):
        if path.suffix == ".c":
            continue
        content = path.read_text(encoding="utf-8")
        if 'source("/opt/mdljts-adapter-common.R")' in content:
            content += (path.parent / "adapter-common.R").read_text(encoding="utf-8")
        assert "adapter-report" in content, path
        assert "HSB_IMAGE_ID" in content, path
        assert "image_id" in content, path


def test_shell_adapters_use_lf_line_endings() -> None:
    targets = ROOT / "src/heatstressbench/app/resources/targets"
    for path in targets.glob("*/adapters/*.sh"):
        assert b"\r\n" not in path.read_bytes(), path
