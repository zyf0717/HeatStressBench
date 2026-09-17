# Build-time equivalence check for the comparison/decomposition composition.

suppressPackageStartupMessages(library(meteor))

outcome <- function(operation) {
  tryCatch(
    list(value = operation()),
    error = function(error) list(error = conditionMessage(error))
  )
}

equivalent <- function(direct, composed) {
  isTRUE(all.equal(
    direct,
    composed,
    tolerance = 64 * .Machine$double.eps,
    check.attributes = TRUE
  ))
}

check <- function(workload, latitude) {
  direct <- outcome(function() meteor::WBGT(workload, latitude = latitude))
  composed <- outcome(function() {
    globe <- meteor::Tg(workload, latitude = latitude)
    wet <- meteor::Tnwb(workload, latitude = latitude)
    0.7 * wet + 0.2 * globe + 0.1 * workload$temp
  })
  stopifnot(equivalent(direct, composed))
}

representative <- data.frame(
  date = as.Date(c(
    "2024-02-29", "2025-01-01", "2025-03-20", "2025-06-21",
    "2025-09-22", "2025-12-31"
  )),
  temp = c(-10, 0, 20, 35, 45, 25),
  rhum = c(100, 75, 50, 30, 5, 80),
  wind = c(0, 0.1, 1, 5, 15, 2),
  srad = c(0, 15, 175, 675, 925, 1200)
)
for (latitude in c(-90, -45, 0, 45, 90, 91)) check(representative, latitude)

base <- representative[3L, , drop = FALSE]
for (field in c("temp", "rhum", "wind", "srad")) {
  for (value in c(NA_real_, NaN, Inf, -Inf)) {
    workload <- base
    workload[[field]] <- value
    check(workload, 0)
  }
}
