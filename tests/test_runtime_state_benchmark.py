from __future__ import annotations

import importlib.util
from argparse import Namespace
from pathlib import Path
from types import ModuleType


def _script() -> ModuleType:
    path = Path(__file__).parents[1] / "scripts/benchmark_runtime_state.py"
    specification = importlib.util.spec_from_file_location("benchmark_runtime_state", path)
    assert specification is not None and specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


benchmark_script = _script()


def test_runtime_state_benchmark_reports_required_metrics() -> None:
    result = benchmark_script.benchmark(
        Namespace(units=100, maximum_median_growth=100.0, enforce=False)
    )

    assert result["accepted"] is False
    assert result["units"] == 100
    assert result["transitions"] == 200
    assert result["database_bytes"] > 0
    assert result["status_query_ns"] >= 0
    assert result["incomplete_query_ns"] >= 0
    assert result["insert_latency"]["median_growth_ratio"] > 0
    assert result["update_latency"]["median_growth_ratio"] > 0
    assert result["state_checkpoint_sums_ns"]["unit_checkpoint_write"] > 0
    assert "units_status_idx" in " ".join(result["query_plans"]["status"])
    assert "units_verified_idx" in " ".join(result["query_plans"]["incomplete"])


def test_runtime_state_benchmark_parser_defaults_to_acceptance_scale() -> None:
    arguments = benchmark_script.parser().parse_args([])

    assert arguments.units == 20_000
    assert arguments.maximum_median_growth == 2.0
    assert arguments.enforce is True
