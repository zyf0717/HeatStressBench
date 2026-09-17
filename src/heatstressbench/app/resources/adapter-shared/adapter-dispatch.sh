#!/bin/sh
# Stable container interface. Dataset profiles select controls inside the target,
# never another executable; each native runtime owns its process/CSV runner.
set -eu
if [ "$#" -ne 6 ] || [ ! -r "$6" ]; then
  echo "adapter-error: expected INPUT OUTPUT_DIR TARGET PURPOSE CYCLES RUN_CONFIG" >&2
  exit 2
fi
# Controller-owned canonical JSON; preserve the existing validation policy.
grep -Eq '"format_version":3[,}]' "$6" &&
  grep -Fq '"operation_id":"liljegren-outdoor-wbgt-v1"' "$6" &&
  grep -Fq "\"target_id\":\"$3\"" "$6" || {
    echo "adapter-error: run configuration differs" >&2
    exit 2
  }
case "${HSB_WORKLOAD_PROFILE:-}" in
  era5-*|nasa-power-*) grep -Fq '"mode":"native-use"' "$6" ;;
  canonical-*|decomposition-*) ! grep -Fq '"format_version":3,"mode":' "$6" ;;
  *) echo "adapter-error: workload profile is invalid" >&2; exit 2 ;;
esac || { echo "adapter-error: run configuration mode differs" >&2; exit 2; }
case "$4" in
  performance|comparison|decomposition) ;;
  *) echo "adapter-error: run purpose is unavailable" >&2; exit 2 ;;
esac
case "${HSB_ADAPTER_RUNTIME}" in
  python) exec /opt/venv/bin/python /opt/runner.py "$@" ;;
  r) exec Rscript --vanilla /opt/runner.R "$@" ;;
  julia) exec julia --startup-file=no --project=/opt/environment /opt/runner.jl "$@" ;;
  shell)
    # C emits report fields on stdout; hashing stays in the existing shell runtime.
    metrics=$(/opt/adapter "$@")
    extra=""
    if [ "$4" = performance ]; then
      result_sha=$(sha256sum "$2/results.csv" | cut -d ' ' -f 1)
      extra="${metrics},\"results_sha256\":\"${result_sha}\","
    fi
    config_sha=$(sha256sum "$6" | cut -d ' ' -f 1)
    printf '%s\n' "{\"adapter_revision\":\"$3-adapter-v1\",\"cycles\":$5,\"format_version\":1,\"image_id\":\"${HSB_IMAGE_ID}\",\"operation_id\":\"liljegren-outdoor-wbgt-v1\",${extra}\"run_configuration_sha256\":\"${config_sha}\",\"target_id\":\"$3\"}" > "$2/adapter-report.json"
    ;;
  *) echo "adapter-error: image runtime is invalid" >&2; exit 2 ;;
esac
