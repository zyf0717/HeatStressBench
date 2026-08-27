#!/usr/bin/env Rscript

# Benchmark the pinned HeatStress public API using its current scalar-row call
# shape versus one vector call per spatial cell (at most 24 hourly rows).

parse_positive_integer <- function(name, default) {
  prefix <- paste0("--", name, "=")
  argument <- commandArgs(trailingOnly = TRUE)
  match <- argument[startsWith(argument, prefix)]
  if (length(match) > 1L) stop(paste0("duplicate argument: --", name), call. = FALSE)
  value <- if (length(match) == 0L) default else suppressWarnings(
    as.integer(substring(match, nchar(prefix) + 1L))
  )
  if (is.na(value) || value < 1L) {
    stop(paste0("--", name, " must be a positive integer"), call. = FALSE)
  }
  value
}

cells <- parse_positive_integer("cells", 24L)
hours <- parse_positive_integer("hours", 24L)
repetitions <- parse_positive_integer("repetitions", 5L)
if (hours > 24L) stop("--hours must not exceed 24", call. = FALSE)

unknown <- commandArgs(trailingOnly = TRUE)
known <- grepl("^--(cells|hours|repetitions)=", unknown)
if (any(!known)) stop(paste0("unknown argument: ", unknown[which(!known)[1L]]), call. = FALSE)

suppressPackageStartupMessages(library(HeatStress))

cell <- rep(seq_len(cells), each = hours)
hour <- rep(seq.int(0L, hours - 1L), times = cells)
latitude <- seq(-55, 55, length.out = cells)
longitude <- seq(-150, 150, length.out = cells)
input <- data.frame(
  cell = cell,
  tas = 24 + 7 * sin(2 * pi * (hour - 8) / 24) + 0.02 * latitude[cell],
  dewp = 17 + 3 * sin(2 * pi * (hour - 10) / 24),
  wind = 0.5 + ((cell * 7L + hour * 3L) %% 28L) / 10,
  radiation = pmax(0, 850 * sin(pi * (hour - 6) / 12)),
  dates = as.POSIXct("2025-07-15 00:00:00", tz = "UTC") + hour * 3600,
  lon = longitude[cell],
  lat = latitude[cell]
)
if (any(!is.finite(as.matrix(input[c("tas", "dewp", "wind", "radiation", "lon", "lat")]))) ||
    any(input$dewp > input$tas) || any(input$wind < 0) || any(input$radiation < 0)) {
  stop("generated benchmark rows are not valid HeatStress inputs", call. = FALSE)
}

calculate <- function(rows, lon, lat) {
  wbgt.Liljegren(
    tas = input$tas[rows],
    dewp = input$dewp[rows],
    wind = input$wind[rows],
    radiation = input$radiation[rows],
    dates = input$dates[rows],
    lon = lon,
    lat = lat,
    tolerance = 1e-4,
    noNAs = TRUE,
    swap = FALSE,
    hour = TRUE
  )
}

run_scalar_rows <- function() {
  output <- list(
    data = numeric(nrow(input)),
    Tnwb = numeric(nrow(input)),
    Tg = numeric(nrow(input))
  )
  for (row in seq_len(nrow(input))) {
    result <- calculate(row, input$lon[[row]], input$lat[[row]])
    output$data[[row]] <- result$data[[1L]]
    output$Tnwb[[row]] <- result$Tnwb[[1L]]
    output$Tg[[row]] <- result$Tg[[1L]]
  }
  output
}

cell_rows <- split(seq_len(nrow(input)), input$cell)
if (any(lengths(cell_rows) > 24L)) stop("cell shard exceeds 24 rows", call. = FALSE)

run_cell_vectors <- function() {
  output <- list(
    data = numeric(nrow(input)),
    Tnwb = numeric(nrow(input)),
    Tg = numeric(nrow(input))
  )
  for (rows in cell_rows) {
    lon <- unique(input$lon[rows])
    lat <- unique(input$lat[rows])
    if (length(lon) != 1L || length(lat) != 1L) {
      stop("cell shard contains multiple coordinates", call. = FALSE)
    }
    result <- calculate(rows, lon, lat)
    output$data[rows] <- result$data
    output$Tnwb[rows] <- result$Tnwb
    output$Tg[rows] <- result$Tg
  }
  output
}

scalar_reference <- run_scalar_rows()
vector_reference <- run_cell_vectors()
component_names <- c("data", "Tnwb", "Tg")
exact <- vapply(
  component_names,
  function(component) identical(scalar_reference[[component]], vector_reference[[component]]),
  logical(1L)
)
max_absolute_difference <- max(vapply(
  component_names,
  function(component) max(abs(scalar_reference[[component]] - vector_reference[[component]])),
  numeric(1L)
))
if (!all(exact)) stop("cell-vector results differ from scalar-row results", call. = FALSE)

time_once <- function(method, repetition, function_to_run, native_calls) {
  invisible(gc())
  started <- proc.time()[["elapsed"]]
  invisible(function_to_run())
  duration <- proc.time()[["elapsed"]] - started
  data.frame(
    method = method,
    repetition = repetition,
    duration_s = duration,
    rows_per_s = nrow(input) / duration,
    native_calls = native_calls
  )
}

timings <- vector("list", repetitions * 2L)
index <- 1L
for (repetition in seq_len(repetitions)) {
  methods <- if (repetition %% 2L == 1L) {
    list(
      list("scalar_rows", run_scalar_rows, nrow(input)),
      list("cell_vectors", run_cell_vectors, length(cell_rows))
    )
  } else {
    list(
      list("cell_vectors", run_cell_vectors, length(cell_rows)),
      list("scalar_rows", run_scalar_rows, nrow(input))
    )
  }
  for (method in methods) {
    timings[[index]] <- time_once(method[[1L]], repetition, method[[2L]], method[[3L]])
    index <- index + 1L
  }
}
timings <- do.call(rbind, timings)
medians <- aggregate(cbind(duration_s, rows_per_s) ~ method, timings, median)
scalar_median <- medians$duration_s[medians$method == "scalar_rows"]
vector_median <- medians$duration_s[medians$method == "cell_vectors"]

cat(sprintf(
  paste0(
    "HeatStress %s; rows=%d; cells=%d; hours_per_cell=%d; repetitions=%d\n",
    "equivalence=bitwise; max_absolute_difference=%.17g\n",
    "scalar_median_s=%.6f; cell_vector_median_s=%.6f; speedup=%.3fx; ",
    "call_reduction=%.1fx\n"
  ),
  as.character(packageVersion("HeatStress")),
  nrow(input),
  cells,
  hours,
  repetitions,
  max_absolute_difference,
  scalar_median,
  vector_median,
  scalar_median / vector_median,
  nrow(input) / length(cell_rows)
))
write.csv(timings, stdout(), row.names = FALSE, quote = FALSE)
