# SPDX-License-Identifier: Apache-2.0

mdljts_fail <- function(message) {
  writeLines(paste0("adapter-error: ", message), stderr())
  quit(status = 2L)
}

mdljts_expected_header <- c(
  "row_id", "air_temperature_c", "dew_point_c", "wind_speed_m_s",
  "solar_radiation_w_m2", "timestamp_utc", "longitude_deg_east",
  "latitude_deg_north", "pressure_hpa", "direct_fraction"
)

mdljts_esat <- function(temperature_c) {
  temperature_k <- temperature_c + 273.15
  1.004 * 6.1121 * exp(17.502 * (temperature_k - 273.15) / (temperature_k - 32.18))
}

mdljts_config_text <- function(path, native_use) {
  content <- paste(readLines(path, warn = FALSE), collapse = "")
  if (!grepl('"format_version":3', content, fixed = TRUE) ||
      !grepl('"target_id":"mdljts-wbgt"', content, fixed = TRUE) ||
      !grepl('"operation_id":"liljegren-outdoor-wbgt-v1"', content, fixed = TRUE)) {
    mdljts_fail("run configuration differs")
  }
  if (native_use != grepl('"mode":"native-use"', content, fixed = TRUE)) {
    mdljts_fail("run configuration mode differs")
  }
  content
}

mdljts_native_dT <- function(content) {
  matched <- regexec(
    '"native_controls":\\{[^}]*"vertical_temperature_difference_c":"([^"]+)"',
    content
  )
  values <- regmatches(content, matched)[[1L]]
  if (length(values) != 2L) mdljts_fail("vertical temperature control differs")
  result <- suppressWarnings(as.numeric(values[[2L]]))
  if (!is.finite(result)) mdljts_fail("vertical temperature control differs")
  result
}

mdljts_wind_terrain <- function(content) {
  urban <- grepl(
    '"wind_terrain":\\{"kind":"scalar","value":"urban"\\}', content
  )
  rural <- grepl(
    '"wind_terrain":\\{"kind":"scalar","value":"rural"\\}', content
  )
  if (urban == rural) mdljts_fail("terrain control differs")
  if (urban) 1L else 0L
}

mdljts_auto_terrain <- function(content) {
  automatic <- grepl('"wind_terrain":{"kind":"column","value":"urban"}', content, fixed = TRUE)
  if (automatic && !grepl('"configuration_id":"hsb-resolved-wbgt-era5-', content, fixed = TRUE)) {
    mdljts_fail("automatic terrain requires ERA5")
  }
  automatic
}

mdljts_read_input <- function(path, native_use, automatic_terrain = FALSE) {
  expected_header <- if (automatic_terrain) c(mdljts_expected_header, "urban") else mdljts_expected_header
  input <- tryCatch(
    read.csv(path, stringsAsFactors = FALSE, check.names = FALSE,
             colClasses = if (automatic_terrain) c(urban = "character") else NA),
    error = function(error) mdljts_fail("input CSV is malformed")
  )
  if (!identical(names(input), expected_header) || nrow(input) == 0L ||
      anyDuplicated(input$row_id) || any(!nzchar(input$row_id))) {
    mdljts_fail("input differs")
  }
  if (automatic_terrain && any(is.na(input$urban) | !input$urban %in% c("0", "1"))) {
    mdljts_fail("urban flag differs")
  }
  numeric_fields <- setdiff(mdljts_expected_header, c("row_id", "timestamp_utc"))
  if (any(vapply(input[numeric_fields], function(value) {
    !is.numeric(value) || any(!is.finite(value))
  }, logical(1L)))) mdljts_fail("numeric input differs")
  timestamps <- as.POSIXct(input$timestamp_utc, format = "%Y-%m-%dT%H:%M:%SZ", tz = "UTC")
  expected_minute <- if (native_use) "30:00" else "00:00"
  if (anyNA(timestamps) || any(format(timestamps, "%M:%S", tz = "UTC") != expected_minute)) {
    mdljts_fail("timestamp differs")
  }
  if (any(input$dew_point_c > input$air_temperature_c) || any(input$wind_speed_m_s < 0) ||
      any(input$solar_radiation_w_m2 < 0) || any(input$pressure_hpa <= 0)) {
    mdljts_fail("input domain differs")
  }
  relative_humidity <- 100 * mdljts_esat(input$dew_point_c) / mdljts_esat(input$air_temperature_c)
  if (any(!is.finite(relative_humidity)) ||
      any(relative_humidity < -1e-9 | relative_humidity > 100 + 1e-9)) {
    mdljts_fail("derived relative humidity differs")
  }
  relative_humidity <- pmin(pmax(relative_humidity, 0), 100)
  list(
    input = input,
    timestamps = timestamps,
    year = as.integer(format(timestamps, "%Y", tz = "UTC")),
    month = as.integer(format(timestamps, "%m", tz = "UTC")),
    day = as.integer(format(timestamps, "%d", tz = "UTC")),
    hour = as.integer(format(timestamps, "%H", tz = "UTC")),
    minute = as.integer(format(timestamps, "%M", tz = "UTC")),
    relative_humidity = relative_humidity
  )
}

