"""Integer-only implementation of Generator N."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from heatstressbench.errors import GenerationError

SCHEMA_ID = "hsb-wbgt-input-v1"
RECIPE_ID = "generator-n-v2"
SCALABLE_RECIPE_ID = "generator-n-v3"
SEED = 0x4853425F57424754
ROW_COUNT = 4_096
DAYLIGHT_COUNT = 3_072
NIGHT_COUNT = 1_024
UINT64_MODULUS = 1 << 64
UINT64_MASK = UINT64_MODULUS - 1


@dataclass(frozen=True, slots=True)
class WorkloadRow:
    """One canonical WBGT workload row using authoritative integer scales."""

    row_id: str
    air_temperature_micro_c: int
    dew_point_micro_c: int
    wind_speed_micro_m_s: int
    solar_radiation_micro_w_m2: int
    timestamp_utc: datetime
    longitude_micro_deg_east: int
    latitude_micro_deg_north: int
    pressure_micro_hpa: int
    direct_fraction_nano: int


@dataclass(frozen=True, slots=True)
class GeneratedRecord:
    """A row plus non-serialized generation facts used for invariant checks."""

    row: WorkloadRow
    daylight: bool
    base_date: date


class SplitMix64:
    """SplitMix64 with explicit unsigned 64-bit wraparound."""

    __slots__ = ("state",)

    def __init__(self, seed: int) -> None:
        if not 0 <= seed < UINT64_MODULUS:
            raise GenerationError("SplitMix64 seed must be an unsigned 64-bit integer")
        self.state = seed

    def next_u64(self) -> int:
        self.state = (self.state + 0x9E3779B97F4A7C15) & UINT64_MASK
        value = self.state
        value = ((value ^ (value >> 30)) * 0xBF58476D1CE4E5B9) & UINT64_MASK
        value = ((value ^ (value >> 27)) * 0x94D049BB133111EB) & UINT64_MASK
        return (value ^ (value >> 31)) & UINT64_MASK

    def randbelow(self, upper_bound: int) -> int:
        if not 1 <= upper_bound <= UINT64_MODULUS:
            raise GenerationError("randbelow upper bound must be in [1, 2^64]")
        limit = (UINT64_MODULUS // upper_bound) * upper_bound
        while True:
            value = self.next_u64()
            if value < limit:
                return value % upper_bound


def permutation(size: int, random: SplitMix64) -> list[int]:
    """Return the recipe's descending Fisher-Yates permutation."""

    if size < 0:
        raise GenerationError("permutation size must be non-negative")
    values = list(range(size))
    for index in range(size - 1, 0, -1):
        swap_index = random.randbelow(index + 1)
        values[index], values[swap_index] = values[swap_index], values[index]
    return values


def midpoint_stratified(rank: int, population: int, lower: int, upper: int) -> int:
    """Select the integer midpoint of one Latin-hypercube stratum."""

    if population <= 0:
        raise GenerationError("stratified population must be positive")
    if not 0 <= rank < population:
        raise GenerationError("stratified rank is outside its population")
    if lower >= upper:
        raise GenerationError("stratified lower bound must be less than upper bound")
    return lower + ((2 * rank + 1) * (upper - lower)) // (2 * population)


