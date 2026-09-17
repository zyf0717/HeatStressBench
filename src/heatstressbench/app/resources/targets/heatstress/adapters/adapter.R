# SPDX-License-Identifier: Apache-2.0
# HeatStress owns fixed-control preparation, public-API batching and component
# geometry reuse. Performance timers cover upstream batch/scalar calls only.
TARGET_ID <- "heatstress"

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

prepare <- function(input_path, config_path, config_text, native_use, purpose) {
  suppressPackageStartupMessages(library(HeatStress))
  workload <- read_workload(input_path, purpose == "performance")
  input <- workload$input
  timestamps <- workload$timestamps
  component_evidence <- purpose == "decomposition"
  if (purpose == "performance" && (
      any(format(timestamps, "%M:%S", tz = "UTC") != "00:00") ||
      any(input$pressure_hpa != 1010) || any(input$direct_fraction != 0.8))) {
    fail("fixed input capability differs")
  }
  # Public-API batching is irrelevant to the bounded component path.
  if (purpose == "performance") {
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
  }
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
  performance <- function() {
    compute_duration_ns <- 0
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
    list(wbgt = list(value = values, status = statuses), duration = compute_duration_ns)
  }
  components <- function(emit) {
    for (start in seq.int(1L, nrow(input), by = COMPONENT_CHUNK_ROWS)) {
      ordinals <- seq.int(start, min(start + COMPONENT_CHUNK_ROWS - 1L, nrow(input)))
      plan <- prepare_heatstress_components(input, timestamps, ordinals)
      result <- calculate_heatstress_components(input, timestamps, plan)
      emit(ordinals, component_result(result$globe, result$wet, result$data, result$errors,
           if (component_evidence) preprocess else NULL))
    }
  }
  metadata <- sprintf('"target_commit":"f77a263ba6820a79b7092518ff4376c787ac45b2","target_version":"%s"',
                      as.character(utils::packageVersion("HeatStress")))
  if (!native_use) metadata <- paste0(metadata, sprintf(',"runtime":"R %s"', getRversion()))
  list(row_ids = input$row_id, performance = performance, components = components, metadata = metadata)
}
