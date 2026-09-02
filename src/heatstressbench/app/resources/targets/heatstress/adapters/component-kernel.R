# SPDX-License-Identifier: GPL-3.0-only

COMPONENT_CHUNK_ROWS <- 49152L

prepare_heatstress_components <- function(
  input,
  timestamps,
  rows = seq_len(nrow(input))
) {
  coordinate_ok <-
    is.finite(input$longitude_deg_east[rows]) &
    input$longitude_deg_east[rows] >= -180 &
    input$longitude_deg_east[rows] <= 180 &
    is.finite(input$latitude_deg_north[rows]) &
    input$latitude_deg_north[rows] >= -90 &
    input$latitude_deg_north[rows] <= 90
  weather_present <- !is.na(
    input$air_temperature_c[rows] +
    input$dew_point_c[rows] +
    input$wind_speed_m_s[rows] +
    input$solar_radiation_w_m2[rows]
  )
  active_positions <- which(coordinate_ok & weather_present)
  active_rows <- rows[active_positions]
  geometry_key <- paste(
    sprintf("%.0f", as.numeric(timestamps[active_rows])),
    sprintf("%a", input$latitude_deg_north[active_rows]),
    sep = "\034"
  )
  unique_key <- !duplicated(geometry_key)
  geometry_keys <- geometry_key[unique_key]
  list(
    rows = rows,
    active_positions = active_positions,
    coordinate_ok = coordinate_ok,
    geometry_index = match(geometry_key, geometry_keys),
    representative_positions = active_positions[unique_key]
  )
}

calculate_heatstress_components <- function(input, timestamps, plan) {
  rows <- plan$rows
  air <- input$air_temperature_c[rows]
  dew <- input$dew_point_c[rows]
  wind <- input$wind_speed_m_s[rows]
  radiation <- input$solar_radiation_w_m2[rows]
  wind[wind < 0] <- 0
  radiation[radiation < 0] <- 0
  above_air <- (dew - air) > 1e-4
  dew[which(above_air)] <- air[which(above_air)]
  humidity <- dewp2hurs(air, dew)

  geometry <- rep(NA_real_, length(plan$representative_positions))
  geometry_errors <- rep(FALSE, length(geometry))
  for (index in seq_along(plan$representative_positions)) {
    position <- plan$representative_positions[[index]]
    row <- rows[[position]]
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

  globe <- rep(NA_real_, length(rows))
  wet <- rep(NA_real_, length(rows))
  errors <- !plan$coordinate_ok
  for (index in seq_along(plan$active_positions)) {
    position <- plan$active_positions[[index]]
    geometry_index <- plan$geometry_index[[index]]
    if (geometry_errors[[geometry_index]]) {
      errors[[position]] <- TRUE
      next
    }
    result <- tryCatch(
      c(
        globe = fTg(
          air[[position]], humidity[[position]], 1010, wind[[position]], 0.1,
          radiation[[position]], 0.8, geometry[[geometry_index]], tolerance = 1e-4
        ),
        wet = fTnwb(
          air[[position]], dew[[position]], humidity[[position]], 1010, wind[[position]], 0.1,
          radiation[[position]], 0.8, geometry[[geometry_index]], tolerance = 1e-4
        )
      ),
      error = function(error) NULL
    )
    if (!is.null(result) && length(result) == 2L) {
      globe[[position]] <- result[["globe"]]
      wet[[position]] <- result[["wet"]]
    } else {
      errors[[position]] <- TRUE
    }
  }
  list(
    globe = globe,
    wet = wet,
    data = 0.7 * wet + 0.2 * globe + 0.1 * air,
    errors = errors,
    geometry_evaluations = length(geometry)
  )
}