def _longitude_offset_seconds(longitude_microdegrees: int) -> int:
    numerator = longitude_microdegrees * 240
    sign = -1 if numerator < 0 else 1 if numerator > 0 else 0
    return sign * ((abs(numerator) + 500_000) // 1_000_000)


def _nearest_utc_hour(
    base_date: date, local_solar_second: int, longitude_microdegrees: int
) -> datetime:
    utc_second = local_solar_second - _longitude_offset_seconds(longitude_microdegrees)
    utc_hour = (utc_second + 1_800) // 3_600
    return datetime.combine(base_date, time.min, tzinfo=UTC) + timedelta(hours=utc_hour)


def _permutations(random: SplitMix64) -> dict[str, list[int]]:
    specifications = (
        ("phase", ROW_COUNT),
        ("date", ROW_COUNT),
        ("air_temperature", ROW_COUNT),
        ("dew_point_depression", ROW_COUNT),
        ("wind_speed", ROW_COUNT),
        ("longitude", ROW_COUNT),
        ("latitude", ROW_COUNT),
        ("pressure", ROW_COUNT),
        ("day_local_solar_second", DAYLIGHT_COUNT),
        ("day_solar_radiation", DAYLIGHT_COUNT),
        ("day_direct_fraction", DAYLIGHT_COUNT),
        ("night_local_solar_second", NIGHT_COUNT),
    )
    return {name: permutation(size, random) for name, size in specifications}


def _generate_canonical_records() -> tuple[GeneratedRecord, ...]:
    """Generate the fixed v2 known-answer workload."""

    ranks = _permutations(SplitMix64(SEED))
    records: list[GeneratedRecord] = []
    daylight_ordinal = 0
    night_ordinal = 0

    for index in range(ROW_COUNT):
        air = midpoint_stratified(
            ranks["air_temperature"][index], ROW_COUNT, 10_000_000, 45_000_000
        )
        depression = midpoint_stratified(
            ranks["dew_point_depression"][index], ROW_COUNT, 500_000, 20_000_000
        )
        wind = midpoint_stratified(ranks["wind_speed"][index], ROW_COUNT, 200_000, 8_000_000)
        longitude = midpoint_stratified(
            ranks["longitude"][index], ROW_COUNT, -180_000_000, 180_000_000
        )
        latitude = midpoint_stratified(ranks["latitude"][index], ROW_COUNT, -23_000_000, 23_000_000)
        pressure = midpoint_stratified(
            ranks["pressure"][index], ROW_COUNT, 800_000_000, 1_050_000_000
        )

        base_date = (
            date(2024, 3, 20) if ranks["date"][index] < ROW_COUNT // 2 else date(2024, 9, 22)
        )
        daylight = ranks["phase"][index] < DAYLIGHT_COUNT
        if daylight:
            local_solar_second = midpoint_stratified(
                ranks["day_local_solar_second"][daylight_ordinal],
                DAYLIGHT_COUNT,
                36_000,
                50_400,
            )
            radiation = midpoint_stratified(
                ranks["day_solar_radiation"][daylight_ordinal],
                DAYLIGHT_COUNT,
                100_000_000,
                1_100_000_000,
            )
            direct_fraction = midpoint_stratified(
                ranks["day_direct_fraction"][daylight_ordinal],
                DAYLIGHT_COUNT,
                50_000_000,
                950_000_000,
            )
            daylight_ordinal += 1
        else:
            local_solar_second = midpoint_stratified(
                ranks["night_local_solar_second"][night_ordinal],
                NIGHT_COUNT,
                79_200,
                93_600,
            )
            radiation = 0
            direct_fraction = 0
            night_ordinal += 1

        timestamp = _nearest_utc_hour(base_date, local_solar_second, longitude)
        row = WorkloadRow(
            row_id=f"wbgt-row-{index + 1:08d}",
            air_temperature_micro_c=air,
            dew_point_micro_c=air - depression,
            wind_speed_micro_m_s=wind,
            solar_radiation_micro_w_m2=radiation,
            timestamp_utc=timestamp,
            longitude_micro_deg_east=longitude,
            latitude_micro_deg_north=latitude,
            pressure_micro_hpa=pressure,
            direct_fraction_nano=direct_fraction,
        )
        records.append(GeneratedRecord(row=row, daylight=daylight, base_date=base_date))

    if daylight_ordinal != DAYLIGHT_COUNT or night_ordinal != NIGHT_COUNT:
        raise GenerationError("phase allocation did not consume every phase-specific rank")
    return tuple(records)


def _sample(random: SplitMix64, lower: int, upper: int) -> int:
    if lower >= upper:
        raise GenerationError("sample lower bound must be less than upper bound")
    return lower + random.randbelow(upper - lower)


def _scalable_record(index: int) -> GeneratedRecord:
    """Generate one independently seeded v3 record in constant memory."""

    seed = SplitMix64(SEED ^ index).next_u64()
    random = SplitMix64(seed)
    air = _sample(random, 10_000_000, 45_000_000)
    depression = _sample(random, 500_000, 20_000_000)
    daylight = random.randbelow(4) < 3
    base_date = date(2024, 3, 20) if random.randbelow(2) == 0 else date(2024, 9, 22)
    longitude = _sample(random, -180_000_000, 180_000_000)
    if daylight:
        local_solar_second = _sample(random, 36_000, 50_400)
        radiation = _sample(random, 100_000_000, 1_100_000_000)
        direct_fraction = _sample(random, 50_000_000, 950_000_000)
    else:
        local_solar_second = _sample(random, 79_200, 93_600)
        radiation = 0
        direct_fraction = 0

    row = WorkloadRow(
        row_id=f"wbgt-row-{index:08d}",
        air_temperature_micro_c=air,
        dew_point_micro_c=air - depression,
        wind_speed_micro_m_s=_sample(random, 200_000, 8_000_000),
        solar_radiation_micro_w_m2=radiation,
        timestamp_utc=_nearest_utc_hour(base_date, local_solar_second, longitude),
        longitude_micro_deg_east=longitude,
        latitude_micro_deg_north=_sample(random, -23_000_000, 23_000_000),
        pressure_micro_hpa=_sample(random, 800_000_000, 1_050_000_000),
        direct_fraction_nano=direct_fraction,
    )
    return GeneratedRecord(row=row, daylight=daylight, base_date=base_date)


def iter_records(row_count: int = ROW_COUNT) -> Iterator[GeneratedRecord]:
    """Iterate deterministic records without retaining a custom-size workload."""

    if isinstance(row_count, bool) or not isinstance(row_count, int) or row_count < 1:
        raise GenerationError("Generator N row count must be a positive integer")
    if row_count == ROW_COUNT:
        yield from _generate_canonical_records()
        return
    for index in range(1, row_count + 1):
        yield _scalable_record(index)


def generate_records(row_count: int = ROW_COUNT) -> tuple[GeneratedRecord, ...]:
    """Generate rows and internal phase/date facts in canonical order."""

    return tuple(iter_records(row_count))


def generate_rows(row_count: int = ROW_COUNT) -> tuple[WorkloadRow, ...]:
    """Generate the canonical public workload rows."""

    return tuple(record.row for record in iter_records(row_count))
