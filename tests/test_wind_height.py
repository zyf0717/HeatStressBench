from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
import thermofeel
from earthkit.meteo.solar.array import cos_solar_zenith_angle

from heatstressbench.app import wind
from heatstressbench.app.config import load_yaml, resolve_config, template_yaml
from heatstressbench.app.data.generator_n.bundle import generate_bundle
from heatstressbench.app.data.sharded import prepare_dataset
from heatstressbench.app.diagnostics import DiagnosticError
from heatstressbench.app.targets.capabilities import resolve_target_configuration
from heatstressbench.app.wbgt import realistic
from heatstressbench.app.wbgt.realistic import (
    BASE_HEADER,
    project_canonical_workload,
    project_realistic_workload,
)
from heatstressbench.app.wind import wind_speed_2m_liljegren
from heatstressbench.errors import TargetError


def test_shared_conversion_calls_public_thermofeel_liljegren_api() -> None:
    instant = datetime(2024, 3, 20, 12)
    wind = np.asarray([0.0, 2.0])
    radiation = np.asarray([0.0, 500.0])
    latitude = np.asarray([0.0, 0.0])
    longitude = np.asarray([0.0, 0.0])
    cosine = cos_solar_zenith_angle(instant, latitude, longitude)

    expected = thermofeel.calculate_wind_speed_2m_liljegren(wind, cosine, radiation)
    actual = wind_speed_2m_liljegren(wind, radiation, latitude, longitude, [instant, instant])

    np.testing.assert_array_equal(actual, expected)
    assert actual[0] == 0.13


def test_generated_projection_converts_only_when_two_metres_is_selected(tmp_path: Path) -> None:
    source = tmp_path / "source.csv"
    source.write_text(
        ",".join(BASE_HEADER) + "\nrow-1,30,20,2,500,2024-03-20T12:00:00Z,0,0,1000,0.6\n",
        encoding="ascii",
    )
    project_canonical_workload(
        source,
        tmp_path / "two.csv",
        tmp_path / "two-map.csv",
        "heatstress",
        wind_height_m=2,
    )
    project_canonical_workload(source, tmp_path / "ten.csv", tmp_path / "ten-map.csv", "thermofeel")

    with (tmp_path / "two.csv").open(encoding="ascii", newline="") as stream:
        two = next(csv.DictReader(stream))
    with (tmp_path / "ten.csv").open(encoding="ascii", newline="") as stream:
        ten = next(csv.DictReader(stream))

    assert two["wind_speed_m_s"] == "1.449559"
    assert ten["wind_speed_m_s"] == "2"


def test_single_shard_conversion_is_reused_across_configurable_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "dataset"
    generate_bundle(root)
    prepared = prepare_dataset(root)
    shard = prepared.adapter.execution_shards(prepared.value, 10_000)[0]
    calls = 0

    def count_conversion(*args: object, **kwargs: object) -> np.ndarray:
        nonlocal calls
        calls += 1
        return wind.wind_speed_2m_liljegren(*args, **kwargs)

    monkeypatch.setattr(realistic, "wind_speed_2m_liljegren", count_conversion)
    prepared.adapter.materialize_target_shards(
        prepared.value,
        shard,
        tmp_path / "projected",
        ("heatstress", "heatstress-r", "meteor"),
        {"heatstress": 2, "heatstress-r": 2, "meteor": 2},
    )

    assert calls == 1


def test_nasa_projection_uses_native_two_metre_wind(tmp_path: Path) -> None:
    source = tmp_path / "source.csv"
    source.write_text(
        "row_id,location_id,window_id,interval_start_utc,solar_geometry_time_utc,"
        "longitude_deg_east,latitude_deg_north,air_temperature_c,dew_point_c,"
        "wind_speed_2m_m_s,wind_speed_10m_m_s,pressure_hpa,ghi_w_m2,"
        "normalized_dhi_w_m2,direct_fraction\n"
        "row-1,singapore,2024-03,2024-03-20T12:00:00Z,2024-03-20T12:30:00Z,"
        "103.8,1.35,30,20,1.25,2,1000,500,200,0.6\n",
        encoding="ascii",
    )
    project_realistic_workload(
        source,
        tmp_path / "output.csv",
        tmp_path / "map.csv",
        "heatstress-r",
        wind_height_m=2,
    )

    with (tmp_path / "output.csv").open(encoding="ascii", newline="") as stream:
        row = next(csv.DictReader(stream))
    assert row["wind_speed_m_s"] == "1.25"


def test_nasa_liljegren_c_projection_keeps_ten_metre_wind(tmp_path: Path) -> None:
    source = tmp_path / "source.csv"
    source.write_text(
        "row_id,location_id,window_id,interval_start_utc,solar_geometry_time_utc,"
        "longitude_deg_east,latitude_deg_north,air_temperature_c,dew_point_c,"
        "wind_speed_2m_m_s,wind_speed_10m_m_s,pressure_hpa,ghi_w_m2,"
        "normalized_dhi_w_m2,direct_fraction\n"
        "row-1,singapore,2024-03,2024-03-20T12:00:00Z,2024-03-20T12:30:00Z,"
        "103.8,1.35,30,20,1.25,2,1000,500,200,0.6\n",
        encoding="ascii",
    )
    project_realistic_workload(
        source,
        tmp_path / "output.csv",
        tmp_path / "map.csv",
        "argonne-liljegren-c",
    )

    with (tmp_path / "output.csv").open(encoding="ascii", newline="") as stream:
        row = next(csv.DictReader(stream))
    assert row["wind_speed_m_s"] == "2"


def test_yaml_and_target_configuration_bind_effective_wind_height(tmp_path: Path) -> None:
    path = tmp_path / "run.yaml"
    path.write_text(template_yaml(), encoding="utf-8")
    config = resolve_config(load_yaml(path), check_environment=False)
    heights = {target.id: target.wind_height_m for target in config.targets}

    assert {target: heights[target] for target in ("heatstress", "heatstress-r", "meteor")} == {
        "heatstress": 2,
        "heatstress-r": 2,
        "meteor": 2,
    }
    assert all(
        height == 10
        for target, height in heights.items()
        if target not in {"heatstress", "heatstress-r", "meteor"}
    )

    nasa = resolve_target_configuration("heatstress", "nasa-power", wind_height_m=2)
    assert nasa.value["wind_input"] == {
        "height_m": 2,
        "source_field": "wind_speed_2m_m_s",
        "source_height_m": 2,
        "target_field": "wind_speed_m_s",
        "transformation": "nasa-power-native-ws2m-v1",
    }
    generated = resolve_target_configuration("meteor", "generated", wind_height_m=2)
    assert generated.value["wind_input"]["transformation"] == ("thermofeel-liljegren-urban-v1")
    with pytest.raises(TargetError, match="wind height is unavailable"):
        resolve_target_configuration("thermofeel", "generated", wind_height_m=2)

    path.write_text(template_yaml().replace("wind_height_m: 2", "wind_height_m: 3", 1))
    with pytest.raises(DiagnosticError, match="wind_height_m must be 2 or 10"):
        resolve_config(load_yaml(path), check_environment=False)
