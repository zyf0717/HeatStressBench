# SPDX-License-Identifier: Apache-2.0
# HeatStressR preserves distinct canonical/native geometry and wind defaults.
# Comparison/decomposition use the components returned by the same batch call.
TARGET_ID <- "heatstress-r"

prepare <- function(input_path, config_path, config_text, native_use, purpose) {
  workload <- read_workload(input_path, purpose == "performance")
  input <- workload$input
  timestamps <- workload$timestamps
  component_evidence <- purpose == "decomposition"
  decomposition <- grepl('"schema_id":"hsb-wbgt-decomposition-sweep-v2"', config_text, fixed = TRUE)
  if (purpose == "performance" && !native_use && (
      any(format(timestamps, "%M:%S", tz = "UTC") != "00:00") ||
      (!decomposition && (any(input$pressure_hpa != 1010) || any(input$direct_fraction != 0.8))))) {
    fail("input violates common configuration")
  }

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
  calculate <- function() {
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
    result
  }
  performance <- function() {
    started <- proc.time()[["elapsed"]]
    result <- calculate()
    duration <- (proc.time()[["elapsed"]] - started) * 1e9
    list(wbgt = component(result$data), duration = duration)
  }
  components <- function(emit) {
    result <- calculate()
    emit(seq_len(nrow(input)), component_result(result$Tg, result$Tnwb, result$data,
         evidence = if (component_evidence) preprocess else NULL))
  }
  metadata <- sprintf('"target_version":"%s"', as.character(utils::packageVersion("HeatStressR")))
  if (!native_use) metadata <- paste0(metadata, sprintf(',"runtime":"R %s"', getRversion()))
  list(row_ids = input$row_id, performance = performance, components = components, metadata = metadata)
}
