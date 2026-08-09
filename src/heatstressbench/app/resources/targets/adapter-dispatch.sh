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

case "${HSB_ADAPTER_RUNTIME}" in
  julia) exec julia --startup-file=no --project=/opt/environment "$adapter" "$@" ;;
  python) exec /opt/venv/bin/python "$adapter" "$@" ;;
  r) exec Rscript --vanilla "$adapter" "$@" ;;
  shell) exec "$adapter" "$@" ;;
  *) echo "adapter-error: image runtime is invalid" >&2; exit 2 ;;
esac
