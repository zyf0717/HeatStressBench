suppressPackageStartupMessages(library(HeatStress))
source("/opt/adapter.R", local = TRUE)

timestamps <- rep(
  as.POSIXct("2025-03-20T00:00:00Z", format = "%Y-%m-%dT%H:%M:%SZ", tz = "UTC") +
    (0:3) * 3600,
  15L
)
input <- data.frame(
  air_temperature_c = 25 + sin(seq_len(60L) / 10),
  dew_point_c = 20 + sin(seq_len(60L) / 10),
  wind_speed_m_s = rep(c(0, 2, 5), each = 20L),
  solar_radiation_w_m2 = rep(c(0, 200, 800), each = 20L),
  longitude_deg_east = rep(c(-120, 0, 120), each = 20L),
  latitude_deg_north = rep(rep(c(-20, 20), each = 10L), 3L)
)

check_against_scalar <- function(input, timestamps, rows = seq_len(nrow(input))) {
  expected <- lapply(rows, function(row) {
    tryCatch(heatstress_public_call(input, timestamps, row), error = function(error) NULL)
  })
  actual <- calculate_heatstress(input, timestamps, rows)
  stopifnot(identical(actual$errors, vapply(expected, is.null, logical(1L))))
  for (name in c("data", "Tg", "Tnwb")) {
    values <- vapply(expected, function(result) {
      if (is.null(result)) NA_real_ else result[[name]][[1L]]
    }, numeric(1L))
    stopifnot(identical(actual[[name]], values))
  }
  invisible(actual)
}

check_against_scalar(input, timestamps)
for (start in seq.int(1L, nrow(input), by = 7L)) {
  check_against_scalar(input, timestamps, seq.int(start, min(start + 6L, nrow(input))))
}

edge_input <- data.frame(
  air_temperature_c = c(25, NA, 25, 25, 25, 25, 25),
  dew_point_c = c(20, 20, 20, 20, 25.00001, 27, 20),
  wind_speed_m_s = c(2, 2, 2, 2, 2, 2, -1),
  solar_radiation_w_m2 = c(500, 500, 500, 500, 500, 500, -2),
  longitude_deg_east = c(0, 0, 181, 0, 0, 0, 0),
  latitude_deg_north = c(10, 10, 10, 91, 10, 10, 10)
)
check_against_scalar(edge_input, rep(timestamps[[1L]], nrow(edge_input)))

native_public_call <- heatstress_public_call
call_sizes <- integer()
heatstress_public_call <- function(input, timestamps, rows) {
  call_sizes <<- c(call_sizes, length(rows))
  native_public_call(input, timestamps, rows)
}
repeated <- input[rep(1L, 55L), , drop = FALSE]
check_against_scalar(repeated, rep(timestamps[[1L]], nrow(repeated)))
stopifnot(identical(call_sizes[56:58], c(24L, 24L, 7L)))

heatstress_public_call <- function(input, timestamps, rows) {
  if (length(rows) > 1L || rows[[1L]] == 2L) stop("synthetic batch/scalar failure")
  list(data = 30, Tg = 32, Tnwb = 31)
}
fallback <- calculate_heatstress(repeated, rep(timestamps[[1L]], nrow(repeated)), 1:3)
stopifnot(
  identical(fallback$errors, c(FALSE, TRUE, FALSE)),
  identical(fallback$data, c(30, NA_real_, 30)),
  identical(fallback$Tg, c(32, NA_real_, 32)),
  identical(fallback$Tnwb, c(31, NA_real_, 31))
)
