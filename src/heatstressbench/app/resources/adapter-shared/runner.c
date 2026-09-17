// SPDX-License-Identifier: Apache-2.0
#define _POSIX_C_SOURCE 200809L
/* C process runner. The target owns parsing, ABI calls, timing and statuses.
 * One row is emitted at a time; no second full-size result allocation is needed. */
#include "runner.h"
#include <errno.h>
#include <locale.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

void fail(const char *message) {
    fprintf(stderr, "adapter-error: %s\n", message);
    exit(2);
}

int main(int argc, char **argv) {
    if (argc != 7) fail("expected INPUT OUTPUT_DIR TARGET PURPOSE CYCLES RUN_CONFIG");
    if (!setlocale(LC_NUMERIC, "C")) fail("cannot select C numeric locale");
    Purpose purpose;
    if (!strcmp(argv[4], "performance")) purpose = PERFORMANCE;
    else if (!strcmp(argv[4], "comparison")) purpose = COMPARISON;
    else if (!strcmp(argv[4], "decomposition")) purpose = DECOMPOSITION;
    else { fail("purpose differs"); return 2; }
    char *end;
    errno = 0;
    long cycles = strtol(argv[5], &end, 10);
    if (errno || end == argv[5] || *end || cycles < 1 || cycles > 1000000) fail("cycles differ");
    const char *image = getenv("HSB_IMAGE_ID");
    if (!image || strlen(image) != 71 || strncmp(image, "sha256:", 7) ||
        strspn(image + 7, "0123456789abcdef") != 64) fail("image identity differs");
    size_t count;
    void *workload = prepare(argv[1], argv[6], purpose, cycles, &count);
    const char *name = purpose == DECOMPOSITION ? "evidence.csv" : "results.csv";
    size_t length = strlen(argv[2]) + strlen(name) + 2;
    char *path = malloc(length);
    if (!path) fail("cannot allocate output path");
    snprintf(path, length, "%s/%s", argv[2], name);
    FILE *stream = fopen(path, "w");
    free(path);
    if (!stream) fail("cannot open result CSV");
    fputs("cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c", stream);
    if (purpose != PERFORMANCE) fputs(",tg_status,tg_c,tnwb_status,tnwb_c", stream);
    if (purpose == DECOMPOSITION) fputs(",relative_humidity_percent,air_vapour_pressure_hpa,cosine_solar_zenith,effective_solar_radiation_w_m2,effective_direct_fraction,effective_wind_speed_m_s,effective_pressure_hpa,atmospheric_emissivity,wet_bulb_saturation_vapour_pressure_hpa", stream);
    fputc('\n', stream);
    unsigned long long duration = 0;
    for (long cycle = 1; cycle <= cycles; ++cycle) {
        for (size_t index = 0; index < count; ++index) {
            Result result = calculate(workload, index, purpose);
            duration += result.duration_ns;
            fprintf(stream, "%ld,%s,%zu", cycle, result.row_id, index + 1);
            for (int i = 0; i < (purpose == PERFORMANCE ? 1 : 3); ++i) {
                fprintf(stream, ",%s,", result.status[i]);
                if (!strcmp(result.status[i], "ok")) fprintf(stream, "%.9g", (double) result.value[i]);
            }
            if (purpose == DECOMPOSITION) {
                for (int i = 0; i < 9; ++i) {
                    fputc(',', stream);
                    if (i != 8 || result.wet_evidence_available) fprintf(stream, "%.9g", result.evidence[i]);
                }
            }
            fputc('\n', stream);
        }
    }
    int write_error = ferror(stream);
    if (fclose(stream) || write_error) fail("cannot write result CSV");
    if (purpose == PERFORMANCE) printf("\"compute_duration_ns\":%llu,\"result_rows\":%zu,%s\n",
                                       duration, count * (size_t) cycles, metadata(workload));
    release(workload);
    return 0;
}
