// SPDX-License-Identifier: Apache-2.0
#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <locale.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define FIELDS 11

static void fail(const char *message);

#include "native-controls.h"

extern int calc_wbgt(int, int, int, int, int, int, int, double, double, double,
                     double, double, double, double, double, double, int, float *,
                     float *, float *, float *, float *);
extern float esat(double, int);

typedef struct {
    char *id;
    float air, dew, wind, solar, lon, lat, pressure;
    int year, month, day, hour, minute, urban;
} Row;

static void fail(const char *message)
{
    fprintf(stderr, "adapter-error: %s\n", message);
    exit(2);
}

static float number(const char *text)
{
    char *end = NULL;
    errno = 0;
    float value = strtof(text, &end);
    if (errno || end == text || *end || !isfinite(value)) fail("numeric input differs");
    return value;
}

static int split(char *line, char **fields)
{
    int count = 0;
    fields[count++] = line;
    for (char *cursor = line; *cursor; ++cursor) {
        if (*cursor == ',') {
            *cursor = '\0';
            if (count >= FIELDS) return count + 1;
            fields[count++] = cursor + 1;
        }
    }
    return count;
}

static void timestamp(const char *text, Row *row)
{
    int second, used = 0;
    if (sscanf(text, "%4d-%2d-%2dT%2d:%2d:%2dZ%n", &row->year, &row->month,
               &row->day, &row->hour, &row->minute, &second, &used) != 6 ||
        used != 20 || strlen(text) != 20 || second != 0 || row->year < 1950 ||
        row->year > 2049 || row->month < 1 || row->month > 12 || row->day < 1 ||
        row->day > 31 || row->hour < 0 || row->hour > 23 || row->minute != 30) {
        fail("timestamp differs from midpoint policy");
    }
}

static Row *read_rows(const char *path, size_t *count_out, int urban)
{
    const char *header = "row_id,air_temperature_c,dew_point_c,wind_speed_m_s,solar_radiation_w_m2,timestamp_utc,longitude_deg_east,latitude_deg_north,pressure_hpa,direct_fraction";
    FILE *stream = fopen(path, "r");
    if (!stream) fail("cannot open input");
    char *line = NULL;
    size_t line_size = 0, count = 0, capacity = 16384;
    ssize_t length = getline(&line, &line_size, stream);
    if (length < 1 || line[length - 1] != '\n') fail("input header differs");
    line[--length] = '\0';
    if (urban < 0) {
        size_t base_length = strlen(header);
        if (strncmp(line, header, base_length) || strcmp(line + base_length, ",urban"))
            fail("input header differs");
    } else if (strcmp(line, header)) fail("input header differs");
    Row *rows = calloc(capacity, sizeof(*rows));
    if (!rows) fail("allocation failed");
    while ((length = getline(&line, &line_size, stream)) >= 0) {
        if (length < 1 || line[length - 1] != '\n') fail("input line differs");
        line[--length] = '\0';
        if (count == capacity) {
            capacity *= 2;
            Row *grown = realloc(rows, capacity * sizeof(*rows));
            if (!grown) fail("allocation failed");
            rows = grown;
        }
        char *fields[FIELDS];
        if (split(line, fields) != (urban < 0 ? 11 : 10) || !fields[0][0])
            fail("input row differs");
        Row *row = &rows[count];
        row->urban = urban;
        if (urban < 0) {
            if (strcmp(fields[10], "0") && strcmp(fields[10], "1")) fail("urban flag differs");
            row->urban = fields[10][0] == '1';
        }
        row->id = strdup(fields[0]);
        if (!row->id) fail("allocation failed");
        row->air = number(fields[1]); row->dew = number(fields[2]);
        row->wind = number(fields[3]); row->solar = number(fields[4]);
        timestamp(fields[5], row);
        row->lon = number(fields[6]); row->lat = number(fields[7]);
        row->pressure = number(fields[8]);
        (void) number(fields[9]);
        if (row->dew > row->air || row->wind < 0 || row->solar < 0 ||
            row->pressure <= 0) fail("input domain differs");
        ++count;
    }
    free(line);
    fclose(stream);
    if (!count) fail("input has no rows");
    *count_out = count;
    return rows;
}

static long cycle_count(const char *text)
{
    char *end = NULL;
    long value = strtol(text, &end, 10);
    if (end == text || *end || value < 1 || value > 1000) fail("cycles differ");
    return value;
}

static unsigned long long elapsed_ns(struct timespec started, struct timespec finished)
{
    return (unsigned long long) (finished.tv_sec - started.tv_sec) * 1000000000ULL +
        (unsigned long long) (finished.tv_nsec - started.tv_nsec);
}

int main(int argc, char **argv)
{
    if (argc != 5) fail("expected INPUT RESULTS CYCLES RUN_CONFIG");
    if (!setlocale(LC_NUMERIC, "C")) fail("locale differs");
    long cycles = cycle_count(argv[3]);
    double vertical_temperature_difference_c =
        native_vertical_temperature_difference_c(argv[4]);
    char *config = read_configuration(argv[4]);
    int automatic = strstr(config, "\"wind_terrain\":{\"kind\":\"column\",\"value\":\"urban\"}") != NULL;
    if (automatic && !strstr(config, "\"configuration_id\":\"hsb-resolved-wbgt-era5-"))
        fail("automatic terrain requires ERA5");
    free(config);
    int urban = automatic ? -1 : native_wind_terrain_urban(argv[4]);
    size_t count = 0;
    Row *rows = read_rows(argv[1], &count, urban);
    FILE *stream = fopen(argv[2], "w");
    if (!stream) fail("cannot open results");
    fprintf(stream, "cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c\n");
    unsigned long long compute_duration_ns = 0;
    for (long cycle = 1; cycle <= cycles; ++cycle) for (size_t index = 0; index < count; ++index) {
        Row *row = &rows[index];
        float rh = 100.0f * esat(row->dew + 273.15, 0) / esat(row->air + 273.15, 0);
        float speed = 0, globe = 0, wet = 0, psych = 0, wbgt = 0;
        struct timespec compute_started, compute_finished;
        clock_gettime(CLOCK_MONOTONIC, &compute_started);
        int status = calc_wbgt(row->year, row->month, row->day, row->hour, row->minute,
            0, 0, row->lat, row->lon, row->solar, row->pressure, row->air, rh,
            row->wind, 10.0, vertical_temperature_difference_c, row->urban,
            &speed, &globe, &wet, &psych, &wbgt);
        clock_gettime(CLOCK_MONOTONIC, &compute_finished);
        compute_duration_ns += elapsed_ns(compute_started, compute_finished);
        if (status == 0 && isfinite(wbgt))
            fprintf(stream, "%ld,%s,%zu,ok,%.9g\n", cycle, row->id, index + 1, (double) wbgt);
        else
            fprintf(stream, "%ld,%s,%zu,%s,\n", cycle, row->id, index + 1,
                    status == -1 ? "non-convergent" :
                    status != 0 ? "target-error" : "non-finite");
    }
    fclose(stream);
    for (size_t index = 0; index < count; ++index) free(rows[index].id);
    free(rows);
    printf("%zu,%llu\n", count * (size_t) cycles, compute_duration_ns);
    return 0;
}
