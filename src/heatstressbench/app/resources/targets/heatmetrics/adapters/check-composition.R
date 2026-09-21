suppressPackageStartupMessages(library(heatmetrics))

cases <- list(
  c(2024, 7, 4.5, 42.36, -71.06, 700, 0.5, 0.5, 1013, 30, 60, 2, 10, -0.052, 1),
  c(2024, 1, 15.0, -33.9, 151.2, 0, 0.01, 0, 1005, 22, 75, 3, 10, -0.052, 0),
  c(2024, 3, 20.5, 0, 0, 1000, 0.9, 0.8, 850, 40, 20, 0.5, 2, 0, 1)
)

for (x in cases) {
  direct <- do.call(heatmetrics::wbgt, as.list(x))
  adjusted_solar <- heatmetrics::calc_solar_parameters(
    x[[1]], x[[2]], x[[3]], x[[4]], x[[5]], x[[6]], x[[7]], x[[8]]
  )$solarRet
  speed <- x[[12]]
  if (x[[13]] != 2) {
    stability <- heatmetrics::stab_srdt(x[[7]] > 0, speed, adjusted_solar, x[[14]])
    speed <- heatmetrics::est_wind_speed(speed, x[[13]], stability, x[[15]])
  } else speed <- max(speed, 0.5)
  air_k <- x[[10]] + 273.15
  globe <- heatmetrics::Tglobe(air_k, x[[11]] / 100, x[[9]], speed,
                               adjusted_solar, x[[8]], x[[7]])
  wet <- heatmetrics::Twb(air_k, x[[11]] / 100, x[[9]], speed,
                          adjusted_solar, x[[8]], x[[7]])
  composed <- 0.1 * x[[10]] + 0.2 * globe + 0.7 * wet
  if (!identical(direct, composed)) stop("heatmetrics component composition differs")
}
