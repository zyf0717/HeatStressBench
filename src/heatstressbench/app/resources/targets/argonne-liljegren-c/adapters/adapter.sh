#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
set -eu

TARGET_COMMIT="cd672a886880b67f3f27bdbf75038d8f7ff0bac2"

fail()
{
    echo "adapter-error: $1" >&2
    exit 2
}

[ "$#" -eq 4 ] || fail "expected INPUT OUTPUT_DIR CYCLES RUN_CONFIG"
input_path=$1
output_dir=$2
cycles=$3
config_path=$4
[ -d "$output_dir" ] || fail "output directory does not exist"
[ -f "$config_path" ] || fail "run configuration does not exist"
case "${HSB_IMAGE_ID:-}" in sha256:????????????????????????????????????????????????????????????????) ;; *) fail "image identity differs" ;; esac

config_sha256=$(sha256sum "$config_path" | cut -d ' ' -f 1)
grep -F '"format_version":3' "$config_path" >/dev/null ||
    fail "run configuration is malformed"
grep -F '"operation_id":"liljegren-outdoor-wbgt-v1"' "$config_path" >/dev/null ||
    fail "run configuration operation differs"
grep -F '"argonne-liljegren-c"' "$config_path" >/dev/null ||
    fail "run configuration does not support argonne-liljegren-c"
mode=generated
if grep -F '"schema_id":"hsb-wbgt-decomposition-sweep-v2"' "$config_path" >/dev/null; then
    mode=decomposition
fi
case "$(grep -o '"wind_terrain":{"kind":"scalar","value":"[^"]*"}' "$config_path" || true)" in
    *'"value":"urban"}') urban=1 ;;
    *'"value":"rural"}') urban=0 ;;
    *) fail "terrain control differs" ;;
esac

results_path="$output_dir/results.csv"
measurement=$(/opt/argonne-liljegren-c-adapter "$input_path" "$results_path" "$cycles" "$mode" "$urban")
result_rows=${measurement%%,*}
compute_duration_ns=${measurement#*,}
results_sha256=$(sha256sum "$results_path" | cut -d ' ' -f 1)

printf '%s\n' \
    "{\"adapter_revision\":\"argonne-liljegren-c-wbgt-native-v3\",\"compute_duration_ns\":$compute_duration_ns,\"cycles\":$cycles,\"format_version\":1,\"image_id\":\"$HSB_IMAGE_ID\",\"operation_id\":\"liljegren-outdoor-wbgt-v1\",\"result_rows\":$result_rows,\"results_sha256\":\"$results_sha256\",\"run_configuration_sha256\":\"$config_sha256\",\"runtime\":\"native C; GNU89 target ABI\",\"source_blob\":\"7bc6e6ddd76a538d6454b27e9b252667846e6c9b\",\"target_commit\":\"$TARGET_COMMIT\",\"target_id\":\"argonne-liljegren-c\",\"target_version\":\"1.1\"}" \
    > "$output_dir/adapter-report.json"
