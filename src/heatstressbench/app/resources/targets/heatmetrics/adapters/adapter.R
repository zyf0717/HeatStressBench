TARGET_ID <- "heatmetrics"

COMPONENT_CHUNK_ROWS <- 49152L

heatmetrics_fail <- function(message) fail(message)

heatmetrics_auto_terrain <- function(content) {
  automatic <- grepl('"wind_terrain":{"kind":"column","value":"urban"}', content,
                      fixed = TRUE)
  if (automatic && !grepl('"configuration_id":"hsb-resolved-wbgt-era5-', content,
                           fixed = TRUE)) heatmetrics_fail("automatic terrain requires ERA5")
  automatic
}

heatmetrics_terrain <- function(content) {
  urban <- grepl('"wind_terrain":{"kind":"scalar","value":"urban"}', content,
                 fixed = TRUE)
  rural <- grepl('"wind_terrain":{"kind":"scalar","value":"rural"}', content,
                 fixed = TRUE)
  automatic <- heatmetrics_auto_terrain(content)
  if (as.integer(urban) + as.integer(rural) + as.integer(automatic) != 1L) {
    heatmetrics_fail("terrain control differs")
  }
  if (grepl('"mode":"native-use"', content, fixed = TRUE)) {
    expected <- if (automatic) "auto" else if (urban) "urban" else "rural"
    if (!grepl(sprintf('"terrain":"%s"', expected), content, fixed = TRUE)) {
      heatmetrics_fail("native terrain control differs")
    }
  }
  if (automatic) NA_integer_ else as.integer(urban)
}

heatmetrics_native_number <- function(content, name) {
  matched <- regexec(
    sprintf('"native_controls":\\{[^}]*"%s":"([^"]+)"', name), content
  )
  values <- regmatches(content, matched)[[1L]]
  if (length(values) != 2L) heatmetrics_fail(paste(name, "control differs"))
  result <- suppressWarnings(as.numeric(values[[2L]]))
  if (!is.finite(result)) heatmetrics_fail(paste(name, "control differs"))
  result
}

heatmetrics_read <- function(path, native_use, automatic) {
  expected <- c(INPUT_HEADER, if (automatic) "urban")
  input <- tryCatch(
    read.csv(path, stringsAsFactors = FALSE, check.names = FALSE,
             colClasses = if (automatic) c(urban = "character") else NA),
    error = function(error) heatmetrics_fail("input CSV is malformed")
  )
  if (!identical(names(input), expected) || nrow(input) == 0L ||
      anyDuplicated(input$row_id) || any(!nzchar(input$row_id))) {
    heatmetrics_fail("input differs")
  }
  if (automatic && any(is.na(input$urban) | !input$urban %in% c("0", "1"))) {
    heatmetrics_fail("urban flag differs")
  }
  numeric_fields <- setdiff(INPUT_HEADER, c("row_id", "timestamp_utc"))
  if (any(vapply(input[numeric_fields], function(value) {
    !is.numeric(value) || any(!is.finite(value))
  }, logical(1L)))) heatmetrics_fail("numeric input differs")
  timestamps <- as.POSIXct(input$timestamp_utc, format = "%Y-%m-%dT%H:%M:%SZ", tz = "UTC")
  expected_minute <- if (native_use) "30:00" else "00:00"
  if (anyNA(timestamps) || any(format(timestamps, "%M:%S", tz = "UTC") != expected_minute)) {
    heatmetrics_fail("timestamp differs")
  }
  if (any(input$dew_point_c > input$air_temperature_c) ||
      any(input$wind_speed_m_s < 0) || any(input$solar_radiation_w_m2 < 0) ||
      any(input$pressure_hpa <= 0) || any(input$direct_fraction < 0) ||
      any(input$direct_fraction > 1)) heatmetrics_fail("input domain differs")
  list(input = input, timestamps = timestamps)
}

heatmetrics_cached_cosine <- function(input, year, month, day, hour) {
  calculate <- function(rows) unname(mapply(
    heatmetrics::calc_cza_int, input$latitude_deg_north[rows],
    input$longitude_deg_east[rows], year[rows], month[rows], day[rows], hour[rows]
  ))
  key <- paste(
    year, month, day, sprintf("%a", hour),
    sprintf("%a", input$latitude_deg_north),
    sprintf("%a", input$longitude_deg_east),
    sep = "\034"
  )
  representative <- !duplicated(key)
  unique_key <- key[representative]
  calculate(which(representative))[match(key, unique_key)]
}

