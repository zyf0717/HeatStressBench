# SPDX-License-Identifier: Apache-2.0
# HeatStress.jl scientific policy for every profile and purpose. Native workloads
# supply diffuse radiation and adjust 10 m wind; canonical workloads use clearness
# partitioning and unadjusted 2 m wind. Keep these settings visibly distinct.
using Dates
using HeatStress
const TARGET_ID = "heatstress-jl"
const TARGET_VERSION = string(Base.pkgversion(HeatStress))
const DIAGNOSTIC_HEADER = "cycle_ordinal,row_id,row_ordinal,input_status,irradiance_closure_mismatch,globe_reason,natural_wet_bulb_reason,globe_value_c,natural_wet_bulb_value_c,wbgt_value_c,supplied_wind_speed_m_s,measurement_height_m,reference_height_m,wind_speed_at_reference_height_m_s,effective_wind_speed_m_s,stability_class,power_law_exponent,stability_class_supplied,height_adjusted,minimum_wind_floor_applied"

function normalized_status(result, ordinal)
    value = result.wbgt_c[ordinal]
    globe = result.globe_temperature_c[ordinal]
    wet = result.natural_wet_bulb_c[ordinal]
    (ismissing(value) || ismissing(globe) || ismissing(wet)) && return "non-convergent"
    (!isfinite(value) || !isfinite(globe) || !isfinite(wet)) && return "non-finite"
    return "ok"
end

status(value) = ismissing(value) ? "non-convergent" : !isfinite(value) ? "non-finite" : "ok"
saturation_vapour_pressure_hpa(temperature_c) =
    6.108 * exp(17.27 * temperature_c / (temperature_c + 237.3))

function prepare(input_path, config_text, purpose)
    native_use = occursin("\"mode\":\"native-use\"", config_text)
    urban = occursin("\"wind_terrain\":{\"kind\":\"scalar\",\"value\":\"urban\"}", config_text)
    rural = occursin("\"wind_terrain\":{\"kind\":\"scalar\",\"value\":\"rural\"}", config_text)
    automatic_terrain = occursin("\"wind_terrain\":{\"kind\":\"column\",\"value\":\"urban\"}", config_text)
    Int(urban) + Int(rural) + Int(automatic_terrain) == 1 || fail("terrain control differs")
    if automatic_terrain && !occursin("\"configuration_id\":\"hsb-resolved-wbgt-era5-", config_text)
        fail("automatic terrain requires ERA5")
    end
    # Generated performance historically ignores diagnostic requests.
    diagnostics_setting = get(ENV, "HSB_DIAGNOSTICS", "0")
    if native_use || purpose != "performance"
        diagnostics_setting in ("0", "1") || fail("diagnostics setting is invalid")
    end
    diagnostics_enabled = (native_use || purpose != "performance") && diagnostics_setting == "1"
    component_evidence = purpose == "decomposition"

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
    if purpose == "performance"
        performance_header = native_use ? [expected[1:10]; "diffuse_horizontal_w_m2"; automatic_terrain ? ["urban"] : String[]] : expected
        header == performance_header || fail("input header differs")
        row_ids = getindex.(rows, 1)
        length(unique(row_ids)) == length(row_ids) || fail("duplicate row ID")
        if !native_use
            all(endswith(value, ":00:00Z") for value in getindex.(rows, 6)) || fail("timestamp is not on an exact UTC hour")
            decomposition = occursin("\"schema_id\":\"hsb-wbgt-decomposition-sweep-v2\"", config_text)
            decomposition || all(==(1010.0), parse.(Float64, getindex.(rows, 9))) || fail("pressure differs from common configuration")
            all(==(0.8), parse.(Float64, getindex.(rows, 10))) || fail("serialized direct fraction differs from projection identity")
        end
    end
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

    evidence = nothing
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
        evidence = (; relative_humidity, air_vapour_pressure, cosine_zenith, effective_solar,
                      effective_direct, effective_wind, pressure, atmospheric_emissivity)
    end

    config = LiljegrenConfig(
        solver=SolverConfig(root_tolerance_k=1e-6, residual_tolerance_k=1e-4),
        dew_point_tolerance_c=1e-4,
        surface_albedo=native_use ? 0.45 : 0.4,
        globe_diameter_m=native_use ? 0.0508 : 0.05,
        minimum_wind_speed_m_s=native_use ? 0.13 : 0.1,
    )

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

    return (; row_ids, air, dew, wind, times, longitude, latitude, options,
              native_use, purpose, terrain, diagnostics_enabled, evidence)
end

function calculate(workload)
    w = workload
    return w.diagnostics_enabled ?
        diagnose_liljegren_batch(w.air, w.dew, w.wind, w.times, w.longitude, w.latitude; w.options...) :
        liljegren_wbgt_batch(w.air, w.dew, w.wind, w.times, w.longitude, w.latitude; w.options...)
end

function result_row(workload, execution, ordinal)
    result = workload.diagnostics_enabled ? execution.result : execution
    wbgt, globe, wet = result.wbgt_c[ordinal], result.globe_temperature_c[ordinal], result.natural_wet_bulb_c[ordinal]
    # Native performance historically requires all three outputs to be available.
    wbgt_status = workload.purpose == "performance" && workload.native_use ?
        normalized_status(result, ordinal) : status(wbgt)
    return wbgt, globe, wet, (wbgt_status, status(globe), status(wet))
end

function evidence_row(workload, wet, wet_status, ordinal)
    e = workload.evidence
    return (e.relative_humidity[ordinal], e.air_vapour_pressure[ordinal], e.cosine_zenith[ordinal],
            e.effective_solar[ordinal], e.effective_direct[ordinal], e.effective_wind[ordinal],
            e.pressure[ordinal], e.atmospheric_emissivity[ordinal],
            wet_status == "ok" ? saturation_vapour_pressure_hpa(wet) : "")
end

function diagnostic_row(execution, wbgt, ordinal)
    wind_diagnostic = execution.wind_height
    return (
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
end

function metadata(workload)
    extra = workload.native_use ? string(
        "\"wind_height_policy\":\"", lowercase(string(nameof(typeof(workload.terrain)))),
        "-liljegren-stability-power-law-10m-to-2m-v1\"") : string("\"runtime\":\"Julia ", VERSION, "\"")
    return string("\"target_version\":\"", TARGET_VERSION, "\",", extra)
end