mdljts_controls <- function(input, native_use, config_text) {
  n <- nrow(input)
  decomposition <- grepl('"schema_id":"hsb-wbgt-decomposition-sweep-v2"', config_text, fixed = TRUE)
  list(
    gmt = rep.int(0L, n),
    avg = rep.int(0L, n),
    zspeed = rep(if (native_use) 10 else 2, n),
    dT = rep(if (native_use) mdljts_native_dT(config_text) else 0, n),
    pressure = if (native_use || decomposition) input$pressure_hpa else rep(1010, n),
    urban = if (mdljts_auto_terrain(config_text)) as.integer(input$urban)
            else rep.int(mdljts_wind_terrain(config_text), n)
  )
}

mdljts_component <- function(value, status, n) {
  if (!is.numeric(status) || length(status) != n) {
    return(list(status = rep("target-error", n), value = rep(NA_real_, n)))
  }
  if (!is.numeric(value) || length(value) != n) {
    return(list(status = rep("target-error", n), value = rep(NA_real_, n)))
  }
  status <- as.integer(status)
  value <- as.numeric(value)
  normalized <- rep("target-error", n)
  normalized[!is.na(status) & status == -1L] <- "non-convergent"
  successful <- !is.na(status) & status == 0L
  normalized[successful & is.finite(value)] <- "ok"
  normalized[successful & !is.finite(value)] <- "non-finite"
  value[normalized != "ok"] <- NA_real_
  list(status = normalized, value = value)
}

mdljts_expand_component <- function(component, selected, n) {
  status <- rep("invalid-input", n)
  value <- rep(NA_real_, n)
  status[selected] <- component$status
  value[selected] <- component$value
  list(status = status, value = value)
}

mdljts_call <- function(workload, native_use, config_text) {
  n <- nrow(workload$input)
  controls <- mdljts_controls(workload$input, native_use, config_text)
  selected <- which(controls$pressure >= 800 & controls$pressure <= 2000)
  if (length(selected) == 0L) {
    invalid <- list(status = rep("invalid-input", n), value = rep(NA_real_, n))
    return(list(wbgt = invalid, tg = invalid, tnwb = invalid, controls = controls))
  }
  result <- tryCatch(
    wbgt::wbgt(
      workload$year[selected], workload$month[selected], workload$day[selected],
      workload$hour[selected], workload$minute[selected], controls$gmt[selected],
      controls$avg[selected], workload$input$latitude_deg_north[selected],
      workload$input$longitude_deg_east[selected],
      workload$input$solar_radiation_w_m2[selected], controls$pressure[selected],
      workload$input$air_temperature_c[selected], workload$relative_humidity[selected],
      workload$input$wind_speed_m_s[selected], controls$zspeed[selected],
      controls$dT[selected], controls$urban[selected]
    ),
    error = function(error) NULL
  )
  if (is.null(result) || !is.list(result)) {
    failed <- list(status = rep("target-error", length(selected)),
                   value = rep(NA_real_, length(selected)))
    return(list(
      wbgt = mdljts_expand_component(failed, selected, n),
      tg = mdljts_expand_component(failed, selected, n),
      tnwb = mdljts_expand_component(failed, selected, n),
      controls = controls
    ))
  }
  status <- result$status
  list(
    wbgt = mdljts_expand_component(
      mdljts_component(result$Twbg, status, length(selected)), selected, n
    ),
    tg = mdljts_expand_component(
      mdljts_component(result$Tg, status, length(selected)), selected, n
    ),
    tnwb = mdljts_expand_component(
      mdljts_component(result$Tnwb, status, length(selected)), selected, n
    ),
    controls = controls
  )
}

