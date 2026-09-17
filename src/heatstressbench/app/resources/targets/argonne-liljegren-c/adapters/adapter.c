// SPDX-License-Identifier: Apache-2.0
#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <locale.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "runner.h"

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
    int native_use,
    int native_performance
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
        row->day < 1 || row->day > (native_performance ? 31 : days_in_month(row->year, row->month)) ||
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
    int automatic_terrain,
    int native_performance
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
        parse_timestamp(fields[5], row, ordinal, native_use, native_performance);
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


static char *read_configuration(const char *path)
{
    FILE *stream = fopen(path, "rb");
    if (stream == NULL) fail("cannot open run configuration");
    if (fseek(stream, 0, SEEK_END) != 0) fail("run configuration differs");
    long length = ftell(stream);
    if (length < 1 || length > 1024 * 1024 || fseek(stream, 0, SEEK_SET) != 0)
        fail("run configuration differs");
    char *content = malloc((size_t) length + 1);
    if (content == NULL) fail("allocation failed");
    if (fread(content, 1, (size_t) length, stream) != (size_t) length || fclose(stream) != 0)
        fail("cannot read run configuration");
    content[length] = '\0';

    return content;
}

static double native_vertical_temperature_difference_c(const char *path)
{
    static const char object_marker[] = "\"native_controls\":{";
    static const char object_end_marker[] = "},\"operation_id\":";
    static const char value_marker[] = "\"vertical_temperature_difference_c\":\"";
    char *content = read_configuration(path);
    char *object = strstr(content, object_marker);
    char *object_end = object == NULL ? NULL : strstr(object, object_end_marker);
    char *value = object == NULL ? NULL : strstr(object, value_marker);
    if (object_end == NULL || value == NULL || value >= object_end)
        fail("vertical temperature control differs");
    value += sizeof(value_marker) - 1;
    errno = 0;
    char *end = NULL;
    double result = strtod(value, &end);
    if (errno != 0 || end == value || *end != '"' || !isfinite(result))
        fail("vertical temperature control differs");
    if (strstr(end + 1, value_marker) != NULL && strstr(end + 1, value_marker) < object_end)
        fail("vertical temperature control differs");
    free(content);
    return result;
}

static int native_wind_terrain_urban(const char *path)
{
    static const char urban_marker[] =
        "\"wind_terrain\":{\"kind\":\"scalar\",\"value\":\"urban\"}";
    static const char rural_marker[] =
        "\"wind_terrain\":{\"kind\":\"scalar\",\"value\":\"rural\"}";
    char *content = read_configuration(path);
    int urban_valid = strstr(content, urban_marker) != NULL;
    int rural_valid = strstr(content, rural_marker) != NULL;
    int automatic = strstr(content,
        "\"wind_terrain\":{\"kind\":\"column\",\"value\":\"urban\"}") != NULL;
    if (urban_valid + rural_valid + automatic != 1) fail("terrain control differs");
    if (automatic && strstr(content, "\"configuration_id\":\"hsb-resolved-wbgt-era5-") == NULL)
        fail("automatic terrain requires ERA5");
    free(content);
    return automatic ? -1 : urban_valid;
}


extern int calc_solar_parameters(
    int year, int month, double day, double lat, double lon,
    double *solar, double *cza, double *fdir
);
extern double emis_atm(double temperature_k, double relative_humidity);

static const char *component_status(float value, const char *input_status, int target_status)
{
    if (strcmp(input_status, "ok") != 0) {
        return input_status;
    }
    if (value == -9999.0f) {
        return "non-convergent";
    }
    if (target_status != 0 && target_status != -1) {
        return "target-error";
    }
    if (!isfinite(value)) {
        return "non-finite";
    }
    return "ok";
}


/* Keep the old-style GNU89 target object separately compiled. Values cross its
 * ABI as double; outputs and the adapter's input storage remain float. Native
 * performance retains its historical validation/status differences explicitly. */
typedef struct {
    InputRow *rows;
    size_t count;
    int native_use, urban;
    double temperature_difference;
} Workload;

