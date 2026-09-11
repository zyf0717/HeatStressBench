// SPDX-License-Identifier: Apache-2.0

/* Reuse the production adapter's strict parser and target ABI declarations in-image. */
#define main production_adapter_main
#include "adapter.c"
#undef main

#include "native-controls.h"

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

static void print_component(FILE *stream, const char *status, float value)
{
    fprintf(stream, "%s,", status);
    if (strcmp(status, "ok") == 0) {
        fprintf(stream, "%.9g", (double) value);
    }
}

static void write_components(
    const char *path,
    const InputRow *rows,
    size_t row_count,
    long cycles,
    int native_use,
    double vertical_temperature_difference_c,
    int urban,
    int component_evidence
)
{
    FILE *stream = fopen(path, "w");
    if (stream == NULL) {
        fail("cannot open component CSV");
    }
    fprintf(
        stream,
        "cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c,"
        "tg_status,tg_c,tnwb_status,tnwb_c"
    );
    if (component_evidence) {
        fprintf(
            stream,
            ",relative_humidity_percent,air_vapour_pressure_hpa,"
            "cosine_solar_zenith,effective_solar_radiation_w_m2,"
            "effective_direct_fraction,effective_wind_speed_m_s,"
            "effective_pressure_hpa,atmospheric_emissivity,"
            "wet_bulb_saturation_vapour_pressure_hpa"
        );
    }
    fputc('\n', stream);

    for (long cycle = 1; cycle <= cycles; ++cycle) {
        for (size_t index = 0; index < row_count; ++index) {
            const InputRow *row = &rows[index];
            float relative_humidity = 100.0f *
                esat((double) row->dew_c + 273.15, 0) /
                esat((double) row->air_c + 273.15, 0);
            float estimated_speed = 0.0f;
            float globe = 0.0f;
            float wet = 0.0f;
            float psychrometric = 0.0f;
            float wbgt = 0.0f;
            int target_status = calc_wbgt(
                row->year, row->month, row->day, row->hour, row->minute,
                0, 0, row->latitude_deg_north, row->longitude_deg_east,
                row->radiation_w_m2, row->pressure_hpa, row->air_c,
                relative_humidity, row->wind_m_s,
                native_use ? 10.0 : 2.0,
                vertical_temperature_difference_c, urban < 0 ? row->urban : urban,
                &estimated_speed, &globe, &wet, &psychrometric, &wbgt
            );

            const char *input_status = "ok";
            if (!isfinite(relative_humidity) || relative_humidity < 0.0f ||
                relative_humidity > 100.0f) {
                input_status = "invalid-input";
            }
            const char *globe_status = component_status(globe, input_status, target_status);
            const char *wet_status = component_status(wet, input_status, target_status);
            const char *wbgt_status = "ok";
            if (strcmp(input_status, "ok") != 0) {
                wbgt_status = input_status;
            } else if (target_status == -1) {
                wbgt_status = "non-convergent";
            } else if (target_status != 0) {
                wbgt_status = "target-error";
            } else if (!isfinite(wbgt)) {
                wbgt_status = "non-finite";
            }

            fprintf(stream, "%ld,%s,%zu,", cycle, row->row_id, index + 1);
            print_component(stream, wbgt_status, wbgt);
            fputc(',', stream);
            print_component(stream, globe_status, globe);
            fputc(',', stream);
            print_component(stream, wet_status, wet);
            if (component_evidence) {
                double effective_solar = row->radiation_w_m2;
                double cza = 0.0;
                double fdir = 0.0;
                double decimal_day = row->day +
                    (row->hour + row->minute / 60.0) / 24.0;
                calc_solar_parameters(
                    row->year, row->month, decimal_day,
                    row->latitude_deg_north, row->longitude_deg_east,
                    &effective_solar, &cza, &fdir
                );
                double eair = relative_humidity / 100.0 *
                    esat((double) row->air_c + 273.15, 0);
                fprintf(
                    stream,
                    ",%.9g,%.9g,%.9g,%.9g,%.9g,%.9g,%.9g,%.9g,",
                    (double) relative_humidity,
                    eair,
                    cza,
                    effective_solar,
                    fdir,
                    fmax(native_use ? (double) estimated_speed : (double) row->wind_m_s, 0.13),
                    (double) row->pressure_hpa,
                    (double) emis_atm(row->air_c + 273.15f, relative_humidity / 100.0f)
                );
                if (strcmp(wet_status, "ok") == 0) {
                    fprintf(stream, "%.9g", (double) esat((double) wet + 273.15, 0));
                }
            }
            fputc('\n', stream);
        }
    }
    if (fclose(stream) != 0) {
        fail("cannot close component CSV");
    }
}

int main(int argc, char **argv)
{
    if (argc != 6) {
        fail("expected INPUT OUTPUT CYCLES MODE RUN_CONFIG");
    }
    if (setlocale(LC_NUMERIC, "C") == NULL) {
        fail("cannot select C numeric locale");
    }
    long cycles = parse_cycles(argv[3]);
    int decomposition = strcmp(argv[4], "decomposition") == 0;
    int native_use = strcmp(argv[4], "native-use") == 0;
    if (!decomposition && !native_use) {
        fail("component probe requires decomposition mode");
    }
    double vertical_temperature_difference_c = native_use
        ? native_vertical_temperature_difference_c(argv[5])
        : 0.0;
    int urban = native_wind_terrain_urban(argv[5]);
    const char *component_evidence_setting = getenv("HSB_COMPONENT_EVIDENCE");
    int component_evidence = component_evidence_setting == NULL ||
        strcmp(component_evidence_setting, "1") == 0;
    const char *result_layout = getenv("HSB_RESULT_LAYOUT");
    if (component_evidence_setting != NULL &&
        strcmp(component_evidence_setting, "0") != 0 &&
        strcmp(component_evidence_setting, "1") != 0) {
        fail("component evidence setting is invalid");
    }
    if (result_layout == NULL ||
        (strcmp(result_layout, "comparison") != 0 && strcmp(result_layout, "evidence") != 0) ||
        ((strcmp(result_layout, "evidence") == 0) != component_evidence)) {
        fail("result layout and evidence setting differ");
    }
    size_t row_count = 0;
    InputRow *rows = read_input(argv[1], &row_count, 1, native_use, urban < 0);
    write_components(
        argv[2], rows, row_count, cycles, native_use,
        vertical_temperature_difference_c, urban, component_evidence
    );
    free_input(rows, row_count);
    return 0;
}
