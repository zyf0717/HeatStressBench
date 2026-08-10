from __future__ import annotations

import json
from collections import Counter
from hashlib import sha256
from pathlib import Path

import pytest

from heatstressbench.app.data.generator_n.bundle import generate_bundle, verify_bundle
from heatstressbench.app.data.generator_n.generator import (
    DAYLIGHT_COUNT,
    NIGHT_COUNT,
    ROW_COUNT,
    SEED,
    SplitMix64,
    generate_records,
    iter_records,
    midpoint_stratified,
    permutation,
)
from heatstressbench.app.data.generator_n.serialization import (
    canonical_row_line,
    fixed_decimal,
    serialize_workload,
)
from heatstressbench.errors import GenerationError

EXPECTED_DRAWS = (
    0x0A6A9D55DB13FB28,
    0x34752CDB2125A3F1,
    0x5CACB21787E04CD0,
    0x4C3716D365B2FE4E,
)
EXPECTED_FIRST_ROW = (
    b"wbgt-row-00000001,42.543334,22.788513,0.821752,0.000000,"
    b"2024-03-21T07:00:00Z,-91.977540,14.515380,876.934814,0.000000000\n"
)
EXPECTED_LAST_ROW = (
    b"wbgt-row-00004096,20.215454,10.186829,3.763891,933.496093,"
    b"2024-09-22T13:00:00Z,11.997070,11.359619,973.431396,0.368603515\n"
)
EXPECTED_WORKLOAD_SHA256 = "6fdc5ba3383f5afd15406e32a35eeb52c32f4789ce201da0d5295f4c6859b7c1"


def test_splitmix64_known_answers_and_wraparound() -> None:
    random = SplitMix64(SEED)
    assert tuple(random.next_u64() for _ in range(4)) == EXPECTED_DRAWS

    wrapped = SplitMix64((1 << 64) - 1)
    assert 0 <= wrapped.next_u64() < 1 << 64


def test_random_bounds_and_permutation() -> None:
    random = SplitMix64(SEED)
    assert random.randbelow(1) == 0
    with pytest.raises(GenerationError):
        random.randbelow(0)
    with pytest.raises(GenerationError):
        random.randbelow((1 << 64) + 1)

    first = permutation(32, SplitMix64(SEED))
    second = permutation(32, SplitMix64(SEED))
    assert first == second
    assert sorted(first) == list(range(32))
    with pytest.raises(GenerationError):
        permutation(-1, SplitMix64(SEED))


def test_midpoint_stratification_uses_exact_integers() -> None:
    assert [midpoint_stratified(rank, 4, 0, 100) for rank in range(4)] == [12, 37, 62, 87]
    assert midpoint_stratified(0, 4, -100, 100) == -75
    with pytest.raises(GenerationError):
        midpoint_stratified(4, 4, 0, 100)
    with pytest.raises(GenerationError):
        midpoint_stratified(0, 0, 0, 100)
    with pytest.raises(GenerationError):
        midpoint_stratified(0, 1, 1, 1)


def test_generator_n_full_known_answer() -> None:
    records = generate_records()
    rows = tuple(record.row for record in records)
    workload = serialize_workload(rows)

    assert len(records) == ROW_COUNT
    assert Counter(record.daylight for record in records) == {
        True: DAYLIGHT_COUNT,
        False: NIGHT_COUNT,
    }
    assert Counter(record.base_date.isoformat() for record in records) == {
        "2024-03-20": 2_048,
        "2024-09-22": 2_048,
    }
    assert canonical_row_line(rows[0]) == EXPECTED_FIRST_ROW
    assert canonical_row_line(rows[-1]) == EXPECTED_LAST_ROW
    assert sha256(EXPECTED_FIRST_ROW).hexdigest() == (
        "4d80bdc8f66f3bc4c96c277a367213a13531bc6746229bd48d33a3df83f9a055"
    )
    assert sha256(EXPECTED_LAST_ROW).hexdigest() == (
        "c1c3af3e0cbe9b038088c5a574a68bee1f09e903ea561cefdad1f421af9d107e"
    )
    assert len(workload) == 501_941
    assert sha256(workload).hexdigest() == EXPECTED_WORKLOAD_SHA256

    assert all(row.dew_point_micro_c < row.air_temperature_micro_c for row in rows)
    assert all(row.wind_speed_micro_m_s >= 200_000 for row in rows)
    assert all(row.pressure_micro_hpa > 0 for row in rows)
    assert all(
        row.timestamp_utc.minute == row.timestamp_utc.second == row.timestamp_utc.microsecond == 0
        for row in rows
    )


def test_generator_n_custom_size_is_unique_valid_and_reproducible(tmp_path: Path) -> None:
    records = tuple(iter_records(10_000))
    rows = tuple(record.row for record in records)

    assert len({row.row_id for row in rows}) == 10_000
    assert rows == tuple(record.row for record in iter_records(10_000))
    assert 7_300 < sum(record.daylight for record in records) < 7_700
    assert all(row.dew_point_micro_c < row.air_temperature_micro_c for row in rows)
    assert all(row.wind_speed_micro_m_s >= 200_000 for row in rows)
    assert all(row.pressure_micro_hpa > 0 for row in rows)
    assert all(
        row.solar_radiation_micro_w_m2 > 0 and row.direct_fraction_nano > 0
        if record.daylight
        else row.solar_radiation_micro_w_m2 == row.direct_fraction_nano == 0
        for record, row in zip(records, rows, strict=True)
    )

    first = generate_bundle(tmp_path / "first", 10_000)
    second = generate_bundle(tmp_path / "second", 10_000)
    assert first.workload_sha256 == second.workload_sha256
    assert first.row_digests_sha256 == second.row_digests_sha256
    assert verify_bundle(tmp_path / "first") == first
    manifest = json.loads((tmp_path / "first" / "manifest.json").read_text())
    assert manifest["recipe"]["id"] == "generator-n-v3"
    assert manifest["recipe"]["rows"] == 10_000


@pytest.mark.parametrize("row_count", [0, -1, True, 1.5])
def test_generator_n_rejects_invalid_custom_size(row_count: int) -> None:
    with pytest.raises(GenerationError, match="positive integer"):
        tuple(iter_records(row_count))


def test_fixed_decimal_never_uses_floating_point_syntax() -> None:
    assert fixed_decimal(0, 1_000_000, 6) == "0.000000"
    assert fixed_decimal(-1, 1_000_000, 6) == "-0.000001"
    assert fixed_decimal(1_050_000_000, 1_000_000, 6) == "1050.000000"
    with pytest.raises(GenerationError):
        fixed_decimal(1, 100, 6)
