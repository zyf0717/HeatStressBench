# SPDX-License-Identifier: Apache-2.0

using Dates
using HeatStress
using SHA

const TARGET_VERSION = string(Base.pkgversion(HeatStress))
include(joinpath(@__DIR__, "realistic_status.jl"))

const EXPECTED_HEADER = [
    "row_id", "air_temperature_c", "dew_point_c", "wind_speed_m_s",
    "solar_radiation_w_m2", "timestamp_utc", "longitude_deg_east",
    "latitude_deg_north", "pressure_hpa", "direct_fraction",
    "diffuse_horizontal_w_m2",
]

function fail(message)
    println(stderr, "adapter-error: ", message)
    exit(2)
end

function wind_terrain(config_text)
    occursin("\"wind_terrain\":{\"kind\":\"column\",\"value\":\"urban\"}", config_text) && return nothing
    urban = occursin("\"wind_terrain\":{\"kind\":\"scalar\",\"value\":\"urban\"}", config_text)
    rural = occursin("\"wind_terrain\":{\"kind\":\"scalar\",\"value\":\"rural\"}", config_text)
    urban == rural && fail("terrain control differs")
    return urban ? Urban() : Rural()
end

function cell(value)
    (ismissing(value) || isnothing(value)) && return ""
    return value isa AbstractFloat ? repr(value) : string(value)
end

length(ARGS) == 4 || fail("expected INPUT OUTPUT_DIR CYCLES RUN_CONFIG")
input_path, output_dir, cycles_text, config_path = ARGS
cycles = tryparse(Int, cycles_text)
cycles !== nothing && cycles > 0 || fail("cycles must be a positive integer")
isdir(output_dir) || fail("output directory does not exist")
image_id = get(ENV, "HSB_IMAGE_ID", "")
occursin(r"^sha256:[0-9a-f]{64}$", image_id) || fail("image identity differs")
config_content = read(config_path)
config_digest = bytes2hex(sha256(config_content))
config_text = String(config_content)
occursin("\"format_version\":3", config_text) || fail("run configuration is malformed")
occursin("\"operation_id\":\"liljegren-outdoor-wbgt-v1\"", config_text) ||
    fail("run configuration operation differs")
occursin("\"target_id\":\"heatstress-jl\"", config_text) ||
    fail("run configuration does not support heatstress-jl")
diagnostics_setting = get(ENV, "HSB_DIAGNOSTICS", "0")
diagnostics_setting in ("0", "1") || fail("diagnostics setting is invalid")
diagnostics_enabled = diagnostics_setting == "1"
terrain = wind_terrain(config_text)
automatic_terrain = isnothing(terrain)

lines = readlines(input_path)
expected_header = automatic_terrain ? [EXPECTED_HEADER; "urban"] : EXPECTED_HEADER
!isempty(lines) && split(lines[1], ",") == expected_header || fail("input header differs")
rows = [split(line, ",") for line in lines[2:end]]
!isempty(rows) && all(length(row) == length(expected_header) for row in rows) || fail("input rows differ")
if automatic_terrain
    flags = getindex.(rows, 12)
    all(flag -> flag in ("0", "1"), flags) || fail("urban flag differs")
    terrain = [flag == "1" ? Urban() : Rural() for flag in flags]
end
row_ids = getindex.(rows, 1)
length(unique(row_ids)) == length(row_ids) || fail("row identities differ")
column(index) = parse.(Float64, getindex.(rows, index))
air, dew, wind, ghi = column(2), column(3), column(4), column(5)
times = [DateTime(chop(value; tail=1)) for value in getindex.(rows, 6)]
longitude, latitude, pressure, dhi = column(7), column(8), column(9), column(11)
solver_config = SolverConfig(
    root_tolerance_k=1e-6,
    residual_tolerance_k=1e-4,
)
liljegren_config = LiljegrenConfig(
    solver=solver_config,
    dew_point_tolerance_c=1e-4,
    surface_albedo=0.45,
    globe_diameter_m=0.0508,
    minimum_wind_speed_m_s=0.13,
)

