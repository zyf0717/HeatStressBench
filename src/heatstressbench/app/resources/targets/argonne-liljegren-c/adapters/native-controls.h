// SPDX-License-Identifier: Apache-2.0
#ifndef HSB_ARGONNE_LILJEGREN_C_NATIVE_CONTROLS_H
#define HSB_ARGONNE_LILJEGREN_C_NATIVE_CONTROLS_H

#include <errno.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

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

#endif
