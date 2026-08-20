#!/bin/sh
set -eu

if [ "$#" -ne 4 ] || [ ! -r "$4" ]; then
  echo "adapter-error: expected INPUT OUTPUT_DIR CYCLES RUN_CONFIG" >&2
  exit 2
fi

if grep -q '"schema_id":"hsb-wbgt-era5' "$4"; then
  adapter="/opt/adapter-era5.${HSB_ADAPTER_SUFFIX}"
elif grep -q '"mode":"native-use"' "$4"; then
  adapter="/opt/adapter-realistic.${HSB_ADAPTER_SUFFIX}"
else
  adapter="/opt/adapter.${HSB_ADAPTER_SUFFIX}"
fi

run_adapter() {
  case "${HSB_ADAPTER_RUNTIME}" in
    julia) julia --startup-file=no --project=/opt/environment "$adapter" "$@" ;;
    python) /opt/venv/bin/python "$adapter" "$@" ;;
    r) Rscript --vanilla "$adapter" "$@" ;;
    shell) "$adapter" "$@" ;;
    *) echo "adapter-error: image runtime is invalid" >&2; exit 2 ;;
  esac
}

rewrite_manifest() {
  schema_id=$1
  results_sha256=$(sha256sum "$2/results.csv" | cut -d ' ' -f 1)
  sed \
    -e 's/"format_version":1/"format_version":2/' \
    -e "s/\"results_sha256\":\"[0-9a-f]*\"/\"results_schema_id\":\"${schema_id}\",\"results_sha256\":\"${results_sha256}\"/" \
    "$2/result-manifest.json" > "$2/.result-manifest.json.tmp"
  mv "$2/.result-manifest.json.tmp" "$2/result-manifest.json"
}

if grep -q '"execution_mode":"comparison"' "$4"; then
  run_adapter "$@"
  target_id=$(sed -n 's/.*"target_id":"\([^"]*\)".*/\1/p' "$4")
  [ -n "$target_id" ] || { echo "adapter-error: target identity is unavailable" >&2; exit 2; }
  component_path="$2/.components.csv.tmp"
  if grep -q '"schema_id":"hsb-wbgt-decomposition-sweep-v2"' "$4"; then
    component_path="$2/components.csv"
  fi
  case "${HSB_ADAPTER_RUNTIME}" in
    julia) julia --startup-file=no --project=/opt/environment \
      /opt/decomposition-adapter.jl "$1" "$component_path" "$3" "$4" ;;
    python) HSB_SELECTED_ADAPTER="$adapter" /opt/venv/bin/python \
      /opt/decomposition-adapter.py "$1" "$component_path" "$3" "$target_id" ;;
    r) Rscript --vanilla \
      /opt/decomposition-adapter.R "$1" "$component_path" "$3" "$target_id" "$4" ;;
    shell)
      component_mode=decomposition
      grep -q '"mode":"native-use"' "$4" && component_mode=native-use
      /opt/liljegren-c-decomposition "$1" "$component_path" "$3" "$component_mode"
      ;;
    *) echo "adapter-error: image runtime is invalid" >&2; exit 2 ;;
  esac
  awk -F, 'BEGIN { OFS=","; print "cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c,tg_status,tg_c,tnwb_status,tnwb_c" }
    NR > 1 { print $1,$2,$3,$8,$9,$4,$5,$6,$7 }' \
    "$component_path" > "$2/results.csv"
  if [ "$component_path" = "$2/.components.csv.tmp" ]; then
    rm "$component_path"
  fi
  rewrite_manifest "hsb-wbgt-comparison-results-csv-v2" "$2"
else
  grep -q '"execution_mode":"performance"' "$4" || {
    echo "adapter-error: execution mode is unavailable" >&2
    exit 2
  }
  run_adapter "$@"
  awk -F, 'BEGIN { OFS=","; print "cycle_ordinal,row_id,row_ordinal,wbgt_status,wbgt_c" }
    NR > 1 { print $1,$2,$3,$4,$5 }' "$2/results.csv" > "$2/.results.csv.tmp"
  mv "$2/.results.csv.tmp" "$2/results.csv"
  rewrite_manifest "hsb-wbgt-performance-results-csv-v2" "$2"
fi