results_path = joinpath(output_dir, "results.csv")
diagnostics_path = joinpath(output_dir, "diagnostics.csv")
diagnostic_stream = diagnostics_enabled ? open(diagnostics_path, "w") : nothing
options = (;
    ghi_w_m2=ghi,
    dhi_w_m2=dhi,
    pressure_hpa=pressure,
    wind_height_m=10.0,
    wind_height_policy=LiljegrenStabilityPowerLaw(),
    terrain=terrain,
    vertical_temperature_difference_c=-1.0,
    config=liljegren_config,
    threaded=false,
)
compute_duration_ns = Ref{Int}(0)
try
    open(results_path, "w") do stream
        write(stream, "cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c\n")
        diagnostics_enabled && write(
            diagnostic_stream,
            "cycle_ordinal,row_id,row_ordinal,input_status,irradiance_closure_mismatch,globe_reason,natural_wet_bulb_reason,globe_value_c,natural_wet_bulb_value_c,wbgt_value_c,supplied_wind_speed_m_s,measurement_height_m,reference_height_m,wind_speed_at_reference_height_m_s,effective_wind_speed_m_s,stability_class,power_law_exponent,stability_class_supplied,height_adjusted,minimum_wind_floor_applied\n",
        )
        for cycle in 1:cycles
            compute_started_ns = time_ns()
            execution = diagnostics_enabled ?
                diagnose_liljegren_batch(air, dew, wind, times, longitude, latitude; options...) :
                liljegren_wbgt_batch(air, dew, wind, times, longitude, latitude; options...)
            compute_duration_ns[] += Int(time_ns() - compute_started_ns)
            result = diagnostics_enabled ? execution.result : execution
            for ordinal in eachindex(row_ids)
                value = result.wbgt_c[ordinal]
                status = normalized_status(result, ordinal)
                if status == "ok"
                    println(stream, cycle, ",", row_ids[ordinal], ",", ordinal, ",ok,", repr(value))
                else
                    println(stream, cycle, ",", row_ids[ordinal], ",", ordinal, ",", status, ",")
                end
                diagnostics_enabled || continue
                wind_diagnostic = execution.wind_height
                diagnostic_values = (
                    execution.input_status[ordinal],
                    execution.irradiance.closure_mismatch[ordinal],
                    execution.globe.reason[ordinal],
                    execution.natural_wet_bulb.reason[ordinal],
                    execution.globe.value_c[ordinal],
                    execution.natural_wet_bulb.value_c[ordinal],
                    value,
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

digest = bytes2hex(sha256(read(results_path)))
diagnostics_manifest = diagnostics_enabled ? string(
    "\"diagnostics_rows\":", length(row_ids) * cycles, ",",
    "\"diagnostics_sha256\":\"", bytes2hex(sha256(read(diagnostics_path))), "\",",
) : ""
open(joinpath(output_dir, "adapter-report.json"), "w") do stream
    print(
        stream,
        "{\"adapter_revision\":\"heatstress-jl-v", TARGET_VERSION,
        "-era5-global-wind-height-v4\",",
        "\"cycles\":", cycles, ",",
        "\"compute_duration_ns\":", compute_duration_ns[], ",",
        diagnostics_manifest,
        "\"format_version\":1,",
        "\"image_id\":\"", image_id, "\",",
        "\"operation_id\":\"liljegren-outdoor-wbgt-v1\",",
        "\"result_rows\":", length(row_ids) * cycles, ",",
        "\"results_sha256\":\"", digest, "\",",
        "\"run_configuration_sha256\":\"", config_digest, "\",",
        "\"target_id\":\"heatstress-jl\",",
        "\"target_version\":\"", TARGET_VERSION, "\",",
        "\"wind_height_policy\":\"", lowercase(string(nameof(typeof(terrain)))),
        "-liljegren-stability-power-law-10m-to-2m-v1\"}\n",
    )
end
