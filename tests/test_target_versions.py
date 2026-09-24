from __future__ import annotations

import pytest
import yaml

from heatstressbench.app.catalog import ids
from heatstressbench.app.targets.versions import (
    default_version,
    listed_versions,
    portable_source_identity,
    resolve_version,
)
from heatstressbench.errors import TargetError


def test_every_target_has_a_valid_version_catalogue() -> None:
    for target in ids("targets"):
        resolved = resolve_version(target)
        assert resolved.requested == default_version(target)
        assert resolved.requested in listed_versions(target)
        assert resolved.support == "tested"
        assert resolved.entry_sha256 is not None
        assert resolved.adapter_profile
        assert resolved.catalogue_path.is_file()
        assert resolved.source == portable_source_identity(resolved.recipe)


def test_meteor_catalogues_two_exact_cran_sources() -> None:
    expected = {
        "0.4-5": "91a38df68443d6b76adbc5b994c52926c0a5e61aea820589b1a0bd9149748fcd",
        "0.4-4": "07edcf7030abf148fd71c54871319a711564ff8266955302891cbd19f649a13f",
    }
    assert listed_versions("meteor") == tuple(expected)
    for version, digest in expected.items():
        resolved = resolve_version("meteor", version)
        assert resolved.recipe["revision"] == {"version": version}
        assert resolved.recipe["acquisition"]["source_sha256"] == digest
        assert resolved.adapter_profile == "meteor-wbgt-v3"


def test_heatstress_jl_catalogues_v050_as_the_supported_default() -> None:
    assert default_version("heatstress-jl") == "0.5.0"
    assert listed_versions("heatstress-jl") == ("0.5.0", "0.4.0", "0.3.2")
    resolved = resolve_version("heatstress-jl", "0.5.0")
    assert resolved.support == "tested"
    assert resolved.recipe["revision"] == {
        "git_tree_sha1": "236117208d7d393ab4aff4a2b3bf6a6f553d0ecc",
        "version": "0.5.0",
    }
    assert resolved.adapter_profile == "heatstress-jl-v0.5.0-wbgt-liljegren-clearness-v4"

    intermediate = resolve_version("heatstress-jl", "0.4.0")
    assert intermediate.support == "tested"
    assert intermediate.recipe["revision"] == {
        "git_tree_sha1": "d8673dbaf86b8034bbc24481137551149415ee60",
        "version": "0.4.0",
    }
    assert intermediate.adapter_profile == "heatstress-jl-v0.4.0-wbgt-liljegren-clearness-v4"


@pytest.mark.parametrize(
    ("target", "version", "digest"),
    [
        (
            "heatmetrics",
            "v1.0",
            "30f40f8e836f8eda921f41f157bfdf18051b124ac9f51b85b3ef772a435c6437",
        ),
        (
            "lwbgt",
            "0.4.0",
            "9da8dbf3980234a502b315dce407e4ed165cb64885d27c032155864e10bffc0a",
        ),
    ],
)
def test_new_targets_bind_exact_source_archives(target: str, version: str, digest: str) -> None:
    resolved = resolve_version(target, version)

    assert resolved.source == {
        "kind": "source-distribution",
        "sha256": digest,
        "url": resolved.recipe["acquisition"]["source_url"],
    }


def test_unlisted_heatmetrics_version_is_not_resolvable_without_a_fixed_archive() -> None:
    with pytest.raises(TargetError, match="not resolvable"):
        resolve_version("heatmetrics", "1.1")


