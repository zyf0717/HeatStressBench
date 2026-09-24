# HeatStress returns WBGT and both components from one public call.
# Performance timers cover upstream batch/scalar calls only.
TARGET_ID <- "heatstress"

COMPONENT_CHUNK_ROWS <- 49152L
MAX_CELL_BATCH_ROWS <- 24L

heatstress_public_call <- function(input, timestamps, rows) {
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

heatstress_valid_result <- function(result, size) {
  is.list(result) && all(vapply(c("data", "Tg", "Tnwb"), function(name) {
    is.numeric(result[[name]]) && length(result[[name]]) == size
  }, logical(1L)))
}

calculate_heatstress <- function(input, timestamps, rows) {
  n <- length(rows)
  values <- list(data = rep(NA_real_, n), Tg = rep(NA_real_, n), Tnwb = rep(NA_real_, n))
  errors <- rep(TRUE, n)
  compute_duration_ns <- 0
  coordinate_key <- paste(
    sprintf("%a", input$longitude_deg_east[rows]),
    sprintf("%a", input$latitude_deg_north[rows]),
    sep = "\034"
  )
  for (positions in split(seq_len(n), coordinate_key)) {
    for (batch in split(positions, ceiling(seq_along(positions) / MAX_CELL_BATCH_ROWS))) {
      ordinals <- rows[batch]
      started <- proc.time()[["elapsed"]]
      result <- tryCatch(heatstress_public_call(input, timestamps, ordinals),
                         error = function(error) NULL)
      compute_duration_ns <- compute_duration_ns + (proc.time()[["elapsed"]] - started) * 1e9
      if (heatstress_valid_result(result, length(batch))) {
        for (name in names(values)) values[[name]][batch] <- result[[name]]
        errors[batch] <- FALSE
      } else {
        for (position in batch) {
          started <- proc.time()[["elapsed"]]
          scalar <- tryCatch(heatstress_public_call(input, timestamps, rows[position]),
                             error = function(error) NULL)
          compute_duration_ns <- compute_duration_ns +
            (proc.time()[["elapsed"]] - started) * 1e9
          if (heatstress_valid_result(scalar, 1L)) {
            for (name in names(values)) values[[name]][[position]] <- scalar[[name]][[1L]]
            errors[[position]] <- FALSE
          }
        }
      }
    }
  }
  c(values, list(errors = errors, duration = compute_duration_ns))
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
    values <- rep(NA_real_, nrow(input))
    errors <- rep(FALSE, nrow(input))
    for (start in seq.int(1L, nrow(input), by = COMPONENT_CHUNK_ROWS)) {
      ordinals <- seq.int(start, min(start + COMPONENT_CHUNK_ROWS - 1L, nrow(input)))
      result <- calculate_heatstress(input, timestamps, ordinals)
      values[ordinals] <- result$data
      errors[ordinals] <- result$errors
      compute_duration_ns <- compute_duration_ns + result$duration
    }
    list(wbgt = component(values, errors), duration = compute_duration_ns)
  }
  components <- function(emit) {
    for (start in seq.int(1L, nrow(input), by = COMPONENT_CHUNK_ROWS)) {
      ordinals <- seq.int(start, min(start + COMPONENT_CHUNK_ROWS - 1L, nrow(input)))
      result <- calculate_heatstress(input, timestamps, ordinals)
      emit(ordinals, component_result(result$Tg, result$Tnwb, result$data, result$errors,
           if (component_evidence) preprocess else NULL))
    }
  }
  metadata <- sprintf('"target_commit":"f77a263ba6820a79b7092518ff4376c787ac45b2","target_version":"%s"',
                      as.character(utils::packageVersion("HeatStress")))
  if (!native_use) metadata <- paste0(metadata, sprintf(',"runtime":"R %s"', getRversion()))
  list(row_ids = input$row_id, performance = performance, components = components, metadata = metadata)
}
