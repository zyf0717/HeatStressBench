# SPDX-License-Identifier: Apache-2.0
# Packaged in-target Julia decomposition adapter.

using Dates
using HeatStress
include(joinpath(@__DIR__, "realistic_status.jl"))

fail(message) = (println(stderr, "decomposition-adapter-error: ", message); exit(2))
length(ARGS) == 4 || fail("expected INPUT OUTPUT CYCLES CONFIG")
input_path, output_path, cycles_text, config_path = ARGS
cycles = tryparse(Int, cycles_text)
cycles !== nothing && cycles > 0 || fail("cycles must be a positive integer")
config_text = read(config_path, String)
native_use = occursin("\"mode\":\"native-use\"", config_text)
urban = occursin("\"wind_terrain\":{\"kind\":\"scalar\",\"value\":\"urban\"}", config_text)
rural = occursin("\"wind_terrain\":{\"kind\":\"scalar\",\"value\":\"rural\"}", config_text)
automatic_terrain = occursin("\"wind_terrain\":{\"kind\":\"column\",\"value\":\"urban\"}", config_text)
Int(urban) + Int(rural) + Int(automatic_terrain) == 1 || fail("terrain control differs")
if automatic_terrain && !occursin("\"configuration_id\":\"hsb-resolved-wbgt-era5-", config_text)
    fail("automatic terrain requires ERA5")
end
diagnostics_setting = get(ENV, "HSB_DIAGNOSTICS", "0")
diagnostics_setting in ("0", "1") || fail("diagnostics setting is invalid")
diagnostics_enabled = diagnostics_setting == "1"
component_evidence_setting = get(ENV, "HSB_COMPONENT_EVIDENCE", "1")
component_evidence_setting in ("0", "1") || fail("component evidence setting is invalid")
component_evidence = component_evidence_setting == "1"
result_layout = get(ENV, "HSB_RESULT_LAYOUT", "")
result_layout in ("comparison", "evidence") || fail("result layout is invalid")
(result_layout == "evidence") == component_evidence || fail("result layout and evidence setting differ")

expected = [
    "row_id", "air_temperature_c", "dew_point_c", "wind_speed_m_s",
    "solar_radiation_w_m2", "timestamp_utc", "longitude_deg_east",
    "latitude_deg_north", "pressure_hpa", "direct_fraction",
]
automatic_terrain && push!(expected, "urban")
lines = readlines(input_path)
header = isempty(lines) ? String[] : split(lines[1], ",")
all(name in header for name in expected) || fail("input differs")
rows = [split(line, ",") for line in lines[2:end]]
!isempty(rows) && all(length(row) == length(header) for row in rows) || fail("input differs")
column_index(name) = findfirst(==(name), header)
text_column(name) = getindex.(rows, column_index(name))
parse_column(name) = parse.(Float64, text_column(name))
terrain = if automatic_terrain
    flags = text_column("urban")
    all(flag in ("0", "1") for flag in flags) || fail("urban flag differs")
    [flag == "1" ? Urban() : Rural() for flag in flags]
else
    urban ? Urban() : Rural()
end
row_ids = text_column("row_id")
air = parse_column("air_temperature_c")
dew = parse_column("dew_point_c")
wind = parse_column("wind_speed_m_s")
ghi = parse_column("solar_radiation_w_m2")
times = [DateTime(chop(value; tail=1)) for value in text_column("timestamp_utc")]
longitude = parse_column("longitude_deg_east")
latitude = parse_column("latitude_deg_north")
pressure = parse_column("pressure_hpa")
dhi = "diffuse_horizontal_w_m2" in header ? parse_column("diffuse_horizontal_w_m2") : nothing

saturation_vapour_pressure_hpa(temperature_c) =
    6.108 * exp(17.27 * temperature_c / (temperature_c + 237.3))
if component_evidence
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
end

config = LiljegrenConfig(
    solver=SolverConfig(root_tolerance_k=1e-6, residual_tolerance_k=1e-4),
    dew_point_tolerance_c=1e-4,
    surface_albedo=native_use ? 0.45 : 0.4,
    globe_diameter_m=native_use ? 0.0508 : 0.05,
    minimum_wind_speed_m_s=native_use ? 0.13 : 0.1,
)

status(value) = ismissing(value) ? "non-convergent" :
    !isfinite(value) ? "non-finite" : "ok"
field(value, state) = state == "ok" ? repr(value) : ""
cell(value) = (ismissing(value) || isnothing(value)) ? "" :
    value isa AbstractFloat ? repr(value) : string(value)