def test_kong_huber_catalogue_binds_exact_commit_tree_and_qualified_coverage() -> None:
    resolved = resolve_version("kong-huber-pywbgt")

    assert resolved.requested == "v1.0.0"
    assert resolved.resolved == "1.0.0"
    assert resolved.recipe["revision"] == {
        "commit": "b40942b66184e20efbcdc267d672aed009390956",
        "source_tree": "5b76fe130d7f9bc690e96cafc8ee599d8efd82c5",
        "version": "1.0.0",
    }
    assert resolved.source == {
        "commit": "b40942b66184e20efbcdc267d672aed009390956",
        "kind": "git-tree",
        "tree_sha1": "5b76fe130d7f9bc690e96cafc8ee599d8efd82c5",
    }
    era5 = resolve_version(
        "kong-huber-pywbgt",
        provider="era5",
        preset="era5-global",
        purpose="comparison",
    )
    assert era5.support == "tested"
    assert "era5-global" in era5.tested["datasets"]


def test_unlisted_package_version_is_optimistically_resolved() -> None:
    resolved = resolve_version("meteor", "0.4-6", provider="csv", purpose="comparison", preset=None)
    assert resolved.support == "untested-version"
    assert resolved.entry_sha256 is None
    assert resolved.recipe["revision"] == {"version": "0.4-6"}
    assert "source_sha256" not in resolved.recipe["acquisition"]
    assert resolved.adapter_profile == "meteor-wbgt-v3"


@pytest.mark.parametrize(
    ("target", "version"),
    [
        ("kwodzicki-pywbgt", "1!2.0"),
        ("heatstress-jl", "0.4.0-rc1+build.2"),
        ("meteor", "0.4-6"),
    ],
)
def test_unlisted_package_version_uses_ecosystem_syntax(target: str, version: str) -> None:
    assert resolve_version(target, version).support == "untested-version"


@pytest.mark.parametrize(
    ("target", "version"),
    [
        ("kwodzicki-pywbgt", "3.0.7+"),
        ("kwodzicki-pywbgt", "3..0"),
        ("heatstress-jl", "0.4"),
        ("heatstress-jl", "1!2.0"),
        ("meteor", "3.0+"),
        ("meteor", "3.0rc1"),
    ],
)
def test_invalid_ecosystem_package_version_is_rejected(target: str, version: str) -> None:
    with pytest.raises(TargetError, match="not resolvable"):
        resolve_version(target, version)


def test_listed_version_with_new_combination_warns_without_losing_identity() -> None:
    resolved = resolve_version("meteor", "0.4-5", provider="netcdf", purpose="comparison")
    assert resolved.support == "untested-combination"
    assert resolved.entry_sha256 is not None
    assert resolved.recipe["acquisition"]["source_sha256"]


def test_tested_dataset_and_purpose_claims_are_independent() -> None:
    assert (
        resolve_version(
            "meteor",
            "0.4-5",
            provider="csv",
            preset=None,
            purpose="performance",
        ).support
        == "tested"
    )
    assert (
        resolve_version(
            "meteor",
            "0.4-5",
            provider="netcdf",
            preset=None,
            purpose="comparison",
        ).support
        == "untested-combination"
    )


@pytest.mark.parametrize("version", ["latest", "../0.4-5", "0.4-5'", ""])
def test_invalid_package_version_is_not_resolvable(version: str) -> None:
    with pytest.raises(TargetError, match="not resolvable"):
        resolve_version("meteor", version)


def test_source_revision_target_does_not_accept_unlisted_selector() -> None:
    with pytest.raises(TargetError, match="not resolvable"):
        resolve_version("heatstress", "f00baa7")


def test_portable_source_identity_rejects_malformed_digest() -> None:
    with pytest.raises(TargetError, match="portable source identity"):
        portable_source_identity(
            {
                "acquisition": {
                    "mode": "pypi-exact-version",
                    "source_sha256": "0" * 63,
                    "source_url": "https://files.pythonhosted.org/target.tar.gz",
                },
                "revision": {"version": "1.0.0"},
            }
        )


def test_catalogues_are_safe_plain_yaml() -> None:
    for target in ids("targets"):
        resolved = resolve_version(target)
        value = yaml.safe_load(resolved.catalogue_path.read_bytes())
        assert set(value) == {"schema_version", "default", "versions"}
        assert value["schema_version"] == 3
