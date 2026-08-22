from __future__ import annotations

import importlib.util
import runpy
from pathlib import Path

import numpy as np


def _adapter_module():
    path = (
        Path(__file__).resolve().parents[1]
        / "src/heatstressbench/app/resources/decomposition-adapters/decomposition-adapter.py"
    )
    spec = importlib.util.spec_from_file_location("decomposition_adapter", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_component_field_omits_unavailable_and_non_finite_evidence() -> None:
    adapter = _adapter_module()

    assert adapter._component_field(1.25) == "1.25"
    assert adapter._component_field(np.nan) == ""
    assert adapter._component_field(np.inf) == ""
    assert adapter._component_field(1.25, available=False) == ""


def test_component_evidence_can_be_disabled_for_ordinary_comparisons(
    monkeypatch,
) -> None:
    adapter = _adapter_module()

    monkeypatch.setenv("HSB_COMPONENT_EVIDENCE", "0")
    assert adapter._component_evidence() is False
    monkeypatch.setenv("HSB_COMPONENT_EVIDENCE", "1")
    assert adapter._component_evidence() is True
    monkeypatch.setenv("HSB_COMPONENT_EVIDENCE", "invalid")
    with np.testing.assert_raises_regex(RuntimeError, "component evidence setting"):
        adapter._component_evidence()


def test_thermofeel_component_composition_matches_pinned_public_api() -> None:
    script = (
        Path(__file__).resolve().parents[1]
        / "src/heatstressbench/app/resources/targets/thermofeel/adapters/check-composition.py"
    )

    runpy.run_path(str(script))
