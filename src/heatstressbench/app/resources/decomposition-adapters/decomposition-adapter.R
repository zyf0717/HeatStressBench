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
if (!target %in% c("heatstress", "heatstress-r", "mdljts-wbgt", "meteor")) fail("unsupported target")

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

SERIALIZATION_CHUNK_ROWS <- 50000L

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

write_rows <- function(stream, cycle, ordinals, globe, wet, wbgt, errors = FALSE) {
  globe_status <- statuses_of(globe, errors)
  wet_status <- statuses_of(wet, errors)
  wbgt_status <- statuses_of(wbgt, errors)
  columns <- list(
    rep(cycle, length(ordinals)), input$row_id[ordinals], ordinals,
    wbgt_status, fields_of(wbgt, wbgt_status),
    globe_status, fields_of(globe, globe_status),
    wet_status, fields_of(wet, wet_status)
  )
  if (component_evidence) {
    precomponents <- t(vapply(
      seq_along(ordinals),
      function(index) preprocess(ordinals[[index]], wet[[index]]),
      numeric(9L)
    ))
    columns <- c(columns, lapply(seq_len(ncol(precomponents)), function(index) {
      values <- precomponents[, index]
      fields <- rep("", length(values))
      present <- !is.na(values)
      fields[present] <- sprintf("%.17g", values[present])
      fields
    }))
  }
  writeLines(do.call(paste, c(columns, sep = ",")), stream)
}

write_cycle <- function(stream, cycle, globe, wet, wbgt, errors = FALSE) {
  errors <- rep_len(errors, nrow(input))
  starts <- seq.int(1L, nrow(input), by = SERIALIZATION_CHUNK_ROWS)
  for (start in starts) {
    ordinals <- seq.int(start, min(start + SERIALIZATION_CHUNK_ROWS - 1L, nrow(input)))
    write_rows(
      stream, cycle, ordinals,
      globe[ordinals], wet[ordinals], wbgt[ordinals], errors[ordinals]
    )
  }
}

write_mdljts_cycle <- function(stream, cycle, input, result, diagnostics = NULL) {
  starts <- seq.int(1L, nrow(input), by = SERIALIZATION_CHUNK_ROWS)
  fields_of_component <- function(component, ordinals) {
    fields <- rep("", length(ordinals))
    ok <- component$status[ordinals] == "ok"
    fields[ok] <- sprintf("%.17g", component$value[ordinals][ok])
    list(component$status[ordinals], fields)
  }
  for (start in starts) {
    ordinals <- seq.int(start, min(start + SERIALIZATION_CHUNK_ROWS - 1L, nrow(input)))
    wbgt <- fields_of_component(result$wbgt, ordinals)
    globe <- fields_of_component(result$tg, ordinals)
    wet <- fields_of_component(result$tnwb, ordinals)
    columns <- list(
      rep(cycle, length(ordinals)), input$row_id[ordinals], ordinals,
      wbgt[[1L]], wbgt[[2L]], globe[[1L]], globe[[2L]], wet[[1L]], wet[[2L]]
    )
    if (component_evidence) {
      columns <- c(columns, lapply(diagnostics[ordinals, , drop = FALSE], function(values) {
        fields <- rep("", length(values))
        present <- is.finite(values)
        fields[present] <- sprintf("%.17g", values[present])
        fields
      }))
    }
    writeLines(do.call(paste, c(columns, sep = ",")), stream)
  }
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
  MAX_CELL_BATCH_ROWS <- 24L
  coordinate_key <- paste(
    sprintf("%a", input$longitude_deg_east),
    sprintf("%a", input$latitude_deg_north),
    sep = "\034"
  )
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
  for (cycle in seq_len(cycles)) {
    starts <- seq.int(1L, nrow(input), by = SERIALIZATION_CHUNK_ROWS)
    for (start in starts) {
      ordinals <- seq.int(start, min(start + SERIALIZATION_CHUNK_ROWS - 1L, nrow(input)))
      globe <- wet <- wbgt <- rep(NA_real_, length(ordinals))
      errors <- rep(FALSE, length(ordinals))
      coordinate_rows <- split(ordinals, coordinate_key[ordinals])
      cell_batches <- unlist(
        lapply(coordinate_rows, function(rows) {
          split(rows, ceiling(seq_along(rows) / MAX_CELL_BATCH_ROWS))
        }),
        recursive = FALSE,
        use.names = FALSE
      )
      for (rows in cell_batches) {
        indices <- rows - start + 1L
        result <- tryCatch(calculate_batch(rows), error = function(error) NULL)
        valid <- !is.null(result) &&
          length(result$Tg) == length(rows) &&
          length(result$Tnwb) == length(rows) &&
          length(result$data) == length(rows)
        if (valid) {
          globe[indices] <- result$Tg
          wet[indices] <- result$Tnwb
          wbgt[indices] <- result$data
        } else for (ordinal in rows) {
          index <- ordinal - start + 1L
          scalar <- tryCatch(calculate_batch(ordinal), error = function(error) NULL)
          scalar_valid <- !is.null(scalar) &&
            length(scalar$Tg) == 1L &&
            length(scalar$Tnwb) == 1L &&
            length(scalar$data) == 1L
          if (scalar_valid) {
            globe[[index]] <- scalar$Tg[[1L]]
            wet[[index]] <- scalar$Tnwb[[1L]]
            wbgt[[index]] <- scalar$data[[1L]]
          } else {
            errors[[index]] <- TRUE
          }
        }
      }
      write_rows(stream, cycle, ordinals, globe, wet, wbgt, errors)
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
    write_cycle(stream, cycle, result$Tg, result$Tnwb, result$data)
  }
} else if (target == "mdljts-wbgt") {
  source("/opt/mdljts-adapter-common.R")
  config_text <- mdljts_config_text(args[[5L]], native_use)
  workload <- mdljts_read_input(input_path, native_use)
  for (cycle in seq_len(cycles)) {
    result <- mdljts_call(workload, native_use, config_text)
    diagnostics <- if (component_evidence) mdljts_diagnostics(workload, result) else NULL
    write_mdljts_cycle(stream, cycle, workload$input, result, diagnostics)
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
  for (cycle in seq_len(cycles)) {
    globe <- compute(meteor::Tg)
    wet <- compute(meteor::Tnwb)
    wbgt <- 0.7 * wet + 0.2 * globe + 0.1 * input$air_temperature_c
    write_cycle(stream, cycle, globe, wet, wbgt)
  }
}
