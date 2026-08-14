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

if grep -q '"schema_id":"hsb-wbgt-decomposition-sweep-v2"' "$4" \
  && grep -q '"execution_mode":"comparison"' "$4"; then
  run_adapter "$@"
  target_id=$(sed -n 's/.*"target_id":"\([^"]*\)".*/\1/p' "$4")
  [ -n "$target_id" ] || { echo "adapter-error: target identity is unavailable" >&2; exit 2; }
  case "${HSB_ADAPTER_RUNTIME}" in
    julia) julia --startup-file=no --project=/opt/environment \
      /opt/decomposition-adapter.jl "$1" "$2/components.csv" "$3" ;;
    python) /opt/venv/bin/python \
      /opt/decomposition-adapter.py "$1" "$2/components.csv" "$3" "$target_id" ;;
    r) Rscript --vanilla \
      /opt/decomposition-adapter.R "$1" "$2/components.csv" "$3" "$target_id" ;;
    shell) /opt/liljegren-c-decomposition "$1" "$2/components.csv" "$3" decomposition ;;
    *) echo "adapter-error: image runtime is invalid" >&2; exit 2 ;;
  esac
else
  case "${HSB_ADAPTER_RUNTIME}" in
    julia) exec julia --startup-file=no --project=/opt/environment "$adapter" "$@" ;;
    python) exec /opt/venv/bin/python "$adapter" "$@" ;;
    r) exec Rscript --vanilla "$adapter" "$@" ;;
    shell) exec "$adapter" "$@" ;;
    *) echo "adapter-error: image runtime is invalid" >&2; exit 2 ;;
  esac
fi
