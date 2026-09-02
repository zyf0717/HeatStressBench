# SPDX-License-Identifier: GPL-3.0-only

suppressPackageStartupMessages(library(HeatStress))
source("/opt/component-kernel.R", local = TRUE)

timestamps <- rep(
  as.POSIXct("2025-03-20T00:00:00Z", format = "%Y-%m-%dT%H:%M:%SZ", tz = "UTC") +
    (0:3) * 3600,
  6L
)
input <- data.frame(
  air_temperature_c = 25 + sin(seq_len(24L) / 10),
  dew_point_c = 20 + sin(seq_len(24L) / 10),
  wind_speed_m_s = rep(c(0, 2, 5), each = 8L),
  solar_radiation_w_m2 = rep(c(0, 200, 800), each = 8L),
  longitude_deg_east = rep(c(-120, 0, 120), each = 8L),
  latitude_deg_north = rep(rep(c(-20, 20), each = 4L), 3L)
)
expected <- lapply(seq_len(nrow(input)), function(row) {
  HeatStress::wbgt.Liljegren(
    tas = input$air_temperature_c[[row]],
    dewp = input$dew_point_c[[row]],
    wind = input$wind_speed_m_s[[row]],
    radiation = input$solar_radiation_w_m2[[row]],
    dates = timestamps[row],
    lon = input$longitude_deg_east[[row]],
    lat = input$latitude_deg_north[[row]],
    tolerance = 1e-4,
    noNAs = TRUE,
    swap = FALSE,
    hour = TRUE
  )
})
expected_globe <- vapply(expected, function(result) result$Tg[[1L]], numeric(1L))
expected_wet <- vapply(expected, function(result) result$Tnwb[[1L]], numeric(1L))
expected_data <- vapply(expected, function(result) result$data[[1L]], numeric(1L))

native_cal_zenith <- HeatStress::calZenith
geometry_calls <- 0L
calZenith <- function(...) {
  geometry_calls <<- geometry_calls + 1L
  native_cal_zenith(...)
}
plan <- prepare_heatstress_components(input, timestamps)
actual <- calculate_heatstress_components(input, timestamps, plan)
stopifnot(
  identical(expected_globe, actual$globe),
  identical(expected_wet, actual$wet),
  identical(expected_data, actual$data),
  identical(actual$errors, rep(FALSE, nrow(input))),
  actual$geometry_evaluations == 8L,
  geometry_calls == 8L
)

chunked_data <- rep(NA_real_, nrow(input))
chunked_globe <- rep(NA_real_, nrow(input))
chunked_wet <- rep(NA_real_, nrow(input))
chunked_errors <- rep(FALSE, nrow(input))
chunked_geometry_evaluations <- 0L
geometry_calls <- 0L
for (start in seq.int(1L, nrow(input), by = 7L)) {
  rows <- seq.int(start, min(start + 6L, nrow(input)))
  chunk <- calculate_heatstress_components(
    input,
    timestamps,
    prepare_heatstress_components(input, timestamps, rows)
  )
  chunked_globe[rows] <- chunk$globe
  chunked_wet[rows] <- chunk$wet
  chunked_data[rows] <- chunk$data
  chunked_errors[rows] <- chunk$errors
  chunked_geometry_evaluations <-
    chunked_geometry_evaluations + chunk$geometry_evaluations
}
stopifnot(
  identical(expected_globe, chunked_globe),
  identical(expected_wet, chunked_wet),
  identical(expected_data, chunked_data),
  identical(chunked_errors, rep(FALSE, nrow(input))),
  chunked_geometry_evaluations == 24L,
  geometry_calls == 24L
)

edge_input <- data.frame(
  air_temperature_c = c(25, NA, 25, 25, 25, 25, 25),
  dew_point_c = c(20, 20, 20, 20, 25.00001, 27, 20),
  wind_speed_m_s = c(2, 2, 2, 2, 2, 2, -1),
  solar_radiation_w_m2 = c(500, 500, 500, 500, 500, 500, -2),
  longitude_deg_east = c(0, 0, 181, 0, 0, 0, 0),
  latitude_deg_north = c(10, 10, 10, 91, 10, 10, 10)
)
edge_timestamps <- rep(timestamps[[1L]], nrow(edge_input))
expected_edge <- lapply(seq_len(nrow(edge_input)), function(row) {
  tryCatch(
    HeatStress::wbgt.Liljegren(
      tas = edge_input$air_temperature_c[[row]],
      dewp = edge_input$dew_point_c[[row]],
      wind = edge_input$wind_speed_m_s[[row]],
      radiation = edge_input$solar_radiation_w_m2[[row]],
      dates = edge_timestamps[row],
      lon = edge_input$longitude_deg_east[[row]],
      lat = edge_input$latitude_deg_north[[row]],
      tolerance = 1e-4,
      noNAs = TRUE,
      swap = FALSE,
      hour = TRUE
    )$data[[1L]],
    error = function(error) "target-error"
  )
})
actual_edge <- calculate_heatstress_components(
  edge_input,
  edge_timestamps,
  prepare_heatstress_components(edge_input, edge_timestamps)
)
expected_status <- vapply(expected_edge, function(value) {
  if (is.character(value)) {
    "target-error"
  } else if (is.na(value)) {
    "non-convergent"
  } else if (is.finite(value)) {
    "ok"
  } else {
    "non-finite"
  }
}, character(1L))
actual_status <- ifelse(
  actual_edge$errors,
  "target-error",
  ifelse(
    is.na(actual_edge$data),
    "non-convergent",
    ifelse(is.finite(actual_edge$data), "ok", "non-finite")
  )
)
expected_values <- vapply(expected_edge, function(value) {
  if (is.character(value)) NA_real_ else value
}, numeric(1L))
comparable <- !actual_edge$errors
stopifnot(
  identical(expected_status, actual_status),
  identical(expected_values[comparable], actual_edge$data[comparable])
)
