#!/usr/bin/env bash
set -uo pipefail
exec /usr/bin/python3 "${OPS_HOME:-/opt/nami/ops}/restore_db.py" "$@"
