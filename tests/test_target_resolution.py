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
    ): "a79a36fbf33673caf205fdbebf8e752353ff743aeef347f8e28b93dcf9c6de15",
    (
        "nasa-power",
        "heatstress-r",
    ): "6669757befd8f072716f3f1c5e9fc00f5d877ec74ce6ce334886df9de88eb406",
    (
        "nasa-power",
        "heatstress-jl",
    ): "768aae8a9f0615148a1c499f069996bc281a37e1a5fa740b9ec571a92ff65797",
    (
        "nasa-power",
        "liljegren-c",
    ): "0350f4a9c6c3c6c0d851d12918b2fd5ce0468f3cb96c20217d68dcc1745aa22b",
    (
        "nasa-power",
        "thermofeel",
    ): "e6514aa60e47282e5b2ba4b11d9402f28ecbcaba6d2547ed51d73544beff5c15",
    ("nasa-power", "pywbgt"): "e2b60a77574525884dba5cdd816d8b0c41ae9b80c52b137e2ac9c5888ed8f598",
    ("era5", "heatstress"): "048dfba570bc6bb6389db610d24f391ed1f31a5f0681f7dc87718511d755ec42",
    ("era5", "heatstress-r"): "95b5766e85cfdbda978ccaa61735bd572d89e2a9a4e273403c161d5f7e22ffc3",
    ("era5", "heatstress-jl"): "91c83ad90ba9c463801d2ff911e2dcefa0a84b62aad4be96b8a54f331c95ce47",
    ("era5", "liljegren-c"): "af2619e664dcd5c704065400333fe7d6cae22c43ac6f5ced1f69bcad8bdf244d",
    ("era5", "thermofeel"): "6682b67078e79e9247164a2f2688eeb5343982907441ff47fd8ab387c4aa3549",
    ("era5", "pywbgt"): "857ade1febfe2a7e07f12d1d1ec7a5282d21b53f99acd61b9d9522831180ee29",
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


def test_heatstress_jl_mapping_revisions_are_version_neutral() -> None:
    generated = resolve_target_configuration("heatstress-jl", "generated")
    assert generated.value["capability"]["mapping_revision"] == (
        "heatstress-jl-wbgt-liljegren-clearness-v2"
    )
    assert (
        resolve_target_configuration("heatstress-jl", "nasa-power").value[
            "mapping_revision"
        ]
        == "heatstress-jl-nasa-power-wind-height-v2"
    )
    assert (
        resolve_target_configuration("heatstress-jl", "era5").value[
            "mapping_revision"
        ]
        == "heatstress-jl-era5-global-wind-height-v3"
    )


@pytest.mark.parametrize("target", TARGETS)
def test_decomposition_resolution_is_target_explicit(target: str) -> None:
    value = resolve_target_configuration(target, "decomposition").value
    assert value["target_id"] == target
    assert value["source"] == {"schema_id": "hsb-wbgt-decomposition-sweep-v2"}
    direct = value["controls"]["direct_fraction"]
    assert direct["kind"] in {"fixed", "row-varying", "derived", "row-varying-transformed"}
