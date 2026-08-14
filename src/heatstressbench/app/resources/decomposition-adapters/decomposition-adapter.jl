# SPDX-License-Identifier: Apache-2.0
# Packaged in-target Julia decomposition adapter.

using Dates
using HeatStress

fail(message) = (println(stderr, "decomposition-adapter-error: ", message); exit(2))
length(ARGS) == 3 || fail("expected INPUT OUTPUT CYCLES")
input_path, output_path, cycles_text = ARGS
cycles = tryparse(Int, cycles_text)
cycles !== nothing && cycles > 0 || fail("cycles must be a positive integer")

expected = [
    "row_id", "air_temperature_c", "dew_point_c", "wind_speed_m_s",
    "solar_radiation_w_m2", "timestamp_utc", "longitude_deg_east",
    "latitude_deg_north", "pressure_hpa", "direct_fraction",
]
lines = readlines(input_path)
!isempty(lines) && split(lines[1], ",") == expected || fail("input differs")
rows = [split(line, ",") for line in lines[2:end]]
!isempty(rows) && all(length(row) == 10 for row in rows) || fail("input differs")
row_ids = getindex.(rows, 1)
parse_column(index) = parse.(Float64, getindex.(rows, index))
air = parse_column(2)
dew = parse_column(3)
wind = parse_column(4)
ghi = parse_column(5)
times = [DateTime(chop(value; tail=1)) for value in getindex.(rows, 6)]
longitude = parse_column(7)
latitude = parse_column(8)
pressure = parse_column(9)

saturation_vapour_pressure_hpa(temperature_c) =
    6.108 * exp(17.27 * temperature_c / (temperature_c + 237.3))
air_vapour_pressure = saturation_vapour_pressure_hpa.(dew)
relative_humidity =
    100 .* air_vapour_pressure ./ saturation_vapour_pressure_hpa.(air)
zenith = deg2rad.(solar_zenith_batch(times, longitude, latitude))
cosine_zenith = cos.(zenith)
effective_solar = copy(ghi)
effective_direct = similar(ghi)
for ordinal in eachindex(ghi)
    if zenith[ordinal] >= π / 2
        effective_solar[ordinal] = 0.0
        effective_direct[ordinal] = 0.0
        continue
    end
    day_angle = 2π * dayofyear(times[ordinal]) / 365
    toa = 1367.0 * (1.0 + 0.033 * cos(day_angle)) * max(0.0, cosine_zenith[ordinal])
    clearness = toa > 0 ? min(effective_solar[ordinal] / toa, 0.85) : 0.0
    effective_direct[ordinal] = clearness > 0 ?
        clamp(exp(3.0 - 1.34 * clearness - 1.65 / clearness), 0.0, 0.9) : 0.0
end
effective_wind = max.(wind, 0.1)
atmospheric_emissivity = 0.575 .* air_vapour_pressure .^ (1 / 7)

config = LiljegrenConfig(
    solver=SolverConfig(root_tolerance_k=1e-6, residual_tolerance_k=1e-4),
    dew_point_tolerance_c=1e-4,
    surface_albedo=0.4,
    globe_diameter_m=0.05,
    minimum_wind_speed_m_s=0.1,
)

status(value) = ismissing(value) ? "non-convergent" :
    !isfinite(value) ? "non-finite" : "ok"
field(value, state) = state == "ok" ? repr(value) : ""

open(output_path, "w") do stream
    println(
        stream,
        "cycle_ordinal,row_id,row_ordinal,globe_status,globe_value_c,",
        "natural_wet_bulb_status,natural_wet_bulb_value_c,wbgt_status,wbgt_value_c",
        ",relative_humidity_percent,air_vapour_pressure_hpa,cosine_solar_zenith,",
        "effective_solar_radiation_w_m2,effective_direct_fraction,",
        "effective_wind_speed_m_s,effective_pressure_hpa,atmospheric_emissivity,",
        "wet_bulb_saturation_vapour_pressure_hpa",
    )
    for cycle in 1:cycles
        result = liljegren_wbgt_batch(
            air, dew, wind, times, longitude, latitude;
            ghi_w_m2=ghi,
            pressure_hpa=pressure,
            partition=LiljegrenClearnessFraction(),
            wind_height_m=2.0,
            wind_height_policy=NoWindHeightAdjustment(),
            config=config,
            threaded=false,
        )
        for ordinal in eachindex(row_ids)
            globe = result.globe_temperature_c[ordinal]
            wet = result.natural_wet_bulb_c[ordinal]
            wbgt = result.wbgt_c[ordinal]
            globe_status = status(globe)
            wet_status = status(wet)
            wbgt_status = status(wbgt)
            println(
                stream,
                join(
                    (
                        cycle, row_ids[ordinal], ordinal,
                        globe_status, field(globe, globe_status),
                        wet_status, field(wet, wet_status),
                        wbgt_status, field(wbgt, wbgt_status),
                        relative_humidity[ordinal],
                        air_vapour_pressure[ordinal],
                        cosine_zenith[ordinal],
                        effective_solar[ordinal],
                        effective_direct[ordinal],
                        effective_wind[ordinal],
                        pressure[ordinal],
                        atmospheric_emissivity[ordinal],
                        wet_status == "ok" ? saturation_vapour_pressure_hpa(wet) : "",
                    ),
                    ",",
                ),
            )
        end
    end
end