void *prepare(const char *input, const char *config_path, Purpose purpose, long cycles, size_t *count) {
    char *config = read_configuration(config_path);
    if (!strstr(config, "\"target_id\":\"argonne-liljegren-c\"")) fail("target module differs");
    Workload *workload = calloc(1, sizeof(*workload));
    if (!workload) fail("allocation failed");
    workload->native_use = strstr(config, "\"mode\":\"native-use\"") != NULL;
    int decomposition = strstr(config, "\"schema_id\":\"hsb-wbgt-decomposition-sweep-v2\"") != NULL;
    free(config);
    if (workload->native_use && purpose == PERFORMANCE && cycles > 1000) fail("cycles differ");
    workload->urban = native_wind_terrain_urban(config_path);
    workload->temperature_difference = workload->native_use ? native_vertical_temperature_difference_c(config_path) : 0.0;
    workload->rows = read_input(input, count, purpose != PERFORMANCE || workload->native_use || decomposition,
                               workload->native_use, workload->urban < 0,
                               workload->native_use && purpose == PERFORMANCE);
    workload->count = *count;
    return workload;
}

Result calculate(void *state, size_t index, Purpose purpose) {
    Workload *workload = state;
    const InputRow *row = &workload->rows[index];
    Result result = {.row_id = row->row_id};
    float relative_humidity = 100.0f * esat((double) row->dew_c + 273.15, 0) /
                              esat((double) row->air_c + 273.15, 0);
    float estimated_speed = 0, globe = 0, wet = 0, psychrometric = 0, wbgt = 0;
    struct timespec started, finished;
    if (purpose == PERFORMANCE) clock_gettime(CLOCK_MONOTONIC, &started);
    int target_status = calc_wbgt(
        row->year, row->month, row->day, row->hour, row->minute, 0, 0,
        row->latitude_deg_north, row->longitude_deg_east, row->radiation_w_m2,
        row->pressure_hpa, row->air_c, relative_humidity, row->wind_m_s,
        workload->native_use ? 10.0 : 2.0, workload->temperature_difference,
        workload->urban < 0 ? row->urban : workload->urban,
        &estimated_speed, &globe, &wet, &psychrometric, &wbgt);
    if (purpose == PERFORMANCE) {
        clock_gettime(CLOCK_MONOTONIC, &finished);
        result.duration_ns = (unsigned long long) (finished.tv_sec - started.tv_sec) * 1000000000ULL +
                             (unsigned long long) (finished.tv_nsec - started.tv_nsec);
    }
    const char *input_status = "ok";
    if (!(purpose == PERFORMANCE && workload->native_use) &&
        (!isfinite(relative_humidity) || relative_humidity < 0.0f || relative_humidity > 100.0f))
        input_status = "invalid-input";
    result.status[0] = strcmp(input_status, "ok") ? input_status :
        target_status == -1 ? "non-convergent" : target_status != 0 ? "target-error" :
        !isfinite(wbgt) ? "non-finite" : "ok";
    result.status[1] = component_status(globe, input_status, target_status);
    result.status[2] = component_status(wet, input_status, target_status);
    result.value[0] = wbgt; result.value[1] = globe; result.value[2] = wet;
    if (purpose == DECOMPOSITION) {
        double solar = row->radiation_w_m2, cosine = 0, direct = 0;
        double day = row->day + (row->hour + row->minute / 60.0) / 24.0;
        calc_solar_parameters(row->year, row->month, day, row->latitude_deg_north,
                              row->longitude_deg_east, &solar, &cosine, &direct);
        result.evidence[0] = relative_humidity;
        result.evidence[1] = relative_humidity / 100.0 * esat((double) row->air_c + 273.15, 0);
        result.evidence[2] = cosine; result.evidence[3] = solar; result.evidence[4] = direct;
        result.evidence[5] = fmax(workload->native_use ? (double) estimated_speed : (double) row->wind_m_s, 0.13);
        result.evidence[6] = row->pressure_hpa;
        result.evidence[7] = emis_atm(row->air_c + 273.15f, relative_humidity / 100.0f);
        result.wet_evidence_available = !strcmp(result.status[2], "ok");
        if (result.wet_evidence_available) result.evidence[8] = esat((double) wet + 273.15, 0);
    }
    return result;
}

void release(void *state) {
    Workload *workload = state;
    free_input(workload->rows, workload->count);
    free(workload);
}

const char *metadata(void *state) {
    Workload *workload = state;
    return workload->native_use ?
        "\"target_commit\":\"cd672a886880b67f3f27bdbf75038d8f7ff0bac2\",\"target_version\":\"1.1\"" :
        "\"target_commit\":\"cd672a886880b67f3f27bdbf75038d8f7ff0bac2\",\"target_version\":\"1.1\","
        "\"runtime\":\"native C; GNU89 target ABI\",\"source_blob\":\"7bc6e6ddd76a538d6454b27e9b252667846e6c9b\"";
}
