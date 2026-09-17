# SPDX-License-Identifier: Apache-2.0
# Meteor consumes daily geometry and groups upstream calls by latitude.
# Performance uses WBGT; components use Tg and Tnwb with the qualified composition.
TARGET_ID <- "meteor"

prepare <- function(input_path, config_path, config_text, native_use, purpose) {
  suppressPackageStartupMessages(library(meteor))
  workload <- read_workload(input_path, purpose == "performance")
  input <- workload$input
  timestamps <- workload$timestamps
  dates <- as.Date(timestamps, tz = "UTC")
  component_evidence <- purpose == "decomposition"
  if (purpose == "performance") {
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
  } else humidity <- 100 * meteor::SVP(input$dew_point_c) / meteor::SVP(input$air_temperature_c)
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
  performance <- function() {
    started <- proc.time()[["elapsed"]]
    values <- tryCatch(compute(meteor::WBGT), error = function(error) fail(conditionMessage(error)))
    duration <- (proc.time()[["elapsed"]] - started) * 1e9
    list(wbgt = component(values), duration = duration)
  }
  components <- function(emit) {
    globe <- compute(meteor::Tg)
    wet <- compute(meteor::Tnwb)
    wbgt <- 0.7 * wet + 0.2 * globe + 0.1 * input$air_temperature_c
    emit(seq_len(nrow(input)), component_result(globe, wet, wbgt,
         evidence = if (component_evidence) preprocess else NULL))
  }
  metadata <- if (purpose == "performance") sprintf(
    '"runtime":"R %s","runtime_package_version":"%s","target_version":"%s"',
    getRversion(), actual_version, expected_version) else ""
  list(row_ids = input$row_id, performance = performance, components = components, metadata = metadata)
}
