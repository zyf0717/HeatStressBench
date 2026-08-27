# SPDX-License-Identifier: GPL-3.0-only

fail <- function(message) {
  writeLines(paste0("adapter-error: ", message), stderr())
  quit(status = 2L)
}
args <- commandArgs(trailingOnly = TRUE)
if (length(args) != 4L) fail("expected INPUT OUTPUT_DIR CYCLES RUN_CONFIG")
cycles <- suppressWarnings(as.integer(args[[3L]]))
image_id <- Sys.getenv("HSB_IMAGE_ID")
if (is.na(cycles) || cycles < 1L || !dir.exists(args[[2L]]) ||
    !grepl("^sha256:[0-9a-f]{64}$", image_id)) fail("invocation differs")
config_text <- paste(readLines(args[[4L]], warn = FALSE), collapse = "")
if (!grepl('"format_version":3', config_text, fixed = TRUE) ||
    !grepl('"target_id":"heatstress-r"', config_text, fixed = TRUE) ||
    !grepl('"operation_id":"liljegren-outdoor-wbgt-v1"', config_text, fixed = TRUE) ||
    !grepl('"mode":"native-use"', config_text, fixed = TRUE)) fail("run configuration differs")
config_digest <- strsplit(system2("sha256sum", args[[4L]], stdout = TRUE), "[[:space:]]+")[[1L]][[1L]]
expected <- c("row_id", "air_temperature_c", "dew_point_c", "wind_speed_m_s", "solar_radiation_w_m2", "timestamp_utc", "longitude_deg_east", "latitude_deg_north", "pressure_hpa", "direct_fraction")
input <- read.csv(args[[1L]], stringsAsFactors = FALSE, check.names = FALSE)
if (!identical(names(input), expected) || nrow(input) < 1L || anyDuplicated(input$row_id)) fail("input differs")
times <- as.POSIXct(input$timestamp_utc, format = "%Y-%m-%dT%H:%M:%SZ", tz = "UTC")
if (anyNA(times)) fail("timestamp differs")
suppressPackageStartupMessages(library(HeatStressR))
SERIALIZATION_CHUNK_ROWS <- 50000L
results_path <- file.path(args[[2L]], "results.csv")
stream <- file(results_path, open = "wt", encoding = "UTF-8")
writeLines("cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c", stream)
compute_duration_ns <- 0
for (cycle in seq_len(cycles)) {
  compute_started <- proc.time()[["elapsed"]]
  result <- wbgt.Liljegren(tas = input$air_temperature_c, dewp = input$dew_point_c, wind = input$wind_speed_m_s, radiation = input$solar_radiation_w_m2, dates = times, lon = input$longitude_deg_east, lat = input$latitude_deg_north, engine = "batch", diagnostics = FALSE, root_tolerance = 1e-6, residual_tolerance = 1e-4, dewpoint_tolerance = 1e-4, pressure = input$pressure_hpa, surface_albedo = 0.45, globe_diameter = 0.0508, min_wind_speed = 0.13, workers = 1L, solar_time = "timestamp", direct_fraction = input$direct_fraction)$data
  compute_duration_ns <- compute_duration_ns + (proc.time()[["elapsed"]] - compute_started) * 1e9
  statuses <- rep("ok", length(result))
  statuses[!is.finite(result)] <- "non-finite"
  statuses[is.na(result)] <- "non-convergent"
  for (start in seq.int(1L, length(result), by = SERIALIZATION_CHUNK_ROWS)) {
    ordinals <- seq.int(start, min(start + SERIALIZATION_CHUNK_ROWS - 1L, length(result)))
    fields <- rep("", length(ordinals))
    ok <- statuses[ordinals] == "ok"
    fields[ok] <- sprintf("%.17g", result[ordinals][ok])
    writeLines(paste(cycle, input$row_id[ordinals], ordinals, statuses[ordinals], fields, sep = ","), stream)
  }
}
close(stream)
digest <- strsplit(system2("sha256sum", results_path, stdout = TRUE), "[[:space:]]+")[[1L]][[1L]]
manifest <- sprintf('{"adapter_revision":"heatstress-r-era5-global-native-v2","compute_duration_ns":%.0f,"cycles":%d,"format_version":1,"image_id":"%s","operation_id":"liljegren-outdoor-wbgt-v1","result_rows":%d,"results_sha256":"%s","run_configuration_sha256":"%s","target_id":"heatstress-r","target_version":"%s"}\n', compute_duration_ns, cycles, image_id, nrow(input) * cycles, digest, config_digest, as.character(utils::packageVersion("HeatStressR")))
writeChar(manifest, file.path(args[[2L]], "adapter-report.json"), eos = NULL, useBytes = TRUE)
