from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from heatstressbench.app.catalog import ids, index, load

ROOT = Path(__file__).resolve().parents[1]


def test_resource_index_is_complete() -> None:
    assert set(ids("targets")) == {
        "heatstress",
        "heatstress-jl",
        "heatstress-r",
        "liljegren-c",
        "pywbgt",
        "thermofeel",
    }
    assert set(ids("profiles")) == {
        "decomposition-sweep",
        "era5-global-2025",
        "era5-land-2025-pilot",
        "generator-n",
        "local-csv",
        "nasa-power-2025",
    }
    assert len(ids("runs")) == 4
    assert len(ids("configurations")) == 29
    assert len(ids("wbgt")) == 2
    assert index()["format_version"] == 1
    configurations = set(ids("configurations"))
    for target in ids("targets"):
        recipe = index()["targets"][target]
        payload = json.loads((ROOT / "src/heatstressbench/app/resources" / recipe).read_text())
        assert set(payload["configurations"].values()) <= configurations
    assert all(
        load("configurations", item)[0]["format_version"] in {1, 2} for item in configurations
    )
    for group in ("profiles", "runs"):
        for item in ids(group):
            definition = load(group, item)[0]
            assert isinstance(definition.get("handler"), str)
            assert "provider" not in definition and "workflow" not in definition
    generated = {
        "generated-common",
        "generated-liljegren-c",
        "generated-pywbgt",
        "generated-thermofeel",
        "generated-heatstress-jl",
    }
    assert all(
        load("configurations", item)[0]["source"] == {"schema_id": "hsb-wbgt-input-v1"}
        for item in generated
    )


def test_framework_does_not_import_application() -> None:
    for path in (ROOT / "src/heatstressbench/framework").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
        assert not any(name.startswith("heatstressbench.app") for name in imports), path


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
        assert "EXPECTED_CONFIG" not in content
        assert "liljegren-outdoor-wbgt-v1" in content


def test_shell_adapters_use_lf_line_endings() -> None:
    targets = ROOT / "src/heatstressbench/app/resources/targets"
    for path in targets.glob("*/adapters/*.sh"):
        assert b"\r\n" not in path.read_bytes(), path