mdljts_diagnostics <- function(workload, result) {
  input_path <- tempfile("mdljts-wbgt-diagnostics-input-", fileext = ".csv")
  output_path <- tempfile("mdljts-wbgt-diagnostics-output-", fileext = ".csv")
  on.exit(unlink(c(input_path, output_path)), add = TRUE)
  input <- workload$input
  payload <- data.frame(
    row_id = input$row_id,
    year = workload$year,
    month = workload$month,
    day = workload$day,
    hour = workload$hour,
    minute = workload$minute,
    latitude_deg_north = input$latitude_deg_north,
    longitude_deg_east = input$longitude_deg_east,
    air_temperature_c = input$air_temperature_c,
    relative_humidity_percent = workload$relative_humidity,
    wind_speed_m_s = input$wind_speed_m_s,
    solar_radiation_w_m2 = input$solar_radiation_w_m2,
    pressure_hpa = result$controls$pressure,
    tnwb_status = result$tnwb$status,
    tnwb_c = result$tnwb$value,
    urban = result$controls$urban,
    check.names = FALSE
  )
  write.table(payload, input_path, quote = FALSE, sep = ",", row.names = FALSE, na = "")
  status <- system2(
    "/opt/mdljts-wbgt-diagnostics",
    c(input_path, output_path, sprintf("%.17g", result$controls$zspeed[[1L]]),
      sprintf("%.17g", result$controls$dT[[1L]])),
    stdout = FALSE,
    stderr = FALSE
  )
  if (!identical(status, 0L)) mdljts_fail("diagnostic helper failed")
  diagnostics <- tryCatch(
    read.csv(output_path, stringsAsFactors = FALSE, check.names = FALSE),
    error = function(error) mdljts_fail("diagnostic helper output differs")
  )
  expected <- c(
    "row_id", "relative_humidity_percent", "air_vapour_pressure_hpa",
    "cosine_solar_zenith", "effective_solar_radiation_w_m2",
    "effective_direct_fraction", "effective_wind_speed_m_s",
    "effective_pressure_hpa", "atmospheric_emissivity",
    "wet_bulb_saturation_vapour_pressure_hpa"
  )
  if (!identical(names(diagnostics), expected) || nrow(diagnostics) != nrow(input) ||
      !identical(diagnostics$row_id, input$row_id)) mdljts_fail("diagnostic helper output differs")
  diagnostics$wet_bulb_saturation_vapour_pressure_hpa[result$tnwb$status != "ok"] <- NA_real_
  diagnostics[, expected[-1L], drop = FALSE]
}

mdljts_write_wbgt <- function(stream, cycle, input, component) {
  starts <- seq.int(1L, nrow(input), by = 50000L)
  for (start in starts) {
    ordinals <- seq.int(start, min(start + 49999L, nrow(input)))
    fields <- rep("", length(ordinals))
    ok <- component$status[ordinals] == "ok"
    fields[ok] <- sprintf("%.17g", component$value[ordinals][ok])
    writeLines(
      paste(cycle, input$row_id[ordinals], ordinals, component$status[ordinals], fields, sep = ","),
      stream
    )
  }
}

mdljts_performance <- function(native_use, adapter_revision) {
  args <- commandArgs(trailingOnly = TRUE)
  if (length(args) != 4L) mdljts_fail("expected INPUT OUTPUT_DIR CYCLES RUN_CONFIG")
  cycles <- suppressWarnings(as.integer(args[[3L]]))
  if (is.na(cycles) || cycles < 1L || !dir.exists(args[[2L]]) ||
      !grepl("^sha256:[0-9a-f]{64}$", Sys.getenv("HSB_IMAGE_ID"))) mdljts_fail("invocation differs")
  config_text <- mdljts_config_text(args[[4L]], native_use)
  workload <- mdljts_read_input(args[[1L]], native_use, mdljts_auto_terrain(config_text))
  results_path <- file.path(args[[2L]], "results.csv")
  stream <- file(results_path, open = "wt", encoding = "UTF-8")
  on.exit(try(close(stream), silent = TRUE), add = TRUE)
  writeLines("cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c", stream)
  duration <- 0
  for (cycle in seq_len(cycles)) {
    started <- proc.time()[["elapsed"]]
    result <- mdljts_call(workload, native_use, config_text)
    duration <- duration + (proc.time()[["elapsed"]] - started) * 1e9
    mdljts_write_wbgt(stream, cycle, workload$input, result$wbgt)
  }
  close(stream)
  digest <- strsplit(system2("sha256sum", results_path, stdout = TRUE), "[[:space:]]+")[[1L]][[1L]]
  config_digest <- strsplit(system2("sha256sum", args[[4L]], stdout = TRUE), "[[:space:]]+")[[1L]][[1L]]
  manifest <- sprintf(
    paste0("{\"adapter_revision\":\"%s\",\"compute_duration_ns\":%.0f,\"cycles\":%d,",
      "\"format_version\":1,\"image_id\":\"%s\",\"operation_id\":\"liljegren-outdoor-wbgt-v1\",",
      "\"result_rows\":%d,\"results_sha256\":\"%s\",\"run_configuration_sha256\":\"%s\",",
      "\"target_commit\":\"cd672a886880b67f3f27bdbf75038d8f7ff0bac2\",",
      "\"target_id\":\"mdljts-wbgt\",\"target_version\":\"%s\"}\n"),
    adapter_revision, duration, cycles, Sys.getenv("HSB_IMAGE_ID"), nrow(workload$input) * cycles,
    digest, config_digest, as.character(utils::packageVersion("wbgt"))
  )
  writeChar(manifest, file.path(args[[2L]], "adapter-report.json"), eos = NULL, useBytes = TRUE)
}
