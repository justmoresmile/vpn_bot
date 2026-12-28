#!/usr/bin/env bash
set -euo pipefail

# Full Disaster Recovery script for JustVPN (Remnawave Panel + Backend SQLite)
#
# Usage:
#   ./restore_all.sh /path/to/backup_dir               # Safe dry-run preview (default)
#   ./restore_all.sh /path/to/backup_dir --apply       # Perform actual restore
#   ./restore_all.sh /path/to/backup_dir --apply --panel-only
#   ./restore_all.sh /path/to/backup_dir --apply --backend-only

BACKUP_DIR="${1:-}"
shift || true

APPLY=0
RESTORE_PANEL=1
RESTORE_BACKEND=1

for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    --panel-only) RESTORE_BACKEND=0 ;;
    --backend-only) RESTORE_PANEL=0 ;;
    *) echo "Unknown argument: $arg" >&2; exit 1 ;;
  esac
done

if [ -z "$BACKUP_DIR" ] || [ ! -d "$BACKUP_DIR" ]; then
  echo "Usage: $0 <backup_dir> [--apply] [--panel-only|--backend-only]" >&2
  echo "Example: $0 /root/backups/justvpn-auto/daily/20261225-105146 --apply" >&2
  exit 1
fi

echo "=== JustVPN Disaster Recovery ==="
echo "Backup dir : $BACKUP_DIR"
echo "Mode       : $([ "$APPLY" -eq 1 ] && echo 'APPLY (LIVE RESTORE)' || echo 'DRY-RUN (no changes)')"
echo "Components : panel=$RESTORE_PANEL backend=$RESTORE_BACKEND"
ls -lh "$BACKUP_DIR"

if [ "$RESTORE_PANEL" -eq 1 ]; then
  echo ""
  echo "--- [1/2] Remnawave Panel ---"
  if [ ! -f "$BACKUP_DIR/remnawave_db.sql.gz" ]; then
    echo "WARNING: remnawave_db.sql.gz not found in $BACKUP_DIR"
  else
    echo "Found remnawave_db.sql.gz ($(du -h "$BACKUP_DIR/remnawave_db.sql.gz" | awk '{print $1}'))"
  fi
  if [ -f "$BACKUP_DIR/remnawave_config.tar.gz" ]; then
    echo "Found remnawave_config.tar.gz"
  fi

  if [ "$APPLY" -eq 1 ]; then
    mkdir -p /opt/remnawave
    if [ -f "$BACKUP_DIR/remnawave_config.tar.gz" ]; then
      tar -xzf "$BACKUP_DIR/remnawave_config.tar.gz" -C /opt/remnawave
      echo "Restored /opt/remnawave config files."
    fi

    if [ -f "$BACKUP_DIR/remnawave_db.sql.gz" ]; then
      cd /opt/remnawave
      PG_USER="postgres"
      PG_DB="postgres"
      if [ -f /opt/remnawave/.env ]; then
        PG_USER="$(grep -E '^POSTGRES_USER=' /opt/remnawave/.env | tail -n1 | cut -d= -f2- | tr -d '"\r' || echo postgres)"
        PG_DB="$(grep -E '^POSTGRES_DB=' /opt/remnawave/.env | tail -n1 | cut -d= -f2- | tr -d '"\r' || echo postgres)"
      fi
      PG_USER="${PG_USER:-postgres}"
      PG_DB="${PG_DB:-postgres}"

      docker compose stop remnawave || true
      docker compose up -d remnawave-db
      echo "Waiting for remnawave-db to become ready..."
      for _ in $(seq 1 30); do
        if docker exec remnawave-db pg_isready -U "$PG_USER" -d "$PG_DB" >/dev/null 2>&1; then
          break
        fi
        sleep 1
      done

      echo "Resetting and restoring PostgreSQL database '$PG_DB'..."
      docker exec -i remnawave-db psql -U "$PG_USER" -d postgres -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$PG_DB' AND pid <> pg_backend_pid();" >/dev/null || true
      docker exec -i remnawave-db psql -U "$PG_USER" -d postgres -c "DROP DATABASE IF EXISTS \"$PG_DB\";"
      docker exec -i remnawave-db psql -U "$PG_USER" -d postgres -c "CREATE DATABASE \"$PG_DB\" OWNER \"$PG_USER\";"
      gunzip -c "$BACKUP_DIR/remnawave_db.sql.gz" | docker exec -i remnawave-db psql -U "$PG_USER" -d "$PG_DB" >/dev/null

      docker compose up -d
      echo "Remnawave panel started."
    fi
  else
    echo "[DRY-RUN] Would extract remnawave_config.tar.gz -> /opt/remnawave, recreate Postgres DB, import remnawave_db.sql.gz, and run 'docker compose up -d'."
  fi
fi

if [ "$RESTORE_BACKEND" -eq 1 ]; then
  echo ""
  echo "--- [2/2] Backend SQLite (vpn.db) ---"
  DB_TARGET="/var/lib/vpn-bot/vpn.db"
  if [ -f /opt/vpn_bot/.env ]; then
    DB_ENV="$(grep -E '^DATABASE_PATH=' /opt/vpn_bot/.env | tail -n1 | cut -d= -f2- | tr -d '"\r' || true)"
    [ -n "$DB_ENV" ] && DB_TARGET="$DB_ENV"
  fi
  echo "Target SQLite DB: $DB_TARGET"

  if [ "$APPLY" -eq 1 ]; then
    systemctl stop justvpn-backend.service justvpn-bot.service justvpn-worker.service || true
    mkdir -p "$(dirname "$DB_TARGET")"
    if [ -f "$DB_TARGET" ]; then
      cp -a "$DB_TARGET" "${DB_TARGET}.pre-restore.$(date -u +%Y%m%d-%H%M%S).bak"
    fi
    if [ -f "$BACKUP_DIR/vpn.db.gz" ]; then
      gunzip -c "$BACKUP_DIR/vpn.db.gz" > "${DB_TARGET}.tmp"
      mv "${DB_TARGET}.tmp" "$DB_TARGET"
    elif [ -f "$BACKUP_DIR/vpn_latest.db" ]; then
      cp -a "$BACKUP_DIR/vpn_latest.db" "$DB_TARGET"
    else
      echo "ERROR: neither vpn.db.gz nor vpn_latest.db found in $BACKUP_DIR" >&2
      exit 1
    fi
    chmod 640 "$DB_TARGET" || true
    rm -f "${DB_TARGET}-wal" "${DB_TARGET}-shm"
    systemctl start justvpn-backend.service justvpn-bot.service justvpn-worker.service
    sleep 2
    systemctl is-active justvpn-backend.service justvpn-bot.service justvpn-worker.service
    echo "Backend SQLite restored and services restarted."
  else
    echo "[DRY-RUN] Would stop justvpn-* services, backup existing $DB_TARGET, restore vpn.db.gz -> $DB_TARGET, and restart justvpn-* services."
  fi
fi

echo ""
echo "=== DONE ($([ "$APPLY" -eq 1 ] && echo 'APPLIED' || echo 'DRY-RUN')) ==="
