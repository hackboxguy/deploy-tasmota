#!/usr/bin/env bash
# Thin wrapper: runs deploy-tasmota.py inside the venv created by setup.sh.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$HERE/.venv/bin/python"
if [[ ! -x "$PY" ]] || ! "$PY" -c 'import esptool, serial' 2>/dev/null; then
    echo "[deploy] dependencies missing: run ./setup.sh first" >&2
    exit 1
fi
exec "$PY" "$HERE/deploy-tasmota.py" "$@"
