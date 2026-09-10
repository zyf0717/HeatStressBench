# SPDX-License-Identifier: Apache-2.0

using Dates
using HeatStress
using SHA

const TARGET_VERSION = string(Base.pkgversion(HeatStress))
const EXPECTED_HEADER = [
    "row_id", "air_temperature_c", "dew_point_c", "wind_speed_m_s",
    "solar_radiation_w_m2", "timestamp_utc", "longitude_deg_east",
    "latitude_deg_north", "pressure_hpa", "direct_fraction",
]

function fail(message)
    println(stderr, "adapter-error: ", message)
    exit(2)
end

function wind_terrain(config_text)
    urban = occursin("\"wind_terrain\":{\"kind\":\"scalar\",\"value\":\"urban\"}", config_text)
    rural = occursin("\"wind_terrain\":{\"kind\":\"scalar\",\"value\":\"rural\"}", config_text)
    urban == rural && fail("terrain control differs")
    return urban ? Urban() : Rural()
end

length(ARGS) == 4 || fail("expected INPUT OUTPUT_DIR CYCLES RUN_CONFIG")
input_path, output_dir, cycles_text, config_path = ARGS
cycles = tryparse(Int, cycles_text)
image_id = get(ENV, "HSB_IMAGE_ID", "")
cycles !== nothing && cycles > 0 || fail("cycles must be a positive integer")
isdir(output_dir) || fail("output directory does not exist")
occursin(r"^sha256:[0-9a-f]{64}$", image_id) || fail("image identity differs")
config_content = read(config_path, String)
occursin("\"format_version\":3", config_content) || fail("run configuration is malformed")
occursin("\"operation_id\":\"liljegren-outdoor-wbgt-v1\"", config_content) ||
    fail("run configuration operation differs")
occursin("\"heatstress-jl\"", config_content) ||
    fail("run configuration does not support heatstress-jl")
config_digest = bytes2hex(sha256(config_content))
decomposition = occursin(
    "\"schema_id\":\"hsb-wbgt-decomposition-sweep-v2\"", config_content
)
terrain = wind_terrain(config_content)

lines = readlines(input_path)
isempty(lines) && fail("input is empty")
split(lines[1], ",") == EXPECTED_HEADER || fail("input header differs")
rows = [split(line, ",") for line in lines[2:end]]
isempty(rows) && fail("input has no rows")
all(length(row) == 10 for row in rows) || fail("input row width differs")
row_ids = getindex.(rows, 1)
length(unique(row_ids)) == length(row_ids) || fail("duplicate row ID")

parse_column(index) = parse.(Float64, getindex.(rows, index))
air = parse_column(2)
dew = parse_column(3)
wind = parse_column(4)
ghi = parse_column(5)
all(endswith(value, ":00:00Z") for value in getindex.(rows, 6)) ||
    fail("timestamp is not on an exact UTC hour")
times = [DateTime(chop(value; tail=1)) for value in getindex.(rows, 6)]
longitude = parse_column(7)
latitude = parse_column(8)
pressure = parse_column(9)
serialized_direct = parse_column(10)
decomposition || all(==(1010.0), pressure) || fail("pressure differs from common configuration")
all(==(0.8), serialized_direct) ||
    fail("serialized direct fraction differs from projection identity")

config = LiljegrenConfig(
    solver=SolverConfig(root_tolerance_k=1e-6, residual_tolerance_k=1e-4),
    dew_point_tolerance_c=1e-4,
    surface_albedo=0.4,
    globe_diameter_m=0.05,
    minimum_wind_speed_m_s=0.1,
)
partition = LiljegrenClearnessFraction()

results_path = joinpath(output_dir, "results.csv")
compute_duration_ns = Ref{Int}(0)
open(results_path, "w") do stream
    write(stream, "cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c\n")
    for cycle in 1:cycles
        compute_started_ns = time_ns()
        result = liljegren_wbgt_batch(
            air, dew, wind, times, longitude, latitude;
            ghi_w_m2=ghi,
            pressure_hpa=pressure,
            partition=partition,
            wind_height_m=2.0,
            wind_height_policy=NoWindHeightAdjustment(),
            terrain=terrain,
            config=config,
            threaded=false,
        )
        compute_duration_ns[] += Int(time_ns() - compute_started_ns)
        for ordinal in eachindex(row_ids)
            value = result.wbgt_c[ordinal]
            if ismissing(value)
                println(stream, cycle, ",", row_ids[ordinal], ",", ordinal,
                        ",non-convergent,")
            elseif !isfinite(value)
                println(stream, cycle, ",", row_ids[ordinal], ",", ordinal, ",non-finite,")
            else
                println(stream, cycle, ",", row_ids[ordinal], ",", ordinal, ",ok,", repr(value))
            end
        end
    end
end

digest = bytes2hex(sha256(read(results_path)))
manifest_path = joinpath(output_dir, "adapter-report.json")
open(manifest_path, "w") do stream
    print(stream,
        "{\"adapter_revision\":\"heatstress-jl-v", TARGET_VERSION,
        "-wbgt-liljegren-clearness-v3\",",
        "\"cycles\":", cycles, ",",
        "\"compute_duration_ns\":", compute_duration_ns[], ",",
        "\"format_version\":1,",
        "\"image_id\":\"", image_id, "\",",
        "\"operation_id\":\"liljegren-outdoor-wbgt-v1\",",
        "\"result_rows\":", length(row_ids) * cycles, ",",
        "\"results_sha256\":\"", digest, "\",",
        "\"run_configuration_sha256\":\"", config_digest, "\",",
        "\"runtime\":\"Julia ", VERSION, "\",",
        "\"target_id\":\"heatstress-jl\",",
        "\"target_version\":\"", TARGET_VERSION, "\"}\n",
    )
end
