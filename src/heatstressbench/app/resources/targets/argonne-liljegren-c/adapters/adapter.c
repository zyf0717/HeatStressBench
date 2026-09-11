// SPDX-License-Identifier: Apache-2.0
#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <locale.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define FIELD_COUNT 10

static const char *EXPECTED_HEADER =
    "row_id,air_temperature_c,dew_point_c,wind_speed_m_s,"
    "solar_radiation_w_m2,timestamp_utc,longitude_deg_east,"
    "latitude_deg_north,pressure_hpa,direct_fraction";

/*
 * The original GNU89 definitions promote old-style float value parameters to
 * double at the ABI boundary. Pointer outputs remain float.
 */
extern int calc_wbgt(
    int year,
    int month,
    int day,
    int hour,
    int minute,
    int gmt,
    int avg,
    double lat,
    double lon,
    double solar,
    double pres,
    double tair,
    double relhum,
    double speed,
    double zspeed,
    double dt,
    int urban,
    float *estimated_speed,
    float *globe,
    float *natural_wet_bulb,
    float *psychrometric_wet_bulb,
    float *wbgt
);
extern float esat(double temperature_k, int phase);

typedef struct {
    char *row_id;
    float air_c;
    float dew_c;
    float wind_m_s;
    float radiation_w_m2;
    int year;
    int month;
    int day;
    int hour;
    int minute;
    float longitude_deg_east;
    float latitude_deg_north;
    float pressure_hpa;
    int urban;
} InputRow;

static void fail(const char *message)
{
    fprintf(stderr, "adapter-error: %s\n", message);
    exit(2);
}

static void fail_row(const char *message, size_t ordinal)
{
    fprintf(stderr, "adapter-error: %s at row %zu\n", message, ordinal);
    exit(2);
}

static int is_leap_year(int year)
{
    return year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
}

