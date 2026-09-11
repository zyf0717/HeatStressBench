#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
set -eu

fail() { echo "adapter-error: $1" >&2; exit 2; }
[ "$#" -eq 4 ] || fail "expected INPUT OUTPUT_DIR CYCLES RUN_CONFIG"
[ -d "$2" ] && [ -f "$4" ] || fail "invocation differs"
case "${HSB_IMAGE_ID:-}" in sha256:????????????????????????????????????????????????????????????????) ;; *) fail "image identity differs" ;; esac
grep -F '"target_id":"argonne-liljegren-c"' "$4" >/dev/null || fail "run configuration differs"
grep -F '"format_version":3' "$4" >/dev/null || fail "run configuration format differs"
grep -F '"operation_id":"liljegren-outdoor-wbgt-v1"' "$4" >/dev/null || fail "run operation differs"
grep -F '"mode":"native-use"' "$4" >/dev/null || fail "run mode differs"
grep -E '"wind_terrain":\{"kind":"(scalar|column)","value":"' "$4" >/dev/null || fail "terrain control differs"
grep -F '"vertical_temperature_difference_policy":"standard-environmental-lapse-rate-6.5k-per-km"' "$4" >/dev/null || fail "vertical temperature policy differs"
grep -F '"wind_measurement_height_m":"10"' "$4" >/dev/null || fail "wind height control differs"
config_sha=$(sha256sum "$4" | cut -d ' ' -f 1)
measurement=$(/opt/argonne-liljegren-c-realistic "$1" "$2/results.csv" "$3" "$4")
result_rows=${measurement%%,*}
compute_duration_ns=${measurement#*,}
result_sha=$(sha256sum "$2/results.csv" | cut -d ' ' -f 1)
printf '%s\n' "{\"adapter_revision\":\"argonne-liljegren-c-era5-global-native-v5\",\"compute_duration_ns\":$compute_duration_ns,\"cycles\":$3,\"format_version\":1,\"image_id\":\"$HSB_IMAGE_ID\",\"operation_id\":\"liljegren-outdoor-wbgt-v1\",\"result_rows\":$result_rows,\"results_sha256\":\"$result_sha\",\"run_configuration_sha256\":\"$config_sha\",\"target_commit\":\"cd672a886880b67f3f27bdbf75038d8f7ff0bac2\",\"target_id\":\"argonne-liljegren-c\",\"target_version\":\"1.1\"}" > "$2/adapter-report.json"
