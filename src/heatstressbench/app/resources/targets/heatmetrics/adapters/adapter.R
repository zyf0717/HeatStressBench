TARGET_ID <- "heatmetrics"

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

heatmetrics_prepare_rows <- function(workload, native_use, terrain, config_text) {
  input <- workload$input
  n <- nrow(input)
  year <- as.integer(format(workload$timestamps, "%Y", tz = "UTC"))
  month <- as.integer(format(workload$timestamps, "%m", tz = "UTC"))
  day <- as.integer(format(workload$timestamps, "%d", tz = "UTC"))
  hour <- as.integer(format(workload$timestamps, "%H", tz = "UTC")) +
    as.integer(format(workload$timestamps, "%M", tz = "UTC")) / 60
  humidity <- 100 * mapply(
    heatmetrics::esat, input$dew_point_c + 273.15, 0, input$pressure_hpa
  ) / mapply(heatmetrics::esat, input$air_temperature_c + 273.15, 0, input$pressure_hpa)
  if (any(!is.finite(humidity)) || any(humidity < -1e-9 | humidity > 100 + 1e-9)) {
    heatmetrics_fail("derived relative humidity differs")
  }
  humidity <- pmin(100, pmax(0, humidity))
  cosine <- mapply(
    heatmetrics::calc_cza_int, input$latitude_deg_north, input$longitude_deg_east,
    year, month, day, hour
  )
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

prepare <- function(input_path, config_path, config_text, native_use, purpose) {
  suppressPackageStartupMessages(library(heatmetrics))
  terrain <- heatmetrics_terrain(config_text)
  workload <- heatmetrics_read(input_path, native_use, is.na(terrain))
  rows <- heatmetrics_prepare_rows(workload, native_use, terrain, config_text)
  performance <- function() {
    started <- proc.time()[["elapsed"]]
    result <- heatmetrics_call(rows, TRUE)
    duration <- (proc.time()[["elapsed"]] - started) * 1e9
    list(wbgt = component(result$wbgt, result$errors), duration = duration)
  }
  components <- function(emit) {
    result <- heatmetrics_call(rows, FALSE)
    evidence <- if (purpose == "decomposition") function(ordinal, wet) {
      input <- rows$input
      air_vapour <- rows$humidity[[ordinal]] / 100 * heatmetrics::esat(
        input$air_temperature_c[[ordinal]] + 273.15, 0, input$pressure_hpa[[ordinal]]
      )
      c(
        rows$humidity[[ordinal]], air_vapour, rows$cosine[[ordinal]],
        rows$adjusted_solar[[ordinal]], input$direct_fraction[[ordinal]],
        rows$effective_wind[[ordinal]], input$pressure_hpa[[ordinal]],
        heatmetrics::emis_atm(input$air_temperature_c[[ordinal]] + 273.15,
                              rows$humidity[[ordinal]] / 100, input$pressure_hpa[[ordinal]]),
        if (is.na(wet)) NA_real_ else heatmetrics::esat(
          wet + 273.15, 0, input$pressure_hpa[[ordinal]]
        )
      )
    } else NULL
    emit(
      seq_len(nrow(rows$input)),
      component_result(result$globe, result$wet, result$wbgt,
                       errors = result$errors, evidence = evidence)
    )
  }
  metadata <- sprintf(
    '"runtime":"R %s","runtime_package_version":"%s","target_version":"1.0"',
    getRversion(), as.character(utils::packageVersion("heatmetrics"))
  )
  list(row_ids = rows$input$row_id, performance = performance,
       components = components, metadata = metadata)
}
