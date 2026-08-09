from __future__ import annotations

import hashlib

import pytest

from heatstressbench.app.targets.capabilities import resolve_target_configuration
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.framework.records import canonical_json

_REALISTIC_GOLDENS = {
    (
        "nasa-power",
        "heatstress",
    ): "091041184d62c2f97a302e7cdc68f09868324d4d20ccc54ef1fbb8cf075573b6",
    (
        "nasa-power",
        "heatstress-r",
    ): "76468d633c2a2f17fcc4023dbdad8086664ae98f8f2792684709d44ac3b64bb5",
    (
        "nasa-power",
        "heatstress-jl",
    ): "2e67bb362850148d12aa1dce7a6c0e60b9298b8458f1aaf23a752ef99f342cc4",
    (
        "nasa-power",
        "liljegren-c",
    ): "020abeb8164cfa6a6c2b350c53916b30f4517b24fa37480182081be0385b1c77",
    (
        "nasa-power",
        "thermofeel",
    ): "5dccd477c55e50bf7ae5840ea5c0ca7db9ee82b914292955f3bfab472a927bf9",
    ("nasa-power", "pywbgt"): "2af0d42058b11216be294a58aa7c0bd12bcc912ea2b267c01cdb970ad9857cbc",
    ("era5", "heatstress"): "5e6abefd3eb1fa83948ae66f277854eb36b3df6bb15df646f9804d3756181195",
    ("era5", "heatstress-r"): "782f9aee44ac23ceea71d2eff06fb466ded6e4dfad4c48963014d81a03e05a1a",
    ("era5", "heatstress-jl"): "51ed6a57f46260452f797250c897969f15575fd5b08bfb0c2a80ad5ba412102b",
    ("era5", "liljegren-c"): "c00d79bad45648153eed8d14f1b0c635ae6c038329fae92235fa914ad8dba748",
    ("era5", "thermofeel"): "5691ad9024e46522b2da4ee608748e4fb88fb59a0714f6e13f2f0a55a0f86035",
    ("era5", "pywbgt"): "f1cb485dca6c585e288c30f1108dce8dded1f004de38f02ca3fc4ec133e014ed",
}
_GOLDEN_FIELDS = (
    "controls",
    "format_version",
    "mapping_revision",
    "mode",
    "native_controls",
    "operation_id",
    "source",
    "target_id",
)


@pytest.mark.parametrize(("variant", "target"), _REALISTIC_GOLDENS)
def test_realistic_resolution_preserves_legacy_effective_semantics(
    variant: str, target: str
) -> None:
    value = resolve_target_configuration(target, variant).value
    normalized = {field: value[field] for field in _GOLDEN_FIELDS}
    assert (
        hashlib.sha256(canonical_json(normalized)).hexdigest()
        == _REALISTIC_GOLDENS[(variant, target)]
    )


@pytest.mark.parametrize("target", TARGETS)
def test_generated_resolution_comes_from_target_capability(target: str) -> None:
    resolved = resolve_target_configuration(target, "generated")
    assert resolved.value["target_id"] == target
    assert resolved.value["source"] == {"schema_id": "hsb-wbgt-input-v1"}
    assert resolved.value["capability"] == {
        "mapping_revision": resolved.value["capability"]["mapping_revision"],
        "sha256": resolved.capability_sha256,
    }
    assert resolved.sha256 == hashlib.sha256(resolved.content).hexdigest()


@pytest.mark.parametrize("target", TARGETS)
def test_decomposition_resolution_is_target_explicit(target: str) -> None:
    value = resolve_target_configuration(target, "decomposition").value
    assert value["target_id"] == target
    assert value["source"] == {"schema_id": "hsb-wbgt-decomposition-sweep-v2"}
    direct = value["controls"]["direct_fraction"]
    assert direct["kind"] in {"fixed", "row-varying", "derived", "row-varying-transformed"}
