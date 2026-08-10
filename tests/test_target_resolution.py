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
    ): "a8815c6533cabd8073abd8393e1d3a7304f98cd62558ccef9a00cd2b27c672bd",
    (
        "nasa-power",
        "heatstress-r",
    ): "947bfe621f8a3b240bf56af54453bce92f2231c95ecf1966ce7d73737fe2d58c",
    (
        "nasa-power",
        "heatstress-jl",
    ): "55956e48b4ce7b22076b6ad4f75a4e45990ffc424d218d8fe7a03d11c7265b64",
    (
        "nasa-power",
        "liljegren-c",
    ): "bfbd690063a33d3d99908b33b5d9b29a8034251bddc30ba53fd6acec6dc4b8d3",
    (
        "nasa-power",
        "thermofeel",
    ): "e520a5d6269575b1c6af79051fc33481c0b4be1b28afa72fa6be5f9139da100c",
    ("nasa-power", "pywbgt"): "c05040c3ee05113292b62df5e34593fb59e86ecb476c6e18adb4e261aa3505b6",
    ("era5", "heatstress"): "048dfba570bc6bb6389db610d24f391ed1f31a5f0681f7dc87718511d755ec42",
    ("era5", "heatstress-r"): "95b5766e85cfdbda978ccaa61735bd572d89e2a9a4e273403c161d5f7e22ffc3",
    ("era5", "heatstress-jl"): "837f46eff7ebdba98d7b05940d58c539caf7134052ce1543af4bc576253a4089",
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


@pytest.mark.parametrize("target", TARGETS)
def test_decomposition_resolution_is_target_explicit(target: str) -> None:
    value = resolve_target_configuration(target, "decomposition").value
    assert value["target_id"] == target
    assert value["source"] == {"schema_id": "hsb-wbgt-decomposition-sweep-v2"}
    direct = value["controls"]["direct_fraction"]
    assert direct["kind"] in {"fixed", "row-varying", "derived", "row-varying-transformed"}
