# SPDX-License-Identifier: Apache-2.0
# Packaged in-target R decomposition adapter.

fail <- function(message) {
  writeLines(paste0("decomposition-adapter-error: ", message), stderr())
  quit(status = 2L)
}

args <- commandArgs(trailingOnly = TRUE)
if (length(args) != 5L) fail("expected INPUT OUTPUT CYCLES TARGET CONFIG")
input_path <- args[[1L]]
output_path <- args[[2L]]
cycles <- suppressWarnings(as.integer(args[[3L]]))
target <- args[[4L]]
config_text <- paste(readLines(args[[5L]], warn = FALSE), collapse = "")
native_use <- grepl('"mode":"native-use"', config_text, fixed = TRUE)
component_evidence_setting <- Sys.getenv("HSB_COMPONENT_EVIDENCE", "1")
if (!component_evidence_setting %in% c("0", "1")) fail("component evidence setting is invalid")
component_evidence <- component_evidence_setting == "1"
result_layout <- Sys.getenv("HSB_RESULT_LAYOUT", "")
if (!result_layout %in% c("comparison", "evidence") ||
    (result_layout == "evidence") != component_evidence) fail("result layout and evidence setting differ")
if (is.na(cycles) || cycles <= 0L) fail("cycles must be a positive integer")
if (!target %in% c("heatstress", "heatstress-r", "meteor")) fail("unsupported target")

expected <- c(
  "row_id", "air_temperature_c", "dew_point_c", "wind_speed_m_s",
  "solar_radiation_w_m2", "timestamp_utc", "longitude_deg_east",
  "latitude_deg_north", "pressure_hpa", "direct_fraction"
)
input <- read.csv(input_path, stringsAsFactors = FALSE, check.names = FALSE)
if (!identical(names(input), expected) || nrow(input) == 0L) fail("input differs")
timestamps <- as.POSIXct(
  input$timestamp_utc,
  format = "%Y-%m-%dT%H:%M:%SZ",
  tz = "UTC"
)
if (anyNA(timestamps)) fail("timestamp is malformed")

status_of <- function(value, error = FALSE) {
  if (error) return("target-error")
  if (is.na(value)) return("non-convergent")
  if (!is.finite(value)) return("non-finite")
  "ok"
}

field <- function(value, status) {
  if (status == "ok") sprintf("%.17g", value) else ""
}

write_row <- function(stream, cycle, ordinal, globe, wet, wbgt, error = FALSE) {
  statuses <- c(
    status_of(globe, error),
    status_of(wet, error),
    status_of(wbgt, error)
  )
  values <- c(
    field(globe, statuses[[1L]]),
    field(wet, statuses[[2L]]),
    field(wbgt, statuses[[3L]])
  )
  pre <- if (component_evidence) preprocess(ordinal, wet) else numeric(0L)
  writeLines(
    paste(
      c(
        cycle, input$row_id[[ordinal]], ordinal,
        statuses[[3L]], values[[3L]], statuses[[1L]], values[[1L]],
        statuses[[2L]], values[[2L]],
        vapply(pre, function(value) {
          if (is.na(value)) "" else sprintf("%.17g", value)
        }, character(1L))
      ),
      collapse = ","
    ),
    stream
  )
}

stream <- file(output_path, open = "wt", encoding = "UTF-8")
on.exit(close(stream), add = TRUE)
writeLines(
  paste(
    c(
      "cycle_ordinal", "row_id", "row_ordinal",
      "wbgt_status", "wbgt_c",
      "tg_status", "tg_c",
      "tnwb_status", "tnwb_c",
      if (component_evidence) c(
        "relative_humidity_percent", "air_vapour_pressure_hpa",
        "cosine_solar_zenith", "effective_solar_radiation_w_m2",
        "effective_direct_fraction", "effective_wind_speed_m_s",
        "effective_pressure_hpa", "atmospheric_emissivity",
        "wet_bulb_saturation_vapour_pressure_hpa"
      )
    ),
    collapse = ","
  ),
  stream
)

