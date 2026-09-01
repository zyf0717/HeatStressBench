// SPDX-License-Identifier: Apache-2.0
#ifndef HSB_LILJEGREN_C_NATIVE_CONTROLS_H
#define HSB_LILJEGREN_C_NATIVE_CONTROLS_H

#include <errno.h>
#include <math.h>
#include <stdlib.h>

static double native_vertical_temperature_difference_c(void)
{
    const char *value = getenv("HSB_LILJEGREN_C_VERTICAL_TEMPERATURE_DIFFERENCE_C");
    if (value == NULL) fail("vertical temperature control differs");
    errno = 0;
    char *end = NULL;
    double result = strtod(value, &end);
    if (errno != 0 || end == value || *end != '\0' || !isfinite(result))
        fail("vertical temperature control differs");
    return result;
}

#endif
