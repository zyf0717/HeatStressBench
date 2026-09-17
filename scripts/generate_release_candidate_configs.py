#!/usr/bin/env python3
"""Generate and validate the release-candidate qualification configurations."""

from __future__ import annotations

import argparse
import copy
from pathlib import Path

import yaml

from heatstressbench.app.config import load_yaml, resolve_config, template_yaml


def _write(path: Path, value: dict[str, object]) -> None:
    path.write_text(yaml.safe_dump(value, sort_keys=False), encoding="utf-8")
    resolve_config(load_yaml(path), check_environment=False)


def generate(output: Path) -> tuple[Path, ...]:
    """Write comparison, performance, and decomposition configs for the current schema."""

    output.mkdir(parents=True, exist_ok=True)
    template = yaml.safe_load(template_yaml())
    if not isinstance(template, dict):
        raise ValueError("configuration template differs")

    comparison = copy.deepcopy(template)
    comparison["run"]["purpose"] = "comparison"
    comparison["run"]["output_root"] = "../qualification/comparison"

    performance = copy.deepcopy(template)
    performance["run"]["purpose"] = "performance"
    performance["run"]["output_root"] = "../qualification/performance"
    performance["run"].pop("cycles")
    performance["analysis"]["pairwise"] = False
    performance["performance"] = {
        "rounds": 2,
        "warmup_cycles": 1,
        "cycles": 1,
        "cpu": None,
    }

    decomposition = copy.deepcopy(template)
    decomposition["dataset"]["preset"] = "decomposition-sweep"
    decomposition["run"]["purpose"] = "decomposition"
    decomposition["run"]["output_root"] = "../qualification/decomposition"

    configurations = {
        "comparison": comparison,
        "performance": performance,
        "decomposition": decomposition,
    }
    paths = tuple(output / f"release-{purpose}.yaml" for purpose in configurations)
    for path, value in zip(paths, configurations.values(), strict=True):
        _write(path, value)
    return paths


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    arguments = parser.parse_args()
    generate(arguments.output)


if __name__ == "__main__":
    main()