if (target == "heatstress") {
  suppressPackageStartupMessages(library(HeatStress))
  if (component_evidence) {
    namespace <- asNamespace("HeatStress")
    humidity <- dewp2hurs(input$air_temperature_c, input$dew_point_c)
    zenith <- vapply(seq_len(nrow(input)), function(ordinal) {
      calZenith(
        timestamps[ordinal],
        input$longitude_deg_east[[ordinal]],
        input$latitude_deg_north[[ordinal]],
        TRUE
      ) * pi / 180
    }, numeric(1L))
    sanitized <- lapply(seq_len(nrow(input)), function(ordinal) {
      angle <- zenith[[ordinal]]
      radiation <- input$solar_radiation_w_m2[[ordinal]]
      if (angle <= 0) angle <- 1e-10
      if (radiation > 0 && angle > 1.57) angle <- 1.57
      if (radiation > 15 && angle > 1.54) angle <- 1.54
      if (radiation > 900 && angle > 1.52) angle <- 1.52
      if (radiation < 10 && angle == 1.57) radiation <- 0
      c(angle, radiation)
    })
    preprocess <- function(ordinal, wet) {
      rh <- humidity[[ordinal]]
      pressure <- 1010
      air_k <- input$air_temperature_c[[ordinal]] + 273.15
      eair <- rh / 100 * get("esat", namespace)(air_k)
      c(
        rh,
        eair,
        cos(sanitized[[ordinal]][[1L]]),
        sanitized[[ordinal]][[2L]],
        0.8,
        max(input$wind_speed_m_s[[ordinal]], 0.1),
        pressure,
        get("emis_atm", namespace)(air_k, rh / 100),
        if (is.na(wet)) NA_real_ else get("esat", namespace)(wet + 273.15)
      )
    }
  }
  for (cycle in seq_len(cycles)) {
    for (ordinal in seq_len(nrow(input))) {
      result <- tryCatch(
        wbgt.Liljegren(
          tas = input$air_temperature_c[[ordinal]],
          dewp = input$dew_point_c[[ordinal]],
          wind = input$wind_speed_m_s[[ordinal]],
          radiation = input$solar_radiation_w_m2[[ordinal]],
          dates = timestamps[ordinal],
          lon = input$longitude_deg_east[[ordinal]],
          lat = input$latitude_deg_north[[ordinal]],
          tolerance = 1e-4,
          noNAs = TRUE,
          swap = FALSE,
          hour = TRUE
        ),
        error = function(error) NULL
      )
      if (is.null(result)) {
        write_row(stream, cycle, ordinal, NA_real_, NA_real_, NA_real_, TRUE)
      } else {
        write_row(stream, cycle, ordinal, result$Tg[[1L]], result$Tnwb[[1L]], result$data[[1L]])
      }
    }
  }
} else if (target == "heatstress-r") {
  suppressPackageStartupMessages(library(HeatStressR))
  surface_albedo <- if (native_use) 0.45 else 0.4
  globe_diameter <- if (native_use) 0.0508 else 0.05
  minimum_wind <- if (native_use) 0.13 else 0.1
  if (component_evidence) {
    namespace <- asNamespace("HeatStressR")
    humidity <- dewp2hurs(input$air_temperature_c, input$dew_point_c)
    zenith <- get("calculate_liljegren_zenith", namespace)(
      timestamps,
      input$longitude_deg_east,
      input$latitude_deg_north,
      TRUE
    )
    sanitized <- lapply(seq_len(nrow(input)), function(ordinal) {
      angle <- zenith[[ordinal]]
      radiation <- input$solar_radiation_w_m2[[ordinal]]
      if (angle <= 0) angle <- 1e-10
      if (radiation > 0 && angle > 1.57) angle <- 1.57
      if (radiation > 15 && angle > 1.54) angle <- 1.54
      if (radiation > 900 && angle > 1.52) angle <- 1.52
      if (radiation < 10 && angle == 1.57) radiation <- 0
      c(angle, radiation)
    })
    preprocess <- function(ordinal, wet) {
      rh <- humidity[[ordinal]]
      pressure <- input$pressure_hpa[[ordinal]]
      air_k <- input$air_temperature_c[[ordinal]] + 273.15
      eair <- rh / 100 * get("esat", namespace)(air_k)
      c(
        rh,
        eair,
        cos(sanitized[[ordinal]][[1L]]),
        sanitized[[ordinal]][[2L]],
        input$direct_fraction[[ordinal]],
        max(input$wind_speed_m_s[[ordinal]], minimum_wind),
        pressure,
        get("emis_atm", namespace)(air_k, rh / 100),
        if (is.na(wet)) NA_real_ else get("esat", namespace)(wet + 273.15)
      )
    }
  }
  for (cycle in seq_len(cycles)) {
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
      surface_albedo = surface_albedo,
      globe_diameter = globe_diameter,
      min_wind_speed = minimum_wind,
      workers = 1L,
      solar_time = "timestamp",
      direct_fraction = input$direct_fraction
    )
    for (ordinal in seq_len(nrow(input))) {
      write_row(
        stream, cycle, ordinal,
        result$Tg[[ordinal]], result$Tnwb[[ordinal]], result$data[[ordinal]]
      )
    }
  }
} else {
  suppressPackageStartupMessages(library(meteor))
  dates <- as.Date(timestamps, tz = "UTC")
  humidity <- 100 * meteor::SVP(input$dew_point_c) / meteor::SVP(input$air_temperature_c)
  years <- as.integer(format(dates, "%Y"))
  days <- as.integer(format(dates, "%j"))
  if (component_evidence) {
    zenith <- vapply(seq_len(nrow(input)), function(ordinal) {
      year <- years[[ordinal]]
      doy <- days[[ordinal]]
      days_per_year <- if ((year %% 400L == 0L) || (year %% 4L == 0L)) 366 else 365
      gamma <- 2 * pi * ((doy - 1 + 12 / 24) / days_per_year)
      declination <- 0.006918 - 0.399912 * cos(gamma) + 0.070257 * sin(gamma) -
        0.006758 * cos(2 * gamma) + 0.000907 * sin(2 * gamma) -
        0.002697 * cos(3 * gamma) + 0.00148 * sin(3 * gamma)
      latitude <- input$latitude_deg_north[[ordinal]] * pi / 180
      acos(max(-1, min(1, sin(latitude) * sin(declination) + cos(latitude) * cos(declination))))
    }, numeric(1L))
    sanitized <- lapply(seq_len(nrow(input)), function(ordinal) {
      angle <- zenith[[ordinal]]
      radiation <- input$solar_radiation_w_m2[[ordinal]]
      if (radiation > 0 && angle > 1.57) angle <- 1.57
      if (radiation > 15 && angle > 1.54) angle <- 1.54
      if (radiation > 900 && angle > 1.52) angle <- 1.52
      if (radiation < 10 && angle == 1.57) radiation <- 0
      c(angle, radiation)
    })
    esat <- function(value_c) {
      1.004 * 6.1121 * exp(17.502 * value_c / (value_c + 240.97))
    }
    preprocess <- function(ordinal, wet) {
      rh <- humidity[[ordinal]]
      air_vapour <- rh / 100 * esat(input$air_temperature_c[[ordinal]])
      c(
        rh,
        air_vapour,
        cos(sanitized[[ordinal]][[1L]]),
        sanitized[[ordinal]][[2L]],
        0.8,
        max(input$wind_speed_m_s[[ordinal]], 0.1),
        1010,
        0.575 * air_vapour^0.143,
        if (is.na(wet)) NA_real_ else esat(wet)
      )
    }
  }
  compute <- function(operation) {
    values <- rep(NA_real_, nrow(input))
    for (latitude in unique(input$latitude_deg_north)) {
      indices <- which(input$latitude_deg_north == latitude)
      workload <- data.frame(
        date = dates[indices],
        temp = input$air_temperature_c[indices],
        rhum = humidity[indices],
        wind = input$wind_speed_m_s[indices],
        srad = input$solar_radiation_w_m2[indices]
      )
      values[indices] <- operation(workload, latitude = latitude)
    }
    values
  }
  for (cycle in seq_len(cycles)) {
    globe <- compute(meteor::Tg)
    wet <- compute(meteor::Tnwb)
    wbgt <- compute(meteor::WBGT)
    for (ordinal in seq_len(nrow(input))) {
      write_row(stream, cycle, ordinal, globe[[ordinal]], wet[[ordinal]], wbgt[[ordinal]])
    }
  }
}
