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
if (is.na(cycles) || cycles < 1L || !dir.exists(output_dir)) fail("invocation differs")
if (!grepl("^sha256:[0-9a-f]{64}$", image_id)) fail("image identity differs")

config_text <- paste(readLines(config_path, warn = FALSE), collapse = "")
if (!grepl('"format_version":3', config_text, fixed = TRUE) ||
    !grepl('"target_id":"meteor"', config_text, fixed = TRUE) ||
    !grepl('"operation_id":"liljegren-outdoor-wbgt-v1"', config_text, fixed = TRUE)) {
  fail("run configuration does not support meteor")
}
config_digest <- strsplit(
  system2("sha256sum", config_path, stdout = TRUE), "[[:space:]]+"
)[[1L]][[1L]]

expected <- c(
  "row_id", "air_temperature_c", "dew_point_c", "wind_speed_m_s",
  "solar_radiation_w_m2", "timestamp_utc", "longitude_deg_east",
  "latitude_deg_north", "pressure_hpa", "direct_fraction"
)
input <- tryCatch(
  read.csv(input_path, stringsAsFactors = FALSE, check.names = FALSE),
  error = function(error) fail("input CSV is malformed")
)
if (!identical(names(input), expected) || nrow(input) < 1L) fail("input differs")
if (anyDuplicated(input$row_id)) fail("duplicate row ID")
timestamps <- as.POSIXct(
  input$timestamp_utc,
  format = "%Y-%m-%dT%H:%M:%SZ",
  tz = "UTC"
)
if (anyNA(timestamps)) fail("timestamp is malformed")
dates <- as.Date(timestamps, tz = "UTC")

suppressPackageStartupMessages(library(meteor))
expected_version <- sub(
  '.*"target_version":"([^"]+)".*',
  '\\1',
  config_text
)
actual_version <- as.character(utils::packageVersion("meteor"))
normalized_expected_version <- gsub("-", ".", expected_version, fixed = TRUE)
if (identical(expected_version, config_text) || actual_version != normalized_expected_version) {
  fail("installed meteor version differs from run configuration")
}
humidity <- 100 * meteor::SVP(input$dew_point_c) / meteor::SVP(input$air_temperature_c)
humidity_tolerance <- 1e-10
if (any(!is.finite(humidity)) ||
    any(humidity < -humidity_tolerance | humidity > 100 + humidity_tolerance)) {
  fail("derived relative humidity is outside [0,100]")
}
humidity <- pmin(100, pmax(0, humidity))

latitude_values <- unique(input$latitude_deg_north)
latitude_groups <- unname(split(
  seq_len(nrow(input)),
  match(input$latitude_deg_north, latitude_values)
))

compute <- function(operation) {
  values <- rep(NA_real_, nrow(input))
  for (group in seq_along(latitude_groups)) {
    indices <- latitude_groups[[group]]
    workload <- data.frame(
      date = dates[indices],
      temp = input$air_temperature_c[indices],
      rhum = humidity[indices],
      wind = input$wind_speed_m_s[indices],
      srad = input$solar_radiation_w_m2[indices]
    )
    values[indices] <- operation(workload, latitude = latitude_values[[group]])
  }
  values
}

results_path <- file.path(output_dir, "results.csv")
stream <- file(results_path, open = "wt", encoding = "UTF-8")
writeLines("cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c", stream)
SERIALIZATION_CHUNK_ROWS <- 50000L
compute_duration_ns <- 0
for (cycle in seq_len(cycles)) {
  compute_started <- proc.time()[["elapsed"]]
  values <- tryCatch(compute(meteor::WBGT), error = function(error) fail(conditionMessage(error)))
  compute_duration_ns <- compute_duration_ns + (proc.time()[["elapsed"]] - compute_started) * 1e9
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
  system2("sha256sum", results_path, stdout = TRUE), "[[:space:]]+"
)[[1L]][[1L]]
manifest <- sprintf(
  paste0(
    '{"adapter_revision":"meteor-wbgt-v3","compute_duration_ns":%.0f,"cycles":%d,"format_version":1,',
    '"image_id":"%s","operation_id":"liljegren-outdoor-wbgt-v1",',
    '"result_rows":%d,"results_sha256":"%s",',
    '"run_configuration_sha256":"%s","runtime":"R %s",',
    '"runtime_package_version":"%s","target_id":"meteor",',
    '"target_version":"%s"}\n'
  ),
  compute_duration_ns,
  cycles,
  image_id,
  nrow(input) * cycles,
  digest,
  config_digest,
  as.character(getRversion()),
  actual_version,
  expected_version
)
writeChar(manifest, file.path(output_dir, "adapter-report.json"), eos = NULL, useBytes = TRUE)
