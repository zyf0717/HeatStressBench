# SPDX-License-Identifier: Apache-2.0
# Julia process runner. Target hooks own input policy, upstream calls and statuses.
# Only calculate() is timed; result formatting and optional evidence remain outside.
using SHA

fail(message) = (println(stderr, "adapter-error: ", message); exit(2))
cell(value) = (ismissing(value) || isnothing(value)) ? "" :
    value isa AbstractFloat ? repr(value) : string(value)
const COMPONENT_HEADER = "cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c,tg_status,tg_c,tnwb_status,tnwb_c"
const EVIDENCE_HEADER = ",relative_humidity_percent,air_vapour_pressure_hpa,cosine_solar_zenith,effective_solar_radiation_w_m2,effective_direct_fraction,effective_wind_speed_m_s,effective_pressure_hpa,atmospheric_emissivity,wet_bulb_saturation_vapour_pressure_hpa"

include(joinpath(@__DIR__, "adapter.jl"))

function main(args)
    length(args) == 6 || fail("expected INPUT OUTPUT_DIR TARGET PURPOSE CYCLES RUN_CONFIG")
    input_path, output_dir, target, purpose, cycles_text, config_path = args
    cycles = tryparse(Int, cycles_text)
    cycles !== nothing && cycles > 0 || fail("cycles must be positive")
    target == TARGET_ID || fail("target module differs")
    isdir(output_dir) || fail("output directory does not exist")
    image_id = get(ENV, "HSB_IMAGE_ID", "")
    occursin(r"^sha256:[0-9a-f]{64}$", image_id) || fail("image identity differs")
    config_text = read(config_path, String)
    workload = prepare(input_path, config_text, purpose)
    result_path = joinpath(output_dir, purpose == "decomposition" ? "evidence.csv" : "results.csv")
    diagnostics_path = joinpath(output_dir, "diagnostics.csv")
    diagnostic_stream = workload.diagnostics_enabled ? open(diagnostics_path, "w") : nothing
    duration = 0
    try
        open(result_path, "w") do stream
            println(stream, purpose == "performance" ? "cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c" :
                    COMPONENT_HEADER * (purpose == "decomposition" ? EVIDENCE_HEADER : ""))
            workload.diagnostics_enabled && println(diagnostic_stream, DIAGNOSTIC_HEADER)
            for cycle in 1:cycles
                if purpose == "performance"
                    started = time_ns()
                    execution = calculate(workload)
                    duration += Int(time_ns() - started)
                else
                    execution = calculate(workload)
                end
                for ordinal in eachindex(workload.row_ids)
                    wbgt, globe, wet, states = result_row(workload, execution, ordinal)
                    row = Any[cycle, workload.row_ids[ordinal], ordinal, states[1], states[1] == "ok" ? wbgt : ""]
                    if purpose != "performance"
                        append!(row, (states[2], states[2] == "ok" ? globe : "", states[3], states[3] == "ok" ? wet : ""))
                        purpose == "decomposition" && append!(row, evidence_row(workload, wet, states[3], ordinal))
                    end
                    println(stream, join(cell.(row), ","))
                    if workload.diagnostics_enabled
                        println(diagnostic_stream, cycle, ",", workload.row_ids[ordinal], ",", ordinal, ",",
                                join(cell.(diagnostic_row(execution, wbgt, ordinal)), ","))
                    end
                end
            end
        end
    finally
        workload.diagnostics_enabled && close(diagnostic_stream)
    end
    extra = if purpose == "performance"
        diagnostics = workload.diagnostics_enabled ? string(
            "\"diagnostics_rows\":", length(workload.row_ids) * cycles, ",",
            "\"diagnostics_sha256\":\"", bytes2hex(sha256(read(diagnostics_path))), "\",") : ""
        string("\"compute_duration_ns\":", duration, ",\"result_rows\":", length(workload.row_ids) * cycles,
               ",\"results_sha256\":\"", bytes2hex(sha256(read(result_path))), "\",", diagnostics, metadata(workload), ",")
    else
        ""
    end
    open(joinpath(output_dir, "adapter-report.json"), "w") do stream
        print(stream, "{\"adapter_revision\":\"", target, "-adapter-v1\",\"cycles\":", cycles,
              ",\"format_version\":1,\"image_id\":\"", image_id,
              "\",\"operation_id\":\"liljegren-outdoor-wbgt-v1\",", extra,
              "\"run_configuration_sha256\":\"", bytes2hex(sha256(config_text)),
              "\",\"target_id\":\"", target, "\"}\n")
    end
end

main(ARGS)
