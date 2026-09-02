# SPDX-License-Identifier: GPL-3.0-only

prepare_heatstress_performance <- function(input, timestamps) {
  coordinate_ok <-
    is.finite(input$longitude_deg_east) &
    input$longitude_deg_east >= -180 &
    input$longitude_deg_east <= 180 &
    is.finite(input$latitude_deg_north) &
    input$latitude_deg_north >= -90 &
    input$latitude_deg_north <= 90
  weather_present <- !is.na(
    input$air_temperature_c +
    input$dew_point_c +
    input$wind_speed_m_s +
    input$solar_radiation_w_m2
  )
  active_rows <- which(coordinate_ok & weather_present)
  geometry_key <- paste(
    sprintf("%.0f", as.numeric(timestamps[active_rows])),
    sprintf("%a", input$latitude_deg_north[active_rows]),
    sep = "\034"
  )
  unique_key <- !duplicated(geometry_key)
  geometry_keys <- geometry_key[unique_key]
  list(
    active_rows = active_rows,
    coordinate_ok = coordinate_ok,
    geometry_index = match(geometry_key, geometry_keys),
    representative_rows = active_rows[unique_key]
  )
}

calculate_heatstress_performance <- function(input, timestamps, plan) {
  row_count <- nrow(input)
  air <- input$air_temperature_c
  dew <- input$dew_point_c
  wind <- input$wind_speed_m_s
  radiation <- input$solar_radiation_w_m2
  wind[wind < 0] <- 0
  radiation[radiation < 0] <- 0
  above_air <- (dew - air) > 1e-4
  dew[which(above_air)] <- air[which(above_air)]
  humidity <- dewp2hurs(air, dew)

  geometry <- rep(NA_real_, length(plan$representative_rows))
  geometry_errors <- rep(FALSE, length(geometry))
  for (index in seq_along(plan$representative_rows)) {
    row <- plan$representative_rows[[index]]
    angle <- tryCatch(
      calZenith(
        timestamps[row],
        input$longitude_deg_east[[row]],
        input$latitude_deg_north[[row]],
        TRUE
      ) * pi / 180,
      error = function(error) NULL
    )
    if (!is.null(angle) && length(angle) == 1L) {
      geometry[[index]] <- angle
    } else {
      geometry_errors[[index]] <- TRUE
    }
  }

  globe <- rep(NA_real_, row_count)
  wet <- rep(NA_real_, row_count)
  errors <- !plan$coordinate_ok
  for (index in seq_along(plan$active_rows)) {
    row <- plan$active_rows[[index]]
    geometry_index <- plan$geometry_index[[index]]
    if (geometry_errors[[geometry_index]]) {
      errors[[row]] <- TRUE
      next
    }
    result <- tryCatch(
      c(
        globe = fTg(
          air[[row]], humidity[[row]], 1010, wind[[row]], 0.1,
          radiation[[row]], 0.8, geometry[[geometry_index]], tolerance = 1e-4
        ),
        wet = fTnwb(
          air[[row]], dew[[row]], humidity[[row]], 1010, wind[[row]], 0.1,
          radiation[[row]], 0.8, geometry[[geometry_index]], tolerance = 1e-4
        )
      ),
      error = function(error) NULL
    )
    if (!is.null(result) && length(result) == 2L) {
      globe[[row]] <- result[["globe"]]
      wet[[row]] <- result[["wet"]]
    } else {
      errors[[row]] <- TRUE
    }
  }
  list(
    data = 0.7 * wet + 0.2 * globe + 0.1 * air,
    errors = errors,
    geometry_evaluations = length(geometry)
  )
}
