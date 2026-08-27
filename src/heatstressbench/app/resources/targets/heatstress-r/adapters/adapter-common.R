# SPDX-License-Identifier: GPL-3.0-only

fail <- function(message) {
  writeLines(paste0("adapter-error: ", message), stderr())
  quit(status = 2L)
}

args <- commandArgs(trailingOnly = TRUE)
if (length(args) != 4L) fail("expected INPUT OUTPUT_DIR CYCLES RUN_CONFIG")
input_path <- args[[1L]]
output_dir <- args[[2L]]
cycles <- suppressWarnings(as.integer(args[[3L]]))
config_path <- args[[4L]]
image_id <- Sys.getenv("HSB_IMAGE_ID")
if (is.na(cycles) || cycles <= 0L) fail("cycles must be a positive integer")
if (!dir.exists(output_dir)) fail("output directory does not exist")
if (!grepl("^sha256:[0-9a-f]{64}$", image_id)) fail("image identity differs")
config_digest <- strsplit(
  system2("sha256sum", config_path, stdout = TRUE),
  "[[:space:]]+"
)[[1L]][[1L]]
config_text <- paste(readLines(config_path, warn = FALSE), collapse = "")
if (!grepl('"format_version":3', config_text, fixed = TRUE) ||
    !grepl('"operation_id":"liljegren-outdoor-wbgt-v1"', config_text, fixed = TRUE) ||
    !grepl('"heatstress-r"', config_text, fixed = TRUE)) {
  fail("run configuration does not support heatstress-r")
}
decomposition <- grepl(
  '"schema_id":"hsb-wbgt-decomposition-sweep-v2"', config_text
)

expected <- c(
  "row_id", "air_temperature_c", "dew_point_c", "wind_speed_m_s",
  "solar_radiation_w_m2", "timestamp_utc", "longitude_deg_east",
  "latitude_deg_north", "pressure_hpa", "direct_fraction"
)
input <- tryCatch(
  read.csv(input_path, stringsAsFactors = FALSE, check.names = FALSE),
  error = function(error) fail("input CSV is malformed")
)
if (!identical(names(input), expected)) fail("input header differs")
if (nrow(input) == 0L) fail("input has no rows")
if (anyDuplicated(input$row_id)) fail("duplicate row ID")
timestamps <- as.POSIXct(
  input$timestamp_utc,
  format = "%Y-%m-%dT%H:%M:%SZ",
  tz = "UTC"
)
if (anyNA(timestamps)) fail("timestamp is malformed")
if (any(format(timestamps, "%M:%S", tz = "UTC") != "00:00")) {
  fail("timestamp is not on an exact UTC hour")
}
if (!decomposition && any(input$pressure_hpa != 1010)) {
  fail("pressure differs from common configuration")
}
if (!decomposition && any(input$direct_fraction != 0.8)) {
  fail("direct fraction differs from common configuration")
}

suppressPackageStartupMessages(library(HeatStressR))
SERIALIZATION_CHUNK_ROWS <- 50000L
results_path <- file.path(output_dir, "results.csv")
stream <- file(results_path, open = "wt", encoding = "UTF-8")
writeLines("cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c", stream)
compute_duration_ns <- 0
for (cycle in seq_len(cycles)) {
  compute_started <- proc.time()[["elapsed"]]
  result <- wbgt.Liljegren(
    tas = input$air_temperature_c,
    dewp = input$dew_point_c,
    wind = input$wind_speed_m_s,
    radiation = input$solar_radiation_w_m2,
    dates = timestamps,
    lon = input$longitude_deg_east,
    lat = input$latitude_deg_north,
    tolerance = 1e-4,
    engine = "batch",
    diagnostics = FALSE,
    root_tolerance = 1e-6,
    residual_tolerance = 1e-4,
    dewpoint_tolerance = 1e-4,
    pressure = input$pressure_hpa,
    surface_albedo = 0.4,
    globe_diameter = 0.05,
    min_wind_speed = 0.1,
    workers = 1L,
    solar_time = "timestamp",
    direct_fraction = input$direct_fraction
  )
  compute_duration_ns <- compute_duration_ns + (proc.time()[["elapsed"]] - compute_started) * 1e9
  values <- result$data
  statuses <- rep("ok", length(values))
  statuses[!is.finite(values)] <- "non-finite"
  statuses[is.na(values)] <- "non-convergent"
  for (start in seq.int(1L, length(values), by = SERIALIZATION_CHUNK_ROWS)) {
    ordinals <- seq.int(start, min(start + SERIALIZATION_CHUNK_ROWS - 1L, length(values)))
    fields <- rep("", length(ordinals))
    ok <- statuses[ordinals] == "ok"
    fields[ok] <- sprintf("%.17g", values[ordinals][ok])
    writeLines(
      paste(cycle, input$row_id[ordinals], ordinals, statuses[ordinals], fields, sep = ","),
      stream
    )
  }
}
close(stream)
digest <- strsplit(
  system2("sha256sum", results_path, stdout = TRUE),
  "[[:space:]]+"
)[[1L]][[1L]]
manifest <- sprintf(
  paste0(
    "{\"adapter_revision\":\"heatstress-r-wbgt-configurable-controls-v4\",",
    "\"cycles\":%d,\"compute_duration_ns\":%.0f,\"format_version\":1,",
    "\"image_id\":\"%s\",",
    "\"operation_id\":\"liljegren-outdoor-wbgt-v1\",",
    "\"result_rows\":%d,\"results_sha256\":\"%s\",",
    "\"run_configuration_sha256\":\"%s\",",
    "\"runtime\":\"R %s\",",
    "\"target_id\":\"heatstress-r\",\"target_version\":\"%s\"}\n"
  ),
  cycles,
  compute_duration_ns,
  image_id,
  nrow(input) * cycles,
  digest,
  config_digest,
  as.character(getRversion()),
  as.character(utils::packageVersion("HeatStressR"))
)
writeChar(
  manifest,
  file.path(output_dir, "adapter-report.json"),
  eos = NULL,
  useBytes = TRUE
)