heatmetrics_prepare_rows <- function(
  workload,
  native_use,
  terrain,
  config_text,
  ordinals = seq_len(nrow(workload$input)),
  vectorized_public_humidity = FALSE,
  cache_geometry = FALSE
) {
  input <- workload$input[ordinals, , drop = FALSE]
  timestamps <- workload$timestamps[ordinals]
  n <- nrow(input)
  year <- as.integer(format(timestamps, "%Y", tz = "UTC"))
  month <- as.integer(format(timestamps, "%m", tz = "UTC"))
  day <- as.integer(format(timestamps, "%d", tz = "UTC"))
  hour <- as.integer(format(timestamps, "%H", tz = "UTC")) +
    as.integer(format(timestamps, "%M", tz = "UTC")) / 60
  if (vectorized_public_humidity) {
    humidity <- 100 * heatmetrics::esat(
      input$dew_point_c + 273.15, 0, input$pressure_hpa
    ) / heatmetrics::esat(input$air_temperature_c + 273.15, 0, input$pressure_hpa)
  } else {
    humidity <- 100 * mapply(
      heatmetrics::esat, input$dew_point_c + 273.15, 0, input$pressure_hpa
    ) / mapply(heatmetrics::esat, input$air_temperature_c + 273.15, 0, input$pressure_hpa)
  }
  if (any(!is.finite(humidity)) || any(humidity < -1e-9 | humidity > 100 + 1e-9)) {
    heatmetrics_fail("derived relative humidity differs")
  }
  humidity <- pmin(100, pmax(0, humidity))
  cosine <- if (cache_geometry) {
    heatmetrics_cached_cosine(input, year, month, day, hour)
  } else {
    mapply(
      heatmetrics::calc_cza_int, input$latitude_deg_north, input$longitude_deg_east,
      year, month, day, hour
    )
  }
  urban <- if (is.na(terrain)) as.integer(input$urban) else rep.int(terrain, n)
  zspeed <- rep(if (native_use) {
    heatmetrics_native_number(config_text, "wind_measurement_height_m")
  } else 2, n)
  dT <- rep(if (native_use) {
    heatmetrics_native_number(config_text, "vertical_temperature_difference_c")
  } else 0, n)
  adjusted_solar <- mapply(function(i) {
    heatmetrics::calc_solar_parameters(
      year[[i]], month[[i]], day[[i]] + hour[[i]] / 24,
      input$latitude_deg_north[[i]], input$longitude_deg_east[[i]],
      input$solar_radiation_w_m2[[i]], cosine[[i]], input$direct_fraction[[i]]
    )$solarRet
  }, seq_len(n))
  effective_wind <- mapply(function(i) {
    if (zspeed[[i]] == 2) return(max(input$wind_speed_m_s[[i]], 0.5))
    stability <- heatmetrics::stab_srdt(
      cosine[[i]] > 0, input$wind_speed_m_s[[i]], adjusted_solar[[i]], dT[[i]]
    )
    heatmetrics::est_wind_speed(input$wind_speed_m_s[[i]], zspeed[[i]], stability, urban[[i]])
  }, seq_len(n))
  list(
    input = input, year = year, month = month, day = day, hour = hour,
    humidity = humidity, cosine = cosine, urban = urban, zspeed = zspeed, dT = dT,
    adjusted_solar = adjusted_solar, effective_wind = effective_wind
  )
}

heatmetrics_call <- function(rows, direct) {
  n <- nrow(rows$input)
  globe <- wet <- wbgt <- rep(NA_real_, n)
  errors <- rep(FALSE, n)
  for (i in seq_len(n)) {
    result <- tryCatch({
      if (direct) {
        value <- heatmetrics::wbgt(
          rows$year[[i]], rows$month[[i]], rows$day[[i]] + rows$hour[[i]] / 24,
          rows$input$latitude_deg_north[[i]], rows$input$longitude_deg_east[[i]],
          rows$input$solar_radiation_w_m2[[i]], rows$cosine[[i]],
          rows$input$direct_fraction[[i]], rows$input$pressure_hpa[[i]],
          rows$input$air_temperature_c[[i]], rows$humidity[[i]],
          rows$input$wind_speed_m_s[[i]], rows$zspeed[[i]], rows$dT[[i]], rows$urban[[i]]
        )
        c(NA_real_, NA_real_, value)
      } else {
        air_k <- rows$input$air_temperature_c[[i]] + 273.15
        g <- heatmetrics::Tglobe(
          air_k, rows$humidity[[i]] / 100, rows$input$pressure_hpa[[i]],
          rows$effective_wind[[i]], rows$adjusted_solar[[i]],
          rows$input$direct_fraction[[i]], rows$cosine[[i]]
        )
        w <- heatmetrics::Twb(
          air_k, rows$humidity[[i]] / 100, rows$input$pressure_hpa[[i]],
          rows$effective_wind[[i]], rows$adjusted_solar[[i]],
          rows$input$direct_fraction[[i]], rows$cosine[[i]]
        )
        c(g, w, 0.1 * rows$input$air_temperature_c[[i]] + 0.2 * g + 0.7 * w)
      }
    }, error = function(error) NULL)
    if (is.null(result) || length(result) != 3L) errors[[i]] <- TRUE
    else {
      globe[[i]] <- result[[1L]]
      wet[[i]] <- result[[2L]]
      wbgt[[i]] <- result[[3L]]
    }
  }
  list(globe = globe, wet = wet, wbgt = wbgt, errors = errors)
}