options = if native_use
    dhi === nothing && fail("native diffuse radiation is unavailable")
    (;
        ghi_w_m2=ghi,
        dhi_w_m2=dhi,
        pressure_hpa=pressure,
        wind_height_m=10.0,
        wind_height_policy=LiljegrenStabilityPowerLaw(),
        terrain=terrain,
        vertical_temperature_difference_c=-1.0,
        config=config,
        threaded=false,
    )
else
    (;
        ghi_w_m2=ghi,
        pressure_hpa=pressure,
        partition=LiljegrenClearnessFraction(),
        wind_height_m=2.0,
        wind_height_policy=NoWindHeightAdjustment(),
        terrain=terrain,
        config=config,
        threaded=false,
    )
end

diagnostics_path = joinpath(dirname(output_path), "diagnostics.csv")
diagnostic_stream = diagnostics_enabled ? open(diagnostics_path, "w") : nothing
try
    open(output_path, "w") do stream
        println(
            stream,
            "cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c,",
            "tg_status,tg_c,tnwb_status,tnwb_c",
            component_evidence ?
                ",relative_humidity_percent,air_vapour_pressure_hpa,cosine_solar_zenith," *
                "effective_solar_radiation_w_m2,effective_direct_fraction," *
                "effective_wind_speed_m_s,effective_pressure_hpa,atmospheric_emissivity," *
                "wet_bulb_saturation_vapour_pressure_hpa" : "",
        )
        diagnostics_enabled && write(
            diagnostic_stream,
            "cycle_ordinal,row_id,row_ordinal,input_status,irradiance_closure_mismatch,globe_reason,natural_wet_bulb_reason,globe_value_c,natural_wet_bulb_value_c,wbgt_value_c,supplied_wind_speed_m_s,measurement_height_m,reference_height_m,wind_speed_at_reference_height_m_s,effective_wind_speed_m_s,stability_class,power_law_exponent,stability_class_supplied,height_adjusted,minimum_wind_floor_applied\n",
        )
        for cycle in 1:cycles
            execution = diagnostics_enabled ?
                diagnose_liljegren_batch(
                    air, dew, wind, times, longitude, latitude; options...
                ) :
                liljegren_wbgt_batch(
                    air, dew, wind, times, longitude, latitude; options...
                )
            result = diagnostics_enabled ? execution.result : execution
            for ordinal in eachindex(row_ids)
                globe = result.globe_temperature_c[ordinal]
                wet = result.natural_wet_bulb_c[ordinal]
                wbgt = result.wbgt_c[ordinal]
                globe_status = status(globe)
                wet_status = status(wet)
                wbgt_status = status(wbgt)
                component_values = Any[
                    cycle, row_ids[ordinal], ordinal,
                    wbgt_status, field(wbgt, wbgt_status),
                    globe_status, field(globe, globe_status),
                    wet_status, field(wet, wet_status),
                ]
                if component_evidence
                    append!(
                        component_values,
                        (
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
                    )
                end
                println(stream, join(component_values, ","))
                diagnostics_enabled || continue
                wind_diagnostic = execution.wind_height
                diagnostic_values = (
                    execution.input_status[ordinal],
                    execution.irradiance.closure_mismatch[ordinal],
                    execution.globe.reason[ordinal],
                    execution.natural_wet_bulb.reason[ordinal],
                    execution.globe.value_c[ordinal],
                    execution.natural_wet_bulb.value_c[ordinal],
                    wbgt,
                    wind_diagnostic.supplied_wind_speed_m_s[ordinal],
                    wind_diagnostic.measurement_height_m[ordinal],
                    wind_diagnostic.reference_height_m[ordinal],
                    wind_diagnostic.wind_speed_at_reference_height_m_s[ordinal],
                    wind_diagnostic.effective_wind_speed_m_s[ordinal],
                    wind_diagnostic.stability_class[ordinal],
                    wind_diagnostic.power_law_exponent[ordinal],
                    wind_diagnostic.stability_class_supplied[ordinal],
                    wind_diagnostic.height_adjusted[ordinal],
                    wind_diagnostic.minimum_wind_floor_applied[ordinal],
                )
                println(
                    diagnostic_stream,
                    cycle, ",", row_ids[ordinal], ",", ordinal, ",",
                    join(cell.(diagnostic_values), ","),
                )
            end
        end
    end
finally
    diagnostics_enabled && close(diagnostic_stream)
end
