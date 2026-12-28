#!/usr/bin/env bash
set -euo pipefail

BACKUP_ROOT="${JUSTVPN_BACKUP_DIR:-/root/backups/justvpn-auto}"
DAILY_DIR="$BACKUP_ROOT/daily"
TS="$(date -u +%Y%m%d-%H%M%S)"
RUN_DIR="$DAILY_DIR/$TS"

mkdir -p "$RUN_DIR"
chmod 700 "$BACKUP_ROOT" "$DAILY_DIR" "$RUN_DIR"

# 1. Remnawave PostgreSQL dump
if docker ps --format '{{.Names}}' | grep -qx 'remnawave-db'; then
  PG_USER="postgres"
  PG_DB="postgres"
  if [ -f /opt/remnawave/.env ]; then
    PG_USER="$(grep -E '^POSTGRES_USER=' /opt/remnawave/.env | tail -n1 | cut -d= -f2- | tr -d '"\r' || echo postgres)"
    PG_DB="$(grep -E '^POSTGRES_DB=' /opt/remnawave/.env | tail -n1 | cut -d= -f2- | tr -d '"\r' || echo postgres)"
  fi
  PG_USER="${PG_USER:-postgres}"
  PG_DB="${PG_DB:-postgres}"
  docker exec remnawave-db pg_dump -U "$PG_USER" -d "$PG_DB" | gzip -9 > "$RUN_DIR/remnawave_db.sql.gz"
  chmod 600 "$RUN_DIR/remnawave_db.sql.gz"
fi

# 2. Remnawave config files (.env + docker-compose)
if [ -d /opt/remnawave ]; then
  tar -czf "$RUN_DIR/remnawave_config.tar.gz" -C /opt/remnawave \
    $(ls -A /opt/remnawave | grep -E '^(\.env|docker-compose.*\.ya?ml)$' || true) 2>/dev/null || true
  chmod 600 "$RUN_DIR/remnawave_config.tar.gz" 2>/dev/null || true
fi

# 3. Backend SQLite hot backup + paid users JSON export
cd /opt/vpn_bot
if [ -x /opt/vpn_bot/venv/bin/python ]; then
  PY=/opt/vpn_bot/venv/bin/python
elif [ -x /opt/vpn_bot/.venv/bin/python ]; then
  PY=/opt/vpn_bot/.venv/bin/python
else
  PY=python3
fi

"$PY" - <<PYEOF
import shutil, sys
sys.path.insert(0, '/opt/vpn_bot')
from app.services.backup_service import backup_paid_users_snapshot
res = backup_paid_users_snapshot(reason='daily')
shutil.copy2(res['latest'], '$RUN_DIR/paid_users.json')
shutil.copy2('/root/backups/justvpn-auto/payments/vpn_latest.db', '$RUN_DIR/vpn.db')
print(f"PAID_USERS_BACKED_UP={res['paid_users_count']}")
PYEOF

gzip -9 "$RUN_DIR/vpn.db"
chmod 600 "$RUN_DIR/vpn.db.gz" "$RUN_DIR/paid_users.json"

# 4. Full server configuration & code bundle (for zero-to-live migration to a new VPS)
BUNDLE_PATHS=()
for p in \
  /opt/vpn_bot \
  /etc/nginx/sites-available \
  /etc/nginx/sites-enabled \
  /etc/nginx/conf.d \
  /etc/letsencrypt \
  /etc/cron.d/justvpn-backup \
  /var/www/just-cdn \
  /var/www/justvpn-register \
  /var/www/justvpn-downloads/install-node.sh \
  /opt/justvpn-ipchecker \
  /usr/local/bin/xray \
  /root/.justvpn-backup.env \
  /root/.justvpn-watchdog.env; do
  if [ -e "$p" ]; then
    BUNDLE_PATHS+=("${p#/}")
  fi
done
for svc in /etc/systemd/system/justvpn-*.service; do
  if [ -f "$svc" ]; then
    BUNDLE_PATHS+=("${svc#/}")
  fi
done

if [ "${#BUNDLE_PATHS[@]}" -gt 0 ]; then
  tar -czf "$RUN_DIR/server_bundle.tar.gz" -C / \
    --exclude='opt/vpn_bot/.venv' \
    --exclude='opt/vpn_bot/venv' \
    --exclude='opt/vpn_bot/.git' \
    --exclude='opt/vpn_bot/logs' \
    --exclude='opt/vpn_bot/miniapp/node_modules' \
    --exclude='*/__pycache__' \
    --exclude='opt/vpn_bot/*.db' \
    "${BUNDLE_PATHS[@]}" 2>/dev/null || true
  chmod 600 "$RUN_DIR/server_bundle.tar.gz" 2>/dev/null || true
fi

# 5. Upload to Yandex Disk (if /root/.justvpn-backup.env is configured)
if [ -x /opt/vpn_bot/scripts/upload_yandex_disk.py ]; then
  "$PY" /opt/vpn_bot/scripts/upload_yandex_disk.py \
    --remote-subdir "daily/$TS" \
    "$RUN_DIR/remnawave_db.sql.gz" \
    "$RUN_DIR/remnawave_config.tar.gz" \
    "$RUN_DIR/vpn.db.gz" \
    "$RUN_DIR/paid_users.json" \
    "$RUN_DIR/server_bundle.tar.gz" || echo "WARNING: Yandex Disk upload failed (local backup preserved)"
fi

# 6. Retain last 30 daily backups
find "$DAILY_DIR" -mindepth 1 -maxdepth 1 -type d -mtime +30 -exec rm -rf {} +

echo "BACKUP_OK dir=$RUN_DIR"
ls -lh "$RUN_DIR"
