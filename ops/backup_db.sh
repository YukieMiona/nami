#!/usr/bin/env bash
set -uo pipefail
exec /usr/bin/python3 "${OPS_HOME:-/opt/nami/ops}/backup_db.py" "$@"
