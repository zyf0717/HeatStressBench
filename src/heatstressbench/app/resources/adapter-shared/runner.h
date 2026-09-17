// SPDX-License-Identifier: Apache-2.0
#ifndef HSB_RUNNER_H
#define HSB_RUNNER_H
#include <stddef.h>

typedef enum { PERFORMANCE, COMPARISON, DECOMPOSITION } Purpose;
typedef struct {
    const char *row_id;
    const char *status[3];  /* WBGT, globe, natural wet bulb */
    float value[3];
    double evidence[9];
    int wet_evidence_available;
    unsigned long long duration_ns;
} Result;

void fail(const char *message);
void *prepare(const char *input, const char *config, Purpose purpose, long cycles, size_t *count);
Result calculate(void *workload, size_t index, Purpose purpose);
void release(void *workload);
const char *metadata(void *workload);
#endif
