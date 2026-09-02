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
    ): "653e86d2ef7c55503be3649bc9e2507719d36bf1cd3face1875ee903dbbcd8ab",
    (
        "nasa-power",
        "heatstress-r",
    ): "fa4e96a6bdb90b2d3c4f9904af2692cf4b4561516842f5c57507f1ba6fc862aa",
    (
        "nasa-power",
        "heatstress-jl",
    ): "b1f4351ee8886fcfe8028d7a87f55b2ed752ade82b7c765de283dabea377928c",
    (
        "nasa-power",
        "argonne-liljegren-c",
    ): "daf833f54587fa20fa39699b0d2d8f0388de811dd57f3d12f81e04ac6304786e",
    (
        "nasa-power",
        "mdljts-wbgt",
    ): "160723e5f6b414a425270b8a23fc0856dbd3ad19efca83b8022fb335da10d282",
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
    ): "291d1a99292e817a8e0f95109af4240b66db41bdc92cb0aafd4ce353e7bf816a",
    ("era5", "heatstress"): "cc43323e953fcc600a7b84827f44c7245ae70195de3bc67525a79a73dd4ba5ff",
    ("era5", "heatstress-r"): "90d04b6af40e547b8ba4b5f69c285d25cad971024640cf9e082c87f004c2d900",
    ("era5", "heatstress-jl"): "327f45284572a3e6e13b781b8562543a6d2bd6170d7d71c524a750922926095e",
    (
        "era5",
        "argonne-liljegren-c",
    ): "4a7c89e795f9be98e8deea6d106932f6b5e14fb1dcb358b91916f9ddb7a05be1",
    ("era5", "mdljts-wbgt"): "225984b82d9ff6682a9473212b75e3bd4de6fe2bc5e6b624006bf1d6a382ce54",
    ("era5", "thermofeel"): "ae24623f16e8cef668931f0971c06a0333b16efd508f0986d77aae5b6492a9eb",
    (
        "era5",
        "kong-huber-pywbgt",
    ): "f4bfef80cfff625d52da3afca2ef1b7a90aec10ba3f6576af75979c0fc00d96a",
    (
        "era5",
        "kwodzicki-pywbgt",
    ): "c6d0b11427c89afce2593b20bb3db201dc02c13e0d8c132b43896d8ecde70e1d",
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
    value = resolve_target_configuration(target, variant).value

    assert value["format_version"] == 3
    assert str(value["configuration_id"]).endswith("-v4")


@pytest.mark.parametrize(("variant", "target"), _REALISTIC_GOLDENS)
def test_realistic_resolution_preserves_effective_semantics(variant: str, target: str) -> None:
    value = resolve_target_configuration(target, variant).value
    normalized = {field: value[field] for field in _GOLDEN_FIELDS}
    assert (
        hashlib.sha256(canonical_json(normalized)).hexdigest()
        == _REALISTIC_GOLDENS[(variant, target)]
    )


def test_era5_solar_geometry_transport_matches_target_native_contract() -> None:
    for target in (
        "heatstress-r",
        "heatstress-jl",
        "argonne-liljegren-c",
        "mdljts-wbgt",
        "kong-huber-pywbgt",
        "thermofeel",
    ):
        control = resolve_target_configuration(target, "era5").value["controls"][
            "solar_geometry_midpoint"
        ]
        assert control["effective"]["source_field"] == "solar_geometry_time_utc"
        assert control["effective"]["transformation"] == "identity-v1"
        assert control["transport"] == "midpoint timestamp"

    heatstress = resolve_target_configuration("heatstress", "era5").value
    assert "solar_geometry_midpoint" not in heatstress["controls"]
    assert heatstress["native_controls"]["timestamp_policy"] == "interval-start-utc-hour"

    meteor = resolve_target_configuration("meteor", "era5").value
    assert "solar_geometry_midpoint" not in meteor["controls"]
    assert meteor["native_controls"]["solar_geometry"] == "calendar-date-latitude-1200-utc"

    kwodzicki_pywbgt = resolve_target_configuration("kwodzicki-pywbgt", "era5").value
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
        resolve_target_configuration("heatstress-jl", "nasa-power").value["mapping_revision"]
        == "heatstress-jl-nasa-power-wind-height-v2"
    )
    assert (
        resolve_target_configuration("heatstress-jl", "era5").value["mapping_revision"]
        == "heatstress-jl-era5-global-wind-height-v3"
    )


@pytest.mark.parametrize(
    ("variant", "mapping_revision"),
    (
        ("nasa-power", "argonne-liljegren-c-nasa-power-native-v3"),
        ("era5", "argonne-liljegren-c-era5-global-native-v3"),
    ),
)
def test_argonne_liljegren_c_native_vertical_temperature_assumption_is_explicit(
    variant: str, mapping_revision: str
) -> None:
    value = resolve_target_configuration("argonne-liljegren-c", variant).value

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
        "terrain": "rural",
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


@pytest.mark.parametrize("target", TARGETS)
def test_decomposition_resolution_is_target_explicit(target: str) -> None:
    value = resolve_target_configuration(target, "decomposition").value
    assert value["target_id"] == target
    assert value["source"] == {"schema_id": "hsb-wbgt-decomposition-sweep-v2"}
    direct = value["controls"]["direct_fraction"]
    assert direct["kind"] in {"fixed", "row-varying", "derived", "row-varying-transformed"}
