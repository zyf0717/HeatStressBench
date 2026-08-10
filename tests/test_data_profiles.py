from decimal import Decimal

from heatstressbench.app.data.era5 import derived_relative_humidity, normalize_radiation
from heatstressbench.app.data.nasa_power.source import _normalized_radiation_partition


def test_nasa_power_radiation_normalization_regression() -> None:
    assert _normalized_radiation_partition(Decimal("800"), Decimal("200")) == (
        Decimal("600"),
        Decimal("200"),
        Decimal("0.75"),
    )


def test_era5_normalization_regression() -> None:
    assert round(derived_relative_humidity(30.0, 20.0), 6) == 55.044296
    result = normalize_radiation(1000.0, 750.0)
    assert result.ghi_w_m2 == 1000.0
    assert result.direct_fraction == 0.75
