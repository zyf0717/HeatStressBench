from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import yaml

from heatstressbench.app.config import load_yaml, resolve_config


def test_generates_valid_v5_release_candidate_configs(tmp_path: Path) -> None:
    script = Path(__file__).parents[1] / "scripts/generate_release_candidate_configs.py"
    subprocess.run([sys.executable, str(script), str(tmp_path)], check=True)

    expected = {
        "comparison": ("comparison", "generator-n"),
        "performance": ("performance", "generator-n"),
        "decomposition": ("decomposition", "decomposition-sweep"),
    }
    for name, (purpose, preset) in expected.items():
        path = tmp_path / f"release-{name}.yaml"
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
        resolved = resolve_config(load_yaml(path), check_environment=False)
        assert value["schema_version"] == "7.0"
        assert value["run"]["purpose"] == purpose
        assert resolved.purpose == purpose
        assert resolved.dataset.preset == preset

    performance = yaml.safe_load(
        (tmp_path / "release-performance.yaml").read_text(encoding="utf-8")
    )
    assert "mode" not in performance["run"]
    assert "cycles" not in performance["run"]
    assert performance["performance"] == {
        "rounds": 2,
        "warmup_cycles": 1,
        "cycles": 1,
        "cpu": None,
    }
