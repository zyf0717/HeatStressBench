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
    !grepl('"heatstress"', config_text, fixed = TRUE)) {
  fail("run configuration does not support heatstress")
}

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
if (any(input$pressure_hpa != 1010)) fail("pressure differs from common configuration")
if (any(input$direct_fraction != 0.8)) fail("direct fraction differs from common configuration")

suppressPackageStartupMessages(library(HeatStress))
MAX_CELL_BATCH_ROWS <- 24L
coordinate_key <- paste(
  sprintf("%a", input$longitude_deg_east),
  sprintf("%a", input$latitude_deg_north),
  sep = "\034"
)
coordinate_rows <- split(seq_len(nrow(input)), coordinate_key)
cell_batches <- unlist(
  lapply(coordinate_rows, function(rows) {
    split(rows, ceiling(seq_along(rows) / MAX_CELL_BATCH_ROWS))
  }),
  recursive = FALSE,
  use.names = FALSE
)
calculate_batch <- function(rows) {
  wbgt.Liljegren(
    tas = input$air_temperature_c[rows],
    dewp = input$dew_point_c[rows],
    wind = input$wind_speed_m_s[rows],
    radiation = input$solar_radiation_w_m2[rows],
    dates = timestamps[rows],
    lon = input$longitude_deg_east[[rows[[1L]]]],
    lat = input$latitude_deg_north[[rows[[1L]]]],
    tolerance = 1e-4,
    noNAs = TRUE,
    swap = FALSE,
    hour = TRUE
  )
}
results_path <- file.path(output_dir, "results.csv")
stream <- file(results_path, open = "wt", encoding = "UTF-8")
writeLines("cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c", stream)
SERIALIZATION_CHUNK_ROWS <- 50000L
compute_duration_ns <- 0
for (cycle in seq_len(cycles)) {
  statuses <- rep("target-error", nrow(input))
  values <- rep(NA_real_, nrow(input))
  for (rows in cell_batches) {
    compute_started <- proc.time()[["elapsed"]]
    result <- tryCatch(calculate_batch(rows), error = function(error) NULL)
    compute_duration_ns <- compute_duration_ns + (proc.time()[["elapsed"]] - compute_started) * 1e9
    if (!is.null(result) && length(result$data) == length(rows)) {
      values[rows] <- result$data
      statuses[rows] <- ifelse(
        is.na(result$data),
        "non-convergent",
        ifelse(is.finite(result$data), "ok", "non-finite")
      )
    } else {
      for (ordinal in rows) {
        compute_started <- proc.time()[["elapsed"]]
        scalar <- tryCatch(calculate_batch(ordinal), error = function(error) NULL)
        compute_duration_ns <- compute_duration_ns +
          (proc.time()[["elapsed"]] - compute_started) * 1e9
        if (!is.null(scalar) && length(scalar$data) == 1L) {
          values[[ordinal]] <- scalar$data[[1L]]
          statuses[[ordinal]] <- if (is.na(scalar$data[[1L]])) {
            "non-convergent"
          } else if (is.finite(scalar$data[[1L]])) {
            "ok"
          } else {
            "non-finite"
          }
        }
      }
    }
  }
  for (start in seq.int(1L, nrow(input), by = SERIALIZATION_CHUNK_ROWS)) {
    ordinals <- seq.int(start, min(start + SERIALIZATION_CHUNK_ROWS - 1L, nrow(input)))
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
    "{\"adapter_revision\":\"heatstress-wbgt-fixed-controls-v5\",",
    "\"cycles\":%d,\"compute_duration_ns\":%.0f,\"format_version\":1,",
    "\"image_id\":\"%s\",",
    "\"operation_id\":\"liljegren-outdoor-wbgt-v1\",",
    "\"result_rows\":%d,\"results_sha256\":\"%s\",",
    "\"run_configuration_sha256\":\"%s\",",
    "\"runtime\":\"R %s\",\"target_commit\":",
    "\"f77a263ba6820a79b7092518ff4376c787ac45b2\",",
    "\"target_id\":\"heatstress\",\"target_version\":\"%s\"}\n"
  ),
  cycles,
  compute_duration_ns,
  image_id,
  nrow(input) * cycles,
  digest,
  config_digest,
  as.character(getRversion()),
  as.character(utils::packageVersion("HeatStress"))
)
writeChar(
  manifest,
  file.path(output_dir, "adapter-report.json"),
  eos = NULL,
  useBytes = TRUE
)
