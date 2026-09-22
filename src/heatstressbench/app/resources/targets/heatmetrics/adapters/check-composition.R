suppressPackageStartupMessages(library(heatmetrics))
source("/opt/adapter.R", local = TRUE)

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

temperature <- c(250, 273.15, 310, 350)
pressure <- c(700, 1010, 1100, 500)
vector_esat <- heatmetrics::esat(temperature, 0, pressure)
scalar_esat <- unname(mapply(heatmetrics::esat, temperature, 0, pressure))
stopifnot(identical(vector_esat, scalar_esat))

geometry_input <- data.frame(
  latitude_deg_north = c(0, 42.36, 0, -33.9, 42.36),
  longitude_deg_east = c(0, -71.06, 0, 151.2, -71.06)
)
geometry_year <- c(2024L, 2025L, 2024L, 2024L, 2025L)
geometry_month <- c(3L, 7L, 3L, 1L, 7L)
geometry_day <- c(20L, 4L, 20L, 15L, 4L)
geometry_hour <- c(12, 4.5, 12, 15, 4.5)
uncached_cosine <- unname(mapply(
  heatmetrics::calc_cza_int, geometry_input$latitude_deg_north,
  geometry_input$longitude_deg_east, geometry_year, geometry_month,
  geometry_day, geometry_hour
))
cached_cosine <- heatmetrics_cached_cosine(
  geometry_input, geometry_year, geometry_month, geometry_day, geometry_hour
)
stopifnot(identical(uncached_cosine, cached_cosine))

rows <- list(
  input = data.frame(
    air_temperature_c = c(30, 22, 40),
    pressure_hpa = c(1013, 1005, 850),
    direct_fraction = c(0.5, 0, 0.8)
  ),
  humidity = c(60, 75, 20),
  effective_wind = c(1.2, 3, 0.5),
  adjusted_solar = c(700, 0, 850),
  cosine = c(0.5, 0.01, 0.9)
)
scalar_components <- heatmetrics_call(rows, FALSE)
window_components <- heatmetrics_component_call(rows)
stopifnot(identical(scalar_components, window_components))
