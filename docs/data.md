# Data

## Providers and presets

Providers describe source kinds: `generated`, `csv`, `nasa-power`, `era5`, and
the deferred `netcdf` interface. Presets fill provider parameters for fixed,
reproducible datasets. Use `hsb datasets` to list them.

NASA POWER and ERA5 acquisition remains bounded to the packaged initial presets.
Generated, copied local CSV, NASA POWER, and pilot ERA5 executable datasets are
bundled into the run. Global ERA5 uses a lightweight descriptor whose source is
identified by the request and ordered artifact SHA-256 digests; absolute source
paths are never part of the descriptor.

Automatic global ERA5 acquisitions are retained at
`.hsb/acquired/era5-global-2025`. After moving an acquisition, pass
`--dataset-source PATH` to `hsb run RUN/run-manifest.json` or `hsb resume RUN`.
The supplied acquisition is fully verified against the recorded content ID;
its storage path is not part of that identity.
Standalone descriptor verification likewise requires
`hsb data verify era5-global-2025 DESCRIPTOR --source ACQUISITION`.

## Canonical WBGT CSV

Without a mapping file, CSV requires exactly these headers:

```text
row_id
air_temperature_c
dew_point_c
wind_speed_m_s
solar_radiation_w_m2
timestamp_utc
longitude_deg_east
latitude_deg_north
pressure_hpa
direct_fraction
```

Header order may differ. Missing, duplicate, and unknown headers fail. Structural
row corruption fails. Scientific/domain-invalid rows are explicitly written to
`dataset/rejections.csv`; values are never silently coerced. A dataset with no
executable rows fails before target preparation.

An optional JSON mapping may bind source columns or supported constants and
declare supported source units. Every canonical field must be bound exactly once.
Ignored source columns are recorded. There is no fuzzy column inference.

Local source CSV and mapping bytes are copied into the run bundle and digested.

## NetCDF

Schema version 1 defines the future provider contract and canonical variable and
dimension expectations. Selecting `provider: netcdf` currently fails validation
with an explicit unsupported diagnostic; there is no partial interpretation.
