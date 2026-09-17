# R process runner. Target prepare() returns closures for one performance cycle and
# one component cycle. Targets own timing and scientific status interpretation;
# this runner owns cycles, bounded serialization and the process/report contract.

fail <- function(message) {
  writeLines(paste0("adapter-error: ", message), stderr())
  quit(status = 2L)
}
INPUT_HEADER <- c(
  "row_id", "air_temperature_c", "dew_point_c", "wind_speed_m_s",
  "solar_radiation_w_m2", "timestamp_utc", "longitude_deg_east",
  "latitude_deg_north", "pressure_hpa", "direct_fraction"
)
COMPONENT_HEADER <- c("cycle_ordinal", "row_id", "row_ordinal", "wbgt_status", "wbgt_c",
                      "tg_status", "tg_c", "tnwb_status", "tnwb_c")
EVIDENCE_HEADER <- c("relative_humidity_percent", "air_vapour_pressure_hpa",
  "cosine_solar_zenith", "effective_solar_radiation_w_m2", "effective_direct_fraction",
  "effective_wind_speed_m_s", "effective_pressure_hpa", "atmospheric_emissivity",
  "wet_bulb_saturation_vapour_pressure_hpa")
SERIALIZATION_CHUNK_ROWS <- 50000L

read_workload <- function(path, performance) {
  input <- read.csv(path, stringsAsFactors = FALSE, check.names = FALSE)
  if (!identical(names(input), INPUT_HEADER) || nrow(input) == 0L) fail("input differs")
  if (performance && anyDuplicated(input$row_id)) fail("duplicate row ID")
  timestamps <- as.POSIXct(input$timestamp_utc, format = "%Y-%m-%dT%H:%M:%SZ", tz = "UTC")
  if (anyNA(timestamps)) fail("timestamp is malformed")
  list(input = input, timestamps = timestamps)
}

statuses_of <- function(values, errors = FALSE) {
  statuses <- rep("ok", length(values))
  statuses[!is.finite(values)] <- "non-finite"
  statuses[is.na(values)] <- "non-convergent"
  statuses[rep_len(errors, length(values))] <- "target-error"
  statuses
}

fields_of <- function(values, statuses) {
  fields <- rep("", length(values))
  ok <- statuses == "ok"
  fields[ok] <- sprintf("%.17g", values[ok])
  fields
}


component <- function(values, errors = FALSE) list(value = values, status = statuses_of(values, errors))
component_result <- function(globe, wet, wbgt, errors = FALSE, evidence = NULL) {
  list(wbgt = component(wbgt, errors), tg = component(globe, errors),
       tnwb = component(wet, errors), evidence = evidence)
}

# The target supplies statuses and optional row-wise evidence. Keeping evidence
# construction inside each serialization chunk preserves the existing memory bound.
write_result <- function(stream, cycle, row_ids, ordinals, result, purpose) {
  for (start in seq.int(1L, length(ordinals), by = SERIALIZATION_CHUNK_ROWS)) {
    positions <- seq.int(start, min(start + SERIALIZATION_CHUNK_ROWS - 1L, length(ordinals)))
    rows <- ordinals[positions]
    columns <- list(rep(cycle, length(rows)), row_ids[rows], rows)
    for (name in if (purpose == "performance") "wbgt" else c("wbgt", "tg", "tnwb")) {
      values <- result[[name]]$value[positions]
      statuses <- result[[name]]$status[positions]
      columns <- c(columns, list(statuses, fields_of(values, statuses)))
    }
    if (purpose == "decomposition") {
      evidence <- t(vapply(seq_along(rows), function(i) {
        result$evidence(rows[[i]], result$tnwb$value[positions[[i]]])
      }, numeric(9L)))
      columns <- c(columns, lapply(seq_len(ncol(evidence)), function(i) {
        values <- evidence[, i]
        fields <- rep("", length(values))
        present <- !is.na(values)
        fields[present] <- sprintf("%.17g", values[present])
        fields
      }))
    }
    writeLines(do.call(paste, c(columns, sep = ",")), stream)
  }
}

# Hash stdin so checksum tools never prefix the digest to escape a filename.
sha256 <- function(path) {
  command <- unname(Sys.which("sha256sum"))
  arguments <- character()
  if (!nzchar(command)) {
    command <- unname(Sys.which("shasum"))
    arguments <- c("-a", "256")
  }
  if (!nzchar(command)) fail("SHA-256 utility is unavailable")
  output <- suppressWarnings(system2(command, arguments, stdin = path, stdout = TRUE,
                                     stderr = TRUE))
  status <- attr(output, "status")
  if ((!is.null(status) && status != 0L) || length(output) == 0L) {
    fail("SHA-256 utility failed")
  }
  digest <- strsplit(output[[1L]], "[[:space:]]+")[[1L]][[1L]]
  if (!grepl("^[0-9A-Fa-f]{64}$", digest)) fail("SHA-256 utility returned invalid output")
  tolower(digest)
}

main <- function(args) {
  if (length(args) != 6L) fail("expected INPUT OUTPUT_DIR TARGET PURPOSE CYCLES RUN_CONFIG")
  input_path <- args[[1L]]
  output_dir <- args[[2L]]
  target <- args[[3L]]
  purpose <- args[[4L]]
  cycles <- suppressWarnings(as.integer(args[[5L]]))
  config_path <- args[[6L]]
  image_id <- Sys.getenv("HSB_IMAGE_ID")
  if (is.na(cycles) || cycles < 1L || !dir.exists(output_dir) ||
      !grepl("^sha256:[0-9a-f]{64}$", image_id)) fail("invocation differs")
  config_text <- paste(readLines(config_path, warn = FALSE), collapse = "")
  native_use <- grepl('"mode":"native-use"', config_text, fixed = TRUE)
  source("/opt/adapter.R", local = TRUE)
  if (TARGET_ID != target) fail("target module differs")
  workload <- prepare(input_path, config_path, config_text, native_use, purpose)
  result_path <- file.path(output_dir, if (purpose == "decomposition") "evidence.csv" else "results.csv")
  stream <- file(result_path, open = "wt", encoding = "UTF-8")
  on.exit(try(close(stream), silent = TRUE), add = TRUE)
  header <- if (purpose == "performance") COMPONENT_HEADER[1:5] else COMPONENT_HEADER
  if (purpose == "decomposition") header <- c(header, EVIDENCE_HEADER)
  writeLines(paste(header, collapse = ","), stream)
  duration <- 0
  for (cycle in seq_len(cycles)) {
    emit <- function(ordinals, result) write_result(stream, cycle, workload$row_ids, ordinals, result, purpose)
    if (purpose == "performance") {
      result <- workload$performance()
      duration <- duration + result$duration
      emit(seq_along(workload$row_ids), result)
    } else workload$components(emit)
  }
  close(stream)
  metadata <- if (purpose == "performance") paste0(
    sprintf('"compute_duration_ns":%.0f,"result_rows":%d,"results_sha256":"%s",',
            duration, length(workload$row_ids) * cycles, sha256(result_path)), workload$metadata, ",") else ""
  report <- sprintf(paste0('{"adapter_revision":"%s-adapter-v1","cycles":%d,',
    '"format_version":1,"image_id":"%s","operation_id":"liljegren-outdoor-wbgt-v1",',
    '%s"run_configuration_sha256":"%s","target_id":"%s"}\n'),
    target, cycles, image_id, metadata, sha256(config_path), target)
  writeChar(report, file.path(output_dir, "adapter-report.json"), eos = NULL, useBytes = TRUE)
}

if (sys.nframe() == 0L) main(commandArgs(trailingOnly = TRUE))
