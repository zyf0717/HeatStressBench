from __future__ import annotations

import hashlib

import pytest

from heatstressbench.app.targets.capabilities import resolve_target_configuration
from heatstressbench.app.wbgt.realistic import TARGETS
from heatstressbench.app.wind import CONFIGURABLE_WIND_TERRAIN_TARGETS
from heatstressbench.errors import TargetError
from heatstressbench.framework.records import canonical_json

_REALISTIC_GOLDENS = {
    (
        "nasa-power",
        "heatstress",
    ): "653e86d2ef7c55503be3649bc9e2507719d36bf1cd3face1875ee903dbbcd8ab",
    (
        "nasa-power",
        "heatstress-r",
    ): "fa4e96a6bdb90b2d3c4f9904af2692cf4b4561516842f5c57507f1ba6fc862aa",
    (
        "nasa-power",
        "heatmetrics",
    ): "a9a7f34e35cdbe0a051717218a3c6cc2fed0e3f733ee4fdf5adb45b3ad43edaf",
    (
        "nasa-power",
        "heatstress-jl",
    ): "a3c298d25525e0b2b2e228836c2460c71eddd27069e629076d01eb36207e267d",
    (
        "nasa-power",
        "argonne-liljegren-c",
    ): "bdbb47bcea787e611db58fc5d951f95c50be2abd901a3a5b27271ef6558b92b7",
    (
        "nasa-power",
        "mdljts-wbgt",
    ): "90a2a45044918c0b2be20f7b7d17993b530c501778e36e275f37251a1ebc45fe",
    (
        "nasa-power",
        "thermofeel",
    ): "865213ca44c8f7d0026b2ad12654d1aa1e3b6e730e13369ed7c49c2c365b3bf4",
    (
        "nasa-power",
        "kong-huber-pywbgt",
    ): "113a2767d284688db5a1c989bb4f738f0d1cf8cfa5cdc177a965df084a33d152",
    (
        "nasa-power",
        "kwodzicki-pywbgt",
    ): "1efe4279dd5d88ad310769e06c3f4a8f34229218d4f6aba5f9f622a532b2ced5",
    (
        "nasa-power",
        "lwbgt",
    ): "c53fefb9e9eb21c1f12d14d3b255e8309c21f318ca2511cb9e36b40c171fe01f",
    ("era5", "heatstress"): "cc43323e953fcc600a7b84827f44c7245ae70195de3bc67525a79a73dd4ba5ff",
    ("era5", "heatstress-r"): "90d04b6af40e547b8ba4b5f69c285d25cad971024640cf9e082c87f004c2d900",
    ("era5", "heatmetrics"): "a3e4b9854da4054b839ea546f8cb2a1f69e888be213c480acec2642e36707bb6",
    ("era5", "heatstress-jl"): "ea269071c888f7e609445a752d1d0612a7d8a1ab352b57810a10930e5011257b",
    (
        "era5",
        "argonne-liljegren-c",
    ): "0bce4ddb3b001b2d80859453bc5130efbedb5e3c33b4091bd69066758e2fac9e",
    ("era5", "mdljts-wbgt"): "7f2dd57a6c3ce8f655719541439f4f3ba88f36555d2e8890856d763a2e145c98",
    ("era5", "thermofeel"): "ae24623f16e8cef668931f0971c06a0333b16efd508f0986d77aae5b6492a9eb",
    (
        "era5",
        "kong-huber-pywbgt",
    ): "f4bfef80cfff625d52da3afca2ef1b7a90aec10ba3f6576af75979c0fc00d96a",
    (
        "era5",
        "kwodzicki-pywbgt",
    ): "b87a1621808c3888d1204fbc41db2e2f6530afd341d46b8dddd0bd5b83a89e22",
    ("era5", "lwbgt"): "816dcb36b8cabff3373d2526f446c5dff51202e9ba4f6a4ef20b707e4ca449e5",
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


@pytest.mark.parametrize("variant", ("generated", "decomposition", "nasa-power", "era5"))
@pytest.mark.parametrize("target", TARGETS)
def test_target_configurations_use_one_current_format(variant: str, target: str) -> None:
    value = resolve_target_configuration(
        target,
        variant,
        wind_terrain="urban" if target in CONFIGURABLE_WIND_TERRAIN_TARGETS else None,
    ).value

    assert value["format_version"] == 3
    assert str(value["configuration_id"]).endswith("-v4")


@pytest.mark.parametrize(("variant", "target"), _REALISTIC_GOLDENS)
def test_realistic_resolution_preserves_effective_semantics(variant: str, target: str) -> None:
    value = resolve_target_configuration(
        target,
        variant,
        wind_terrain="urban" if target in CONFIGURABLE_WIND_TERRAIN_TARGETS else None,
    ).value
    normalized = {field: value[field] for field in _GOLDEN_FIELDS}
    assert (
        hashlib.sha256(canonical_json(normalized)).hexdigest()
        == _REALISTIC_GOLDENS[(variant, target)]
    )


def test_era5_solar_geometry_transport_matches_target_native_contract() -> None:
    for target in (
        "heatmetrics",
        "heatstress-r",
        "heatstress-jl",
        "argonne-liljegren-c",
        "mdljts-wbgt",
        "kong-huber-pywbgt",
        "lwbgt",
        "thermofeel",
    ):
        control = resolve_target_configuration(
            target,
            "era5",
            wind_terrain="urban" if target in CONFIGURABLE_WIND_TERRAIN_TARGETS else None,
        ).value["controls"]["solar_geometry_midpoint"]
        assert control["effective"]["source_field"] == "solar_geometry_time_utc"
        assert control["effective"]["transformation"] == "identity-v1"
        assert control["transport"] == "midpoint timestamp"

    heatstress = resolve_target_configuration("heatstress", "era5").value
    assert "solar_geometry_midpoint" not in heatstress["controls"]
    assert heatstress["native_controls"]["timestamp_policy"] == "interval-start-utc-hour"

    meteor = resolve_target_configuration("meteor", "era5").value
    assert "solar_geometry_midpoint" not in meteor["controls"]
    assert meteor["native_controls"]["solar_geometry"] == "calendar-date-latitude-1200-utc"

    kwodzicki_pywbgt = resolve_target_configuration(
        "kwodzicki-pywbgt", "era5", wind_terrain="urban"
    ).value
    assert kwodzicki_pywbgt["controls"]["solar_geometry_midpoint"]["transport"] == (
        "interval-end timestamp minus half of 60-minute average"
    )
    assert kwodzicki_pywbgt["native_controls"]["timestamp"] == {
        "averaging_period_minutes": "60",
        "effective_geometry_time": "interval-midpoint",
        "source_timestamp": "interval-start",
        "supplied_target_timestamp": "interval-end",
    }


@pytest.mark.parametrize("target", TARGETS)
def test_generated_resolution_comes_from_target_capability(target: str) -> None:
    resolved = resolve_target_configuration(
        target,
        "generated",
        wind_terrain="urban" if target in CONFIGURABLE_WIND_TERRAIN_TARGETS else None,
    )
    assert resolved.value["target_id"] == target
    assert resolved.value["source"] == {"schema_id": "hsb-wbgt-input-v1"}
    assert resolved.value["capability"] == {
        "mapping_revision": resolved.value["capability"]["mapping_revision"],
        "sha256": resolved.capability_sha256,
    }
    assert resolved.sha256 == hashlib.sha256(resolved.content).hexdigest()


def test_heatstress_jl_mapping_revisions_are_version_neutral() -> None:
    generated = resolve_target_configuration("heatstress-jl", "generated", wind_terrain="urban")
    assert generated.value["capability"]["mapping_revision"] == (
        "heatstress-jl-wbgt-liljegren-clearness-v3"
    )
    assert (
        resolve_target_configuration("heatstress-jl", "nasa-power", wind_terrain="urban").value[
            "mapping_revision"
        ]
        == "heatstress-jl-nasa-power-wind-height-v3"
    )
    assert (
        resolve_target_configuration("heatstress-jl", "era5", wind_terrain="urban").value[
            "mapping_revision"
        ]
        == "heatstress-jl-era5-global-wind-height-v4"
    )


@pytest.mark.parametrize(
    ("variant", "mapping_revision"),
    (
        ("nasa-power", "argonne-liljegren-c-nasa-power-native-v4"),
        ("era5", "argonne-liljegren-c-era5-global-native-v4"),
    ),
)
def test_argonne_liljegren_c_native_vertical_temperature_assumption_is_explicit(
    variant: str, mapping_revision: str
) -> None:
    value = resolve_target_configuration("argonne-liljegren-c", variant, wind_terrain="urban").value

    assert value["mapping_revision"] == mapping_revision
    assert value["controls"]["wind_speed_10m_m_s"]["effective"] == {
        "interpretation": "10 m wind speed",
        "kind": "row-varying",
        "source_field": "wind_speed_10m_m_s",
        "transformation": "identity-v1",
        "unit": "m s-1",
    }
    assert value["controls"]["wind_measurement_height_m"]["effective"] == {
        "interpretation": "wind measurement height above surface",
        "kind": "scalar",
        "transformation": "identity-v1",
        "unit": "m",
        "value": "10",
    }
    assert value["controls"]["vertical_temperature_difference_c"]["effective"] == {
        "citation": {
            "authors": ["Keith R. Spangler", "Shixin Liang", "Gregory A. Wellenius"],
            "doi": "10.1038/s41597-022-01405-3",
            "locator": "Table 1, Temperature Lapse",
            "title": (
                "Wet-Bulb Globe Temperature, Universal Thermal Climate Index, and Other "
                "Heat Metrics for US Counties, 2000-2020"
            ),
            "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC9206009/",
            "year": 2022,
        },
        "derivation": "-6.5 degC/km * (10 m - 2 m)",
        "interpretation": "vertical temperature difference (upper minus lower)",
        "kind": "scalar",
        "policy": "standard-environmental-lapse-rate-6.5k-per-km",
        "provenance": "heatstressbench-supplied-missing-input-assumption",
        "rationale": (
            "Standard environmental lapse-rate assumption over the height difference "
            "between 10 m and 2 m; supplied because the source datasets do not provide "
            "the vertical temperature difference required by the original C wind-height "
            "adjustment."
        ),
        "unit": "degC",
        "value": "-0.052",
    }
    assert value["native_controls"] == {
        "averaging_period_minutes": "0",
        "radiation_partition": "target-derived",
        "terrain": "urban",
        "vertical_temperature_difference_c": "-0.052",
        "vertical_temperature_difference_policy": ("standard-environmental-lapse-rate-6.5k-per-km"),
        "vertical_temperature_difference_provenance": (
            "heatstressbench-supplied-missing-input-assumption"
        ),
        "vertical_temperature_difference_rationale": (
            "Standard environmental lapse-rate assumption over the height difference "
            "between 10 m and 2 m; supplied because the source datasets do not provide "
            "the vertical temperature difference required by the original C wind-height "
            "adjustment."
        ),
        "wind_measurement_height_m": "10",
        "workers": "1",
    }


@pytest.mark.parametrize(
    "target",
    (
        "argonne-liljegren-c",
        "heatmetrics",
        "heatstress-jl",
        "kwodzicki-pywbgt",
        "lwbgt",
        "mdljts-wbgt",
    ),
)
@pytest.mark.parametrize("variant", ("generated", "decomposition", "nasa-power", "era5"))
def test_selectable_wind_terrain_is_resolved_and_identity_bound(target: str, variant: str) -> None:
    urban = resolve_target_configuration(
        target,
        variant,
        wind_terrain="urban" if target in CONFIGURABLE_WIND_TERRAIN_TARGETS else None,
    )
    rural = resolve_target_configuration(target, variant, wind_terrain="rural")

    assert urban.value["controls"]["wind_terrain"] == {"kind": "scalar", "value": "urban"}
    assert rural.value["controls"]["wind_terrain"] == {"kind": "scalar", "value": "rural"}
    assert urban.id.endswith("-wind-terrain-urban-v4")
    assert rural.id.endswith("-wind-terrain-rural-v4")
    assert urban.sha256 != rural.sha256
    if variant in {"nasa-power", "era5"}:
        assert urban.value["native_controls"]["terrain"] == "urban"
        assert rural.value["native_controls"]["terrain"] == "rural"


def test_fixed_wind_terrain_target_rejects_selection() -> None:
    with pytest.raises(TargetError, match="wind terrain is unavailable"):
        resolve_target_configuration("thermofeel", "generated", wind_terrain="urban")


@pytest.mark.parametrize("target", TARGETS)
def test_decomposition_resolution_is_target_explicit(target: str) -> None:
    value = resolve_target_configuration(
        target,
        "decomposition",
        wind_terrain="urban" if target in CONFIGURABLE_WIND_TERRAIN_TARGETS else None,
    ).value
    assert value["target_id"] == target
    assert value["source"] == {"schema_id": "hsb-wbgt-decomposition-sweep-v2"}
    direct = value["controls"]["direct_fraction"]
    assert direct["kind"] in {"fixed", "row-varying", "derived", "row-varying-transformed"}
