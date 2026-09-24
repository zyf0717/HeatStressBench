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
    ): "573c3a288685519c108de0c05a836611857eeb4203d85792e4141ca592362244",
    (
        "nasa-power",
        "heatstress-r",
    ): "fa4e96a6bdb90b2d3c4f9904af2692cf4b4561516842f5c57507f1ba6fc862aa",
    (
        "nasa-power",
        "heatmetrics",
    ): "3d7e6440f88c3f63bd580c6db1d1463b6d545e2b54b63f52734ec4df8175a652",
    (
        "nasa-power",
        "heatstress-jl",
    ): "a2b9229c5bea39adbaff57f8d8cc6f67a1f065311446ed74d90043a93391f5ef",
    (
        "nasa-power",
        "argonne-liljegren-c",
    ): "ac2c40bdfbabb26cdcc8ef27bc457ea8d1339f2ac8e533a74165d5de8665c91a",
    (
        "nasa-power",
        "mdljts-wbgt",
    ): "132505353cf128a4d10799ed98f29b3eff0f54d4f43d69feda9c10e181fcae5f",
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
    ): "c775b4dbb27b3cd60497edd7c2ffca4ccfad6942bcece65e8f4c4930ab094ca5",
    (
        "nasa-power",
        "lwbgt",
    ): "8e7da0184b9d8ed5717bbe75d553f136e16bf9f43a0dbe0ce690c80f01696268",
    ("era5", "heatstress"): "9cc0ef8fee6ff200bedf5b88dedcc443c49837943048fc6afcbf693e2d96c0c0",
    ("era5", "heatstress-r"): "90d04b6af40e547b8ba4b5f69c285d25cad971024640cf9e082c87f004c2d900",
    ("era5", "heatmetrics"): "93720521ed27593e5b05c0d33cdb2b3ce3a1a7eb0923c6e305a37dedbea51596",
    ("era5", "heatstress-jl"): "5e3ce0bf39f7254d816efc8f4b2914806d20508d8f145c9c43a0cc8aedf0d9b9",
    (
        "era5",
        "argonne-liljegren-c",
    ): "5162781b726a96ef9bb2df8a9206a52afb98352cdaebb16e24a7668e31c1881c",
    ("era5", "mdljts-wbgt"): "5eb196d651c6ab04a45a7dfddb579e60474efd40410f249a737fdfe2f58097af",
    ("era5", "thermofeel"): "ae24623f16e8cef668931f0971c06a0333b16efd508f0986d77aae5b6492a9eb",
    (
        "era5",
        "kong-huber-pywbgt",
    ): "f4bfef80cfff625d52da3afca2ef1b7a90aec10ba3f6576af75979c0fc00d96a",
    (
        "era5",
        "kwodzicki-pywbgt",
    ): "b83cd7e16ce0b29aa78778a05cd0ea79e9ba29a128b4d71b00134ea70895ea47",
    ("era5", "lwbgt"): "df615f79e538686233cf483b946a43876a65ec81db2e676b60a05671f986fe2a",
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
        == "heatstress-jl-nasa-power-wind-height-v4"
    )
    assert (
        resolve_target_configuration("heatstress-jl", "era5", wind_terrain="urban").value[
            "mapping_revision"
        ]
        == "heatstress-jl-era5-global-wind-height-v5"
    )


@pytest.mark.parametrize(
    ("variant", "mapping_revision"),
    (
        ("nasa-power", "argonne-liljegren-c-nasa-power-native-v5"),
        ("era5", "argonne-liljegren-c-era5-global-native-v5"),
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
        "applicability": "nighttime SRDT stability classification",
        "citations": [
            {
                "authors": ["Jielun Sun", "et al."],
                "doi": "10.1002/2015RG000487",
                "journal": "Reviews of Geophysics",
                "locator": "Abstract",
                "pages": "956-993",
                "title": (
                    "Review of wave-turbulence interactions in the stable atmospheric "
                    "boundary layer"
                ),
                "url": "https://doi.org/10.1002/2015RG000487",
                "volume": "53",
                "year": 2015,
            },
            {
                "authors": [
                    "Amandine Kaiser",
                    "Davide Faranda",
                    "Sebastian Krumscheid",
                    "Danijel Belušić",
                    "Nikki Vercauteren",
                ],
                "doi": "10.1175/JAS-D-19-0287.1",
                "journal": "Journal of the Atmospheric Sciences",
                "locator": "Introduction",
                "pages": "2921-2940",
                "title": (
                    "Detecting Regime Transitions of the Nocturnal and Polar Near-Surface "
                    "Temperature Inversion"
                ),
                "url": "https://doi.org/10.1175/JAS-D-19-0287.1",
                "volume": "77",
                "year": 2020,
            },
        ],
        "derivation": (
            "nominal positive value; only the sign is consumed by the nighttime classifier"
        ),
        "interpretation": "vertical temperature difference (upper minus lower)",
        "kind": "scalar",
        "policy": "fixed-positive-nocturnal-inversion-sign-v1",
        "provenance": ("heatstressbench-supplied-missing-input-nocturnal-inversion-assumption"),
        "rationale": (
            "Nominal positive upper-minus-lower temperature difference representing a "
            "nocturnal near-surface inversion when the source dataset lacks a vertical "
            "temperature profile. The Liljegren SRDT classifier uses only the sign of this "
            "value and only at night; the value is not an observed or estimated inversion "
            "strength."
        ),
        "unit": "degC",
        "value": "1",
    }
    assert value["native_controls"] == {
        "averaging_period_minutes": "0",
        "radiation_partition": "target-derived",
        "terrain": "urban",
        "vertical_temperature_difference_c": "1",
        "vertical_temperature_difference_policy": "fixed-positive-nocturnal-inversion-sign-v1",
        "vertical_temperature_difference_provenance": (
            "heatstressbench-supplied-missing-input-nocturnal-inversion-assumption"
        ),
        "vertical_temperature_difference_rationale": (
            "Nominal positive upper-minus-lower temperature difference representing a "
            "nocturnal near-surface inversion when the source dataset lacks a vertical "
            "temperature profile. The Liljegren SRDT classifier uses only the sign of this "
            "value and only at night; the value is not an observed or estimated inversion "
            "strength."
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
@pytest.mark.parametrize("variant", ("nasa-power", "era5"))
def test_liljegren_targets_share_positive_nocturnal_inversion_assumption(
    target: str, variant: str
) -> None:
    value = resolve_target_configuration(target, variant, wind_terrain="urban").value

    assert value["controls"]["vertical_temperature_difference_c"]["effective"]["value"] == "1"
    assert value["native_controls"]["vertical_temperature_difference_c"] == "1"
    assert value["native_controls"]["vertical_temperature_difference_policy"] == (
        "fixed-positive-nocturnal-inversion-sign-v1"
    )
    assert value["native_controls"]["vertical_temperature_difference_provenance"] == (
        "heatstressbench-supplied-missing-input-nocturnal-inversion-assumption"
    )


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
