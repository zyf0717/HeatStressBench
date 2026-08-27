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
    !grepl('"target_id":"heatstress"', config_text, fixed = TRUE) ||
    !grepl('"operation_id":"liljegren-outdoor-wbgt-v1"', config_text, fixed = TRUE) ||
    !grepl('"mode":"native-use"', config_text, fixed = TRUE)) fail("run configuration differs")
config_digest <- strsplit(system2("sha256sum", args[[4L]], stdout = TRUE), "[[:space:]]+")[[1L]][[1L]]
expected <- c("row_id", "air_temperature_c", "dew_point_c", "wind_speed_m_s", "solar_radiation_w_m2", "timestamp_utc", "longitude_deg_east", "latitude_deg_north", "pressure_hpa", "direct_fraction")
input <- read.csv(args[[1L]], stringsAsFactors = FALSE, check.names = FALSE)
if (!identical(names(input), expected) || nrow(input) < 1L || anyDuplicated(input$row_id)) fail("input differs")
times <- as.POSIXct(input$timestamp_utc, format = "%Y-%m-%dT%H:%M:%SZ", tz = "UTC")
if (anyNA(times) || any(format(times, "%M:%S", tz = "UTC") != "00:00") || any(input$pressure_hpa != 1010) || any(input$direct_fraction != 0.8)) fail("fixed input capability differs")
suppressPackageStartupMessages(library(HeatStress))
MAX_CELL_BATCH_ROWS <- 24L
coordinate_key <- paste(sprintf("%a", input$longitude_deg_east), sprintf("%a", input$latitude_deg_north), sep = "\034")
coordinate_rows <- split(seq_len(nrow(input)), coordinate_key)
cell_batches <- unlist(lapply(coordinate_rows, function(rows) split(rows, ceiling(seq_along(rows) / MAX_CELL_BATCH_ROWS))), recursive = FALSE, use.names = FALSE)
calculate_batch <- function(rows) wbgt.Liljegren(tas = input$air_temperature_c[rows], dewp = input$dew_point_c[rows], wind = input$wind_speed_m_s[rows], radiation = input$solar_radiation_w_m2[rows], dates = times[rows], lon = input$longitude_deg_east[[rows[[1L]]]], lat = input$latitude_deg_north[[rows[[1L]]]], tolerance = 1e-4, noNAs = TRUE, swap = FALSE, hour = TRUE)
results_path <- file.path(args[[2L]], "results.csv")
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
      statuses[rows] <- ifelse(is.na(result$data), "non-convergent", ifelse(is.finite(result$data), "ok", "non-finite"))
    } else for (ordinal in rows) {
      compute_started <- proc.time()[["elapsed"]]
      scalar <- tryCatch(calculate_batch(ordinal), error = function(error) NULL)
      compute_duration_ns <- compute_duration_ns + (proc.time()[["elapsed"]] - compute_started) * 1e9
      if (!is.null(scalar) && length(scalar$data) == 1L) {
        values[[ordinal]] <- scalar$data[[1L]]
        statuses[[ordinal]] <- if (is.na(scalar$data[[1L]])) "non-convergent" else if (is.finite(scalar$data[[1L]])) "ok" else "non-finite"
      }
    }
  }
  for (start in seq.int(1L, nrow(input), by = SERIALIZATION_CHUNK_ROWS)) {
    ordinals <- seq.int(start, min(start + SERIALIZATION_CHUNK_ROWS - 1L, nrow(input)))
    fields <- rep("", length(ordinals))
    ok <- statuses[ordinals] == "ok"
    fields[ok] <- sprintf("%.17g", values[ordinals][ok])
    writeLines(paste(cycle, input$row_id[ordinals], ordinals, statuses[ordinals], fields, sep = ","), stream)
  }
}
close(stream)
digest <- strsplit(system2("sha256sum", results_path, stdout = TRUE), "[[:space:]]+")[[1L]][[1L]]
manifest <- sprintf('{"adapter_revision":"heatstress-era5-global-native-v3","compute_duration_ns":%.0f,"cycles":%d,"format_version":1,"image_id":"%s","operation_id":"liljegren-outdoor-wbgt-v1","result_rows":%d,"results_sha256":"%s","run_configuration_sha256":"%s","target_commit":"f77a263ba6820a79b7092518ff4376c787ac45b2","target_id":"heatstress","target_version":"%s"}\n', compute_duration_ns, cycles, image_id, nrow(input) * cycles, digest, config_digest, as.character(utils::packageVersion("HeatStress")))
writeChar(manifest, file.path(args[[2L]], "adapter-report.json"), eos = NULL, useBytes = TRUE)