heatmetrics_component_kernel <- compiler::cmpfun(function(rows) {
  n <- nrow(rows$input)
  air <- rows$input$air_temperature_c
  pressure <- rows$input$pressure_hpa
  direct <- rows$input$direct_fraction
  humidity <- rows$humidity
  wind <- rows$effective_wind
  solar <- rows$adjusted_solar
  cosine <- rows$cosine
  globe_solver <- heatmetrics::Tglobe
  wet_solver <- heatmetrics::Twb
  globe <- wet <- rep(NA_real_, n)
  for (i in seq_len(n)) {
    air_k <- air[[i]] + 273.15
    globe[[i]] <- globe_solver(
      air_k, humidity[[i]] / 100, pressure[[i]], wind[[i]], solar[[i]],
      direct[[i]], cosine[[i]]
    )
    wet[[i]] <- wet_solver(
      air_k, humidity[[i]] / 100, pressure[[i]], wind[[i]], solar[[i]],
      direct[[i]], cosine[[i]]
    )
  }
  list(
    globe = globe,
    wet = wet,
    wbgt = 0.1 * air + 0.2 * globe + 0.7 * wet,
    errors = rep(FALSE, n)
  )
})

heatmetrics_component_call <- function(rows) {
  result <- tryCatch(heatmetrics_component_kernel(rows), error = function(error) NULL)
  if (is.null(result)) heatmetrics_call(rows, FALSE) else result
}

heatmetrics_component_evidence <- function(rows, first_ordinal) {
  function(ordinal, wet) {
    position <- ordinal - first_ordinal + 1L
    input <- rows$input
    air_vapour <- rows$humidity[[position]] / 100 * heatmetrics::esat(
      input$air_temperature_c[[position]] + 273.15, 0, input$pressure_hpa[[position]]
    )
    c(
      rows$humidity[[position]], air_vapour, rows$cosine[[position]],
      rows$adjusted_solar[[position]], input$direct_fraction[[position]],
      rows$effective_wind[[position]], input$pressure_hpa[[position]],
      heatmetrics::emis_atm(input$air_temperature_c[[position]] + 273.15,
                            rows$humidity[[position]] / 100,
                            input$pressure_hpa[[position]]),
      if (is.na(wet)) NA_real_ else heatmetrics::esat(
        wet + 273.15, 0, input$pressure_hpa[[position]]
      )
    )
  }
}

prepare <- function(input_path, config_path, config_text, native_use, purpose) {
  suppressPackageStartupMessages(library(heatmetrics))
  terrain <- heatmetrics_terrain(config_text)
  workload <- heatmetrics_read(input_path, native_use, is.na(terrain))
  performance_rows <- if (purpose == "performance") {
    heatmetrics_prepare_rows(workload, native_use, terrain, config_text)
  } else NULL
  performance <- function() {
    if (is.null(performance_rows)) heatmetrics_fail("performance route differs")
    started <- proc.time()[["elapsed"]]
    result <- heatmetrics_call(performance_rows, TRUE)
    duration <- (proc.time()[["elapsed"]] - started) * 1e9
    list(wbgt = component(result$wbgt, result$errors), duration = duration)
  }
  components <- function(emit) {
    for (start in seq.int(1L, nrow(workload$input), by = COMPONENT_CHUNK_ROWS)) {
      ordinals <- seq.int(start, min(start + COMPONENT_CHUNK_ROWS - 1L,
                                     nrow(workload$input)))
      rows <- heatmetrics_prepare_rows(
        workload, native_use, terrain, config_text, ordinals,
        vectorized_public_humidity = TRUE,
        cache_geometry = purpose == "decomposition"
      )
      result <- heatmetrics_component_call(rows)
      evidence <- if (purpose == "decomposition") {
        heatmetrics_component_evidence(rows, start)
      } else NULL
      emit(
        ordinals,
        component_result(result$globe, result$wet, result$wbgt,
                         errors = result$errors, evidence = evidence)
      )
    }
  }
  metadata <- sprintf(
    '"runtime":"R %s","runtime_package_version":"%s","target_version":"1.0"',
    getRversion(), as.character(utils::packageVersion("heatmetrics"))
  )
  list(row_ids = workload$input$row_id, performance = performance,
       components = components, metadata = metadata)
}