static int days_in_month(int year, int month)
{
    static const int days[] = {0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
    if (month == 2 && is_leap_year(year)) {
        return 29;
    }
    return days[month];
}

static void parse_timestamp(
    const char *text,
    InputRow *row,
    size_t ordinal,
    int native_use
)
{
    int second;
    int consumed = 0;
    if (strlen(text) != 20 ||
        sscanf(
            text,
            "%4d-%2d-%2dT%2d:%2d:%2dZ%n",
            &row->year,
            &row->month,
            &row->day,
            &row->hour,
            &row->minute,
            &second,
            &consumed
        ) != 6 ||
        consumed != 20) {
        fail_row("timestamp is malformed", ordinal);
    }
    if (row->year < 1950 || row->year > 2049 ||
        row->month < 1 || row->month > 12 ||
        row->day < 1 || row->day > days_in_month(row->year, row->month) ||
        row->hour < 0 || row->hour > 23 ||
        row->minute != (native_use ? 30 : 0) || second != 0) {
        fail_row("timestamp is outside the target UTC-hour domain", ordinal);
    }
}

static float parse_float(const char *text, const char *name, size_t ordinal)
{
    char *end = NULL;
    errno = 0;
    float value = strtof(text, &end);
    if (errno != 0 || end == text || *end != '\0' || !isfinite(value)) {
        char message[128];
        snprintf(message, sizeof(message), "%s is not a finite decimal", name);
        fail_row(message, ordinal);
    }
    return value;
}

static int split_fields(char *line, char **fields, int field_count)
{
    int count = 0;
    char *start = line;
    for (char *cursor = line;; ++cursor) {
        if (*cursor == ',' || *cursor == '\0') {
            if (count >= field_count) {
                return count + 1;
            }
            fields[count++] = start;
            if (*cursor == '\0') {
                return count;
            }
            *cursor = '\0';
            start = cursor + 1;
        }
    }
}

static void strip_canonical_line(char *line, ssize_t length)
{
    if (length <= 0 || line[length - 1] != '\n') {
        fail("input CSV must end every line with LF");
    }
    if (length >= 2 && line[length - 2] == '\r') {
        fail("input CSV must not contain CRLF");
    }
    line[length - 1] = '\0';
}

static InputRow *read_input(
    const char *path,
    size_t *row_count,
    int decomposition,
    int native_use,
    int automatic_terrain
)
{
    FILE *stream = fopen(path, "r");
    if (stream == NULL) {
        fail("cannot open input CSV");
    }

    char *line = NULL;
    size_t capacity = 0;
    ssize_t length = getline(&line, &capacity, stream);
    if (length < 0) {
        fail("input CSV is empty");
    }
    strip_canonical_line(line, length);
    char expected_header[512];
    snprintf(expected_header, sizeof(expected_header), "%s%s", EXPECTED_HEADER,
             automatic_terrain ? ",urban" : "");
    if (strcmp(line, expected_header) != 0) {
        fail("input header differs");
    }

    size_t allocated = 4096;
    InputRow *rows = calloc(allocated, sizeof(*rows));
    if (rows == NULL) {
        fail("cannot allocate input rows");
    }

    size_t count = 0;
    while ((length = getline(&line, &capacity, stream)) >= 0) {
        strip_canonical_line(line, length);
        if (count == allocated) {
            allocated *= 2;
            InputRow *resized = realloc(rows, allocated * sizeof(*rows));
            if (resized == NULL) {
                fail("cannot grow input rows");
            }
            rows = resized;
        }

        size_t ordinal = count + 1;
        char *fields[FIELD_COUNT + 1];
        int field_count = FIELD_COUNT + automatic_terrain;
        if (split_fields(line, fields, field_count) != field_count) {
            fail_row("input row width differs", ordinal);
        }

        char expected_id[18];
        snprintf(expected_id, sizeof(expected_id), "wbgt-row-%08zu", ordinal);
        if (fields[0][0] == '\0' ||
            (!decomposition && strcmp(fields[0], expected_id) != 0)) {
            fail_row("row ID or order differs", ordinal);
        }

        InputRow *row = &rows[count];
        row->row_id = strdup(fields[0]);
        if (row->row_id == NULL) {
            fail("cannot allocate row ID");
        }
        if (automatic_terrain) {
            if (strcmp(fields[10], "0") != 0 && strcmp(fields[10], "1") != 0)
                fail_row("urban flag differs", ordinal);
            row->urban = strcmp(fields[10], "1") == 0;
        }
        row->air_c = parse_float(fields[1], "air temperature", ordinal);
        row->dew_c = parse_float(fields[2], "dew point", ordinal);
        row->wind_m_s = parse_float(fields[3], "wind speed", ordinal);
        row->radiation_w_m2 = parse_float(fields[4], "solar radiation", ordinal);
        parse_timestamp(fields[5], row, ordinal, native_use);
        row->longitude_deg_east = parse_float(fields[6], "longitude", ordinal);
        row->latitude_deg_north = parse_float(fields[7], "latitude", ordinal);
        row->pressure_hpa = parse_float(fields[8], "pressure", ordinal);
        float direct_fraction = parse_float(fields[9], "direct fraction", ordinal);

        if (row->dew_c > row->air_c || row->wind_m_s < 0.0f ||
            row->radiation_w_m2 < 0.0f || row->pressure_hpa <= 0.0f ||
            (!decomposition && row->pressure_hpa != 1010.0f) ||
            (!decomposition && !native_use && direct_fraction != 0.8f)) {
            fail_row("input violates the target-native configuration", ordinal);
        }
        ++count;
    }

    if (ferror(stream)) {
        fail("cannot read input CSV");
    }
    if (fclose(stream) != 0) {
        fail("cannot close input CSV");
    }
    free(line);
    if (count == 0) {
        fail("input CSV has no rows");
    }
    *row_count = count;
    return rows;
}

static void free_input(InputRow *rows, size_t row_count)
{
    for (size_t index = 0; index < row_count; ++index) {
        free(rows[index].row_id);
    }
    free(rows);
}

static long parse_cycles(const char *text)
{
    char *end = NULL;
    errno = 0;
    long cycles = strtol(text, &end, 10);
    if (errno != 0 || end == text || *end != '\0' || cycles <= 0 || cycles > 1000000) {
        fail("cycles must be a positive bounded integer");
    }
    return cycles;
}

static unsigned long long elapsed_ns(struct timespec started, struct timespec finished)
{
    return (unsigned long long) (finished.tv_sec - started.tv_sec) * 1000000000ULL +
        (unsigned long long) (finished.tv_nsec - started.tv_nsec);
}

static unsigned long long write_results(
    const char *path,
    const InputRow *rows,
    size_t row_count,
    long cycles,
    int urban
)
{
    unsigned long long compute_duration_ns = 0;
    FILE *stream = fopen(path, "w");
    if (stream == NULL) {
        fail("cannot open results CSV");
    }
    if (fprintf(stream, "cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c\n") < 0) {
        fail("cannot write results header");
    }

    for (long cycle = 1; cycle <= cycles; ++cycle) {
        for (size_t index = 0; index < row_count; ++index) {
            const InputRow *row = &rows[index];
            float saturation_dew = esat((double) row->dew_c + 273.15, 0);
            float saturation_air = esat((double) row->air_c + 273.15, 0);
            float relative_humidity = 100.0f * saturation_dew / saturation_air;
            float estimated_speed = 0.0f;
            float globe = 0.0f;
            float natural_wet_bulb = 0.0f;
            float psychrometric_wet_bulb = 0.0f;
            float wbgt = 0.0f;

            struct timespec compute_started;
            struct timespec compute_finished;
            clock_gettime(CLOCK_MONOTONIC, &compute_started);
            int status = calc_wbgt(
                row->year,
                row->month,
                row->day,
                row->hour,
                row->minute,
                0,
                0,
                row->latitude_deg_north,
                row->longitude_deg_east,
                row->radiation_w_m2,
                row->pressure_hpa,
                row->air_c,
                relative_humidity,
                row->wind_m_s,
                2.0,
                0.0,
                urban,
                &estimated_speed,
                &globe,
                &natural_wet_bulb,
                &psychrometric_wet_bulb,
                &wbgt
            );
            clock_gettime(CLOCK_MONOTONIC, &compute_finished);
            compute_duration_ns += elapsed_ns(compute_started, compute_finished);

            const char *normalized = "ok";
            if (!isfinite(relative_humidity) || relative_humidity < 0.0f ||
                relative_humidity > 100.0f) {
                normalized = "invalid-input";
            } else if (status == -1) {
                normalized = "non-convergent";
            } else if (status != 0) {
                normalized = "target-error";
            } else if (!isfinite(wbgt)) {
                normalized = "non-finite";
            }

            int written;
            if (strcmp(normalized, "ok") == 0) {
                written = fprintf(
                    stream,
                    "%ld,%s,%zu,ok,%.9g\n",
                    cycle,
                    row->row_id,
                    index + 1,
                    (double) wbgt
                );
            } else {
                written = fprintf(
                    stream,
                    "%ld,%s,%zu,%s,\n",
                    cycle,
                    row->row_id,
                    index + 1,
                    normalized
                );
            }
            if (written < 0) {
                fail("cannot write results row");
            }
        }
    }

    if (fclose(stream) != 0) {
        fail("cannot close results CSV");
    }
    return compute_duration_ns;
}

int main(int argc, char **argv)
{
    if (argc != 6) {
        fail("expected INPUT RESULTS CYCLES MODE URBAN");
    }
    if (setlocale(LC_NUMERIC, "C") == NULL) {
        fail("cannot select C numeric locale");
    }

    long cycles = parse_cycles(argv[3]);
    size_t row_count = 0;
    int decomposition = strcmp(argv[4], "decomposition") == 0;
    if (!decomposition && strcmp(argv[4], "generated") != 0) {
        fail("input mode differs");
    }
    if (strcmp(argv[5], "0") != 0 && strcmp(argv[5], "1") != 0) {
        fail("terrain control differs");
    }
    int urban = strcmp(argv[5], "1") == 0;
    InputRow *rows = read_input(argv[1], &row_count, decomposition, 0, 0);
    unsigned long long compute_duration_ns =
        write_results(argv[2], rows, row_count, cycles, urban);
    free_input(rows, row_count);

    printf("%zu,%llu\n", row_count * (size_t) cycles, compute_duration_ns);
    return 0;
}
