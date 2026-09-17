// SPDX-License-Identifier: Apache-2.0
#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "wbgt.h"

#define FIELDS 16

static void fail(const char *message)
{
    fprintf(stderr, "adapter-error: %s\n", message);
    exit(2);
}

static double number(const char *text)
{
    char *end = NULL;
    errno = 0;
    double value = strtod(text, &end);
    if (errno != 0 || end == text || *end != '\0' || !isfinite(value)) {
        fail("diagnostic input differs");
    }
    return value;
}

static int integer(const char *text)
{
    char *end = NULL;
    errno = 0;
    long value = strtol(text, &end, 10);
    if (errno != 0 || end == text || *end != '\0' || value < -2147483648L ||
        value > 2147483647L) {
        fail("diagnostic input differs");
    }
    return (int) value;
}

static int split(char *line, char **fields)
{
    int count = 0;
    fields[count++] = line;
    for (char *cursor = line; *cursor != '\0'; ++cursor) {
        if (*cursor == ',') {
            *cursor = '\0';
            if (count >= FIELDS) return count + 1;
            fields[count++] = cursor + 1;
        }
    }
    return count;
}

int main(int argc, char **argv)
{
    if (argc != 5) fail("expected INPUT OUTPUT ZSPEED DT");
    double zspeed = number(argv[3]);
    double dT = number(argv[4]);
    if (zspeed != 2.0 && zspeed != 10.0) fail("diagnostic controls differ");
    FILE *input = fopen(argv[1], "r");
    FILE *output = fopen(argv[2], "w");
    if (input == NULL || output == NULL) fail("cannot open diagnostic path");
    const char *header =
        "row_id,year,month,day,hour,minute,latitude_deg_north,longitude_deg_east,"
        "air_temperature_c,relative_humidity_percent,wind_speed_m_s,"
        "solar_radiation_w_m2,pressure_hpa,tnwb_status,tnwb_c,urban";
    char *line = NULL;
    size_t capacity = 0;
    ssize_t length = getline(&line, &capacity, input);
    if (length < 1 || line[length - 1] != '\n') fail("diagnostic input differs");
    line[--length] = '\0';
    if (strcmp(line, header) != 0) fail("diagnostic input differs");
    fprintf(
        output,
        "row_id,relative_humidity_percent,air_vapour_pressure_hpa,"
        "cosine_solar_zenith,effective_solar_radiation_w_m2,"
        "effective_direct_fraction,effective_wind_speed_m_s,"
        "effective_pressure_hpa,atmospheric_emissivity,"
        "wet_bulb_saturation_vapour_pressure_hpa\n"
    );
    while ((length = getline(&line, &capacity, input)) >= 0) {
        if (length < 1 || line[length - 1] != '\n') fail("diagnostic input differs");
        line[--length] = '\0';
        char *fields[FIELDS];
        if (split(line, fields) != FIELDS || fields[0][0] == '\0') fail("diagnostic input differs");
        int year = integer(fields[1]);
        int month = integer(fields[2]);
        int day = integer(fields[3]);
        int hour = integer(fields[4]);
        int minute = integer(fields[5]);
        double latitude = number(fields[6]);
        double longitude = number(fields[7]);
        double air = number(fields[8]);
        double humidity = number(fields[9]);
        double wind = number(fields[10]);
        double solar = number(fields[11]);
        double pressure = number(fields[12]);
        int urban = integer(fields[15]);
        if (urban != 0 && urban != 1) fail("diagnostic terrain differs");
        if (humidity < 0.0 || humidity > 100.0 || wind < 0.0 || solar < 0.0 || pressure <= 0.0) {
            fail("diagnostic input differs");
        }
        double effective_solar = solar;
        double cza = 0.0;
        double direct = 0.0;
        double decimal_day = day + (hour + minute / 60.0) / 24.0;
        calc_solar_parameters(year, month, decimal_day, latitude, longitude,
                              &effective_solar, &cza, &direct);
        double effective_wind = wind;
        if (zspeed != REF_HEIGHT) {
            int stability = stab_srdt(cza > 0.0, wind, solar, dT);
            effective_wind = est_wind_speed(wind, zspeed, stability, urban);
        }
        effective_wind = fmax(effective_wind, MIN_SPEED);
        double air_vapour = humidity / 100.0 * esat(air + 273.15, 0);
        fprintf(
            output,
            "%s,%.17g,%.17g,%.17g,%.17g,%.17g,%.17g,%.17g,%.17g,",
            fields[0], humidity, air_vapour, cza, effective_solar, direct,
            effective_wind, pressure, emis_atm(air + 273.15, humidity / 100.0)
        );
        if (strcmp(fields[13], "ok") == 0) {
            fprintf(output, "%.17g", esat(number(fields[14]) + 273.15, 0));
        } else if (fields[14][0] != '\0') {
            fail("diagnostic wet-bulb input differs");
        }
        fputc('\n', output);
    }
    free(line);
    if (fclose(input) != 0 || fclose(output) != 0) fail("cannot close diagnostic path");
    return 0;
}
