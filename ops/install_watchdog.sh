#!/usr/bin/env bash
set -euo pipefail

OPS_HOME="${OPS_HOME:-/opt/nami/ops}"
CRON_FILE="/etc/cron.d/nami-watchdog"
DRY_RUN=0

for arg in "$@"; do
    if [ "$arg" = "--dry-run" ]; then
        DRY_RUN=1
    fi
done

CRON_CONTENT="SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
OPS_HOME=$OPS_HOME
*/2 * * * * root /usr/bin/bash \$OPS_HOME/watchdog.sh >/dev/null 2>&1
15 4 * * * root /usr/bin/bash \$OPS_HOME/backup_db.sh >/dev/null 2>&1
# One GitHub issue for each class of production error: off until ERROR_ISSUES_REPO is set in .env; needs gh signed in for root.
*/30 * * * * root /usr/bin/python3 \$OPS_HOME/error_issues.py >> \$OPS_HOME/../run/error_issues.log 2>&1
"

if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] Target directory: $OPS_HOME"
    echo "[dry-run] Target cron file: $CRON_FILE"
    echo "--- cron content preview ---"
    printf "%s" "$CRON_CONTENT"
    echo "----------------------------"
    exit 0
fi

mkdir -p "$OPS_HOME" /opt/nami/run /opt/nami/backups
chmod 700 "$OPS_HOME" 2>/dev/null || true
chown root:root "$OPS_HOME" 2>/dev/null || true

# The watchdog tells the owner when no backup exists. The first scheduled one runs at 04:15, so a new installation makes
# its first backup here, before the watchdog starts.
if [ -s /opt/nami/data/bot.db ] && ! compgen -G "/opt/nami/backups/bot-*.db" > /dev/null; then
    bash "$OPS_HOME/backup_db.sh" || echo "The first backup did not work. The watchdog tells the owner until one works." >&2
fi

printf "%s" "$CRON_CONTENT" > "$CRON_FILE"
chmod 644 "$CRON_FILE"
chown root:root "$CRON_FILE" 2>/dev/null || true

# Self-check syntax
if [ -f "$OPS_HOME/watchdog.sh" ]; then
    bash -n "$OPS_HOME/watchdog.sh" 2>/dev/null || true
fi
if [ -f "$OPS_HOME/install_watchdog.sh" ]; then
    bash -n "$OPS_HOME/install_watchdog.sh" 2>/dev/null || true
fi

echo "=== Cron file content ($CRON_FILE) ==="
cat "$CRON_FILE"
echo "=== Cron service status ==="
systemctl is-active cron 2>/dev/null || true
