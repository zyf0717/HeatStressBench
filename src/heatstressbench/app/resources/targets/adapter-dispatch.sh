#!/bin/sh
set -eu

if [ "$#" -ne 6 ] || [ ! -r "$6" ]; then
  echo "adapter-error: expected INPUT OUTPUT_DIR TARGET PURPOSE CYCLES RUN_CONFIG" >&2
  exit 2
fi

# Configurations are controller-owned canonical JSON, as in the performance adapters.
grep -Eq '"format_version":3[,}]' "$6" &&
  grep -Fq '"operation_id":"liljegren-outdoor-wbgt-v1"' "$6" &&
  grep -Fq "\"target_id\":\"$3\"" "$6" || {
    echo "adapter-error: run configuration differs" >&2
    exit 2
  }

case "${HSB_WORKLOAD_PROFILE:-}" in
  era5-*) adapter="/opt/adapter-era5.${HSB_ADAPTER_SUFFIX}" ;;
  nasa-power-*) adapter="/opt/adapter-realistic.${HSB_ADAPTER_SUFFIX}" ;;
  canonical-*|decomposition-*) adapter="/opt/adapter.${HSB_ADAPTER_SUFFIX}" ;;
  *) echo "adapter-error: workload profile is invalid" >&2; exit 2 ;;
esac

case "${HSB_WORKLOAD_PROFILE}" in
  era5-*|nasa-power-*) grep -Fq '"mode":"native-use"' "$6" ;;
  *) ! grep -Fq '"format_version":3,"mode":' "$6" ;;
esac || {
  echo "adapter-error: run configuration mode differs" >&2
  exit 2
}

run_adapter() {
  case "${HSB_ADAPTER_RUNTIME}" in
    julia) julia --startup-file=no --project=/opt/environment "$adapter" "$@" ;;
    python) /opt/venv/bin/python "$adapter" "$@" ;;
    r) Rscript --vanilla "$adapter" "$@" ;;
    shell) "$adapter" "$@" ;;
    *) echo "adapter-error: image runtime is invalid" >&2; exit 2 ;;
  esac
}

write_adapter_report() {
  target_id=$1
  output_dir=$2
  cycles=$3
  config_path=$4
  adapter_revision="${target_id}-purpose-adapter-v5"
  if [ "$target_id" = mdljts-wbgt ]; then
    adapter_revision="${target_id}-purpose-adapter-v6"
  fi
  case "${HSB_IMAGE_ID:-}" in
    sha256:????????????????????????????????????????????????????????????????) ;;
    *) echo "adapter-error: image identity differs" >&2; exit 2 ;;
  esac
  config_sha256=$(sha256sum "$config_path" | cut -d ' ' -f 1)
  printf '%s\n' \
    "{\"adapter_revision\":\"${adapter_revision}\",\"cycles\":${cycles},\"format_version\":1,\"image_id\":\"${HSB_IMAGE_ID}\",\"operation_id\":\"liljegren-outdoor-wbgt-v1\",\"run_configuration_sha256\":\"${config_sha256}\",\"target_id\":\"${target_id}\"}" \
    > "$output_dir/adapter-report.json"
}

if [ "$4" = comparison ] || [ "$4" = decomposition ]; then
  target_id=$3
  component_path="$2/results.csv"
  component_evidence=0
  result_layout=comparison
  if [ "$4" = decomposition ]; then
    component_path="$2/evidence.csv"
    component_evidence=1
    result_layout=evidence
  fi
  case "${HSB_ADAPTER_RUNTIME}" in
    julia) HSB_COMPONENT_EVIDENCE="$component_evidence" HSB_RESULT_LAYOUT="$result_layout" \
      julia --startup-file=no --project=/opt/environment \
      /opt/decomposition-adapter.jl "$1" "$component_path" "$5" "$6" ;;
    python) HSB_COMPONENT_EVIDENCE="$component_evidence" HSB_RESULT_LAYOUT="$result_layout" \
      HSB_SELECTED_ADAPTER="$adapter" /opt/venv/bin/python \
      /opt/decomposition-adapter.py "$1" "$component_path" "$5" "$target_id" "$6" ;;
    r) HSB_COMPONENT_EVIDENCE="$component_evidence" HSB_RESULT_LAYOUT="$result_layout" Rscript --vanilla \
      /opt/decomposition-adapter.R "$1" "$component_path" "$5" "$target_id" "$6" ;;
    shell)
      component_mode=decomposition
      case "${HSB_WORKLOAD_PROFILE}" in
        nasa-power-*|era5-*) component_mode=native-use ;;
      esac
      HSB_COMPONENT_EVIDENCE="$component_evidence" HSB_RESULT_LAYOUT="$result_layout" \
        /opt/argonne-liljegren-c-decomposition "$1" "$component_path" "$5" "$component_mode" "$6"
      ;;
    *) echo "adapter-error: image runtime is invalid" >&2; exit 2 ;;
  esac
  write_adapter_report "$target_id" "$2" "$5" "$6"
else
  [ "$4" = performance ] || {
    echo "adapter-error: run purpose is unavailable" >&2
    exit 2
  }
  run_adapter "$1" "$2" "$5" "$6"
  [ -f "$2/adapter-report.json" ] || {
    echo "adapter-error: performance adapter report is unavailable" >&2
    exit 2
  }
fi
