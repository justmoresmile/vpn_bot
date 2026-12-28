#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# JustVPN — Full Clean-Server Migration & Disaster Recovery Script
# ==============================================================================
# Restores the entire JustVPN stack on a brand new Ubuntu 24.04 / Debian 12 VPS:
#   - Docker Engine + Docker Compose plugin
#   - Remnawave Panel (/opt/remnawave + PostgreSQL DB)
#   - FastAPI Backend, Telegram Bot, Worker, Mini App (/opt/vpn_bot + .venv + SQLite vpn.db)
#   - Nginx configs + Let's Encrypt SSL certificates + static web roots
#   - Systemd services (justvpn-*) + daily backup cron (/etc/cron.d/justvpn-backup)
#
# Usage:
#   # 1. Dry-run from local backup folder (no changes):
#   bash migrate_new_server.sh --backup-dir /root/backup
#
#   # 2. Live migration from local backup folder:
#   bash migrate_new_server.sh --backup-dir /root/backup --apply
#
#   # 3. Live migration directly from Yandex Disk (auto-downloads latest daily backup):
#   bash migrate_new_server.sh --from-yandex --token "<YANDEX_OAUTH_TOKEN>" --apply
#
#   # 4. Specific snapshot from Yandex Disk:
#   bash migrate_new_server.sh --from-yandex --token "<TOKEN>" --snapshot 20261225-120000 --apply
# ==============================================================================

APPLY=0
FROM_YANDEX=0
BACKUP_DIR=""
YANDEX_TOKEN="${YANDEX_DISK_OAUTH_TOKEN:-}"
YANDEX_REMOTE_DIR="${YANDEX_DISK_REMOTE_DIR:-/JustVPN-Backups}"
SNAPSHOT=""
SKIP_DOCKER_INSTALL=0
SKIP_NGINX=0
ONLY_DOWNLOAD=0

usage() {
  cat <<'EOF'
Usage:
  bash migrate_new_server.sh --backup-dir <dir> [--apply] [options]
  bash migrate_new_server.sh --from-yandex --token <oauth_token> [--snapshot <YYYYMMDD-HHMMSS>] [--apply] [options]

Options:
  --apply                 Execute live restore (default is safe DRY-RUN preview)
  --backup-dir <dir>      Path to local backup directory containing remnawave_db.sql.gz, vpn.db.gz, server_bundle.tar.gz
  --from-yandex           Download latest daily backup directly from Yandex Disk
  --token <token>         Yandex Disk OAuth token (or set env YANDEX_DISK_OAUTH_TOKEN)
  --remote-dir <path>     Yandex Disk root folder (default: /JustVPN-Backups)
  --snapshot <name>       Specific daily folder name (e.g. 20261225-120000); defaults to latest
  --only-download         Download backup from Yandex Disk and stop without restoring
  --skip-docker-install   Do not install Docker (assume already installed)
  --skip-nginx            Do not reload/restart Nginx
  -h, --help              Show this help
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --from-yandex) FROM_YANDEX=1 ;;
    --backup-dir) BACKUP_DIR="${2:-}"; shift ;;
    --token) YANDEX_TOKEN="${2:-}"; shift ;;
    --remote-dir) YANDEX_REMOTE_DIR="${2:-}"; shift ;;
    --snapshot) SNAPSHOT="${2:-}"; shift ;;
    --only-download) ONLY_DOWNLOAD=1 ;;
    --skip-docker-install) SKIP_DOCKER_INSTALL=1 ;;
    --skip-nginx) SKIP_NGINX=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: Unknown argument: $1" >&2; usage; exit 1 ;;
  esac
  shift
done

if [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: Please run this script as root (sudo bash $0 ...)" >&2
  exit 1
fi

if [ "$FROM_YANDEX" -eq 0 ] && [ -z "$BACKUP_DIR" ]; then
  echo "ERROR: Specify either --backup-dir <dir> or --from-yandex --token <oauth_token>" >&2
  usage
  exit 1
fi

# Fallback: read Yandex token from /root/.justvpn-backup.env if present
if [ "$FROM_YANDEX" -eq 1 ] && [ -z "$YANDEX_TOKEN" ] && [ -f /root/.justvpn-backup.env ]; then
  YANDEX_TOKEN="$(grep -E '^YANDEX_DISK_OAUTH_TOKEN=' /root/.justvpn-backup.env | tail -n1 | cut -d= -f2- | tr -d '"\r' || true)"
fi

if [ "$FROM_YANDEX" -eq 1 ] && [ -z "$YANDEX_TOKEN" ]; then
  echo "ERROR: --from-yandex requires --token <YANDEX_OAUTH_TOKEN> or env YANDEX_DISK_OAUTH_TOKEN" >&2
  exit 1
fi

log() {
  echo ""
  echo ">>> $*"
}

echo "================================================================"
echo " JustVPN Full Server Migration"
echo " Mode      : $([ "$APPLY" -eq 1 ] && echo 'APPLY (LIVE MIGRATION)' || echo 'DRY-RUN (preview only, no changes)')"
echo " Source    : $([ "$FROM_YANDEX" -eq 1 ] && echo "Yandex Disk ($YANDEX_REMOTE_DIR)" || echo "Local dir ($BACKUP_DIR)")"
echo " Hostname  : $(hostname) | OS: $(. /etc/os-release 2>/dev/null && echo "${PRETTY_NAME:-unknown}" || uname -s)"
echo "================================================================"

# ------------------------------------------------------------------------------
# Step 0: Download from Yandex Disk if requested
# ------------------------------------------------------------------------------
if [ "$FROM_YANDEX" -eq 1 ]; then
  log "[0/6] Downloading backup from Yandex Disk..."
  if ! command -v python3 >/dev/null 2>&1; then
    if [ "$APPLY" -eq 1 ] || [ "$ONLY_DOWNLOAD" -eq 1 ]; then
      apt-get update -qq && apt-get install -y -qq python3 ca-certificates
    else
      echo "ERROR: python3 is required to query Yandex Disk API." >&2
      exit 1
    fi
  fi

  RESTORE_BASE="/root/justvpn-restore"
  mkdir -p "$RESTORE_BASE"
  chmod 700 "$RESTORE_BASE"

  BACKUP_DIR="$(YANDEX_TOKEN="$YANDEX_TOKEN" YANDEX_REMOTE_DIR="$YANDEX_REMOTE_DIR" SNAPSHOT="$SNAPSHOT" RESTORE_BASE="$RESTORE_BASE" DO_DOWNLOAD="$( [ "$APPLY" -eq 1 ] || [ "$ONLY_DOWNLOAD" -eq 1 ] && echo 1 || echo 0 )" python3 - <<'PYEOF'
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

token = os.environ["YANDEX_TOKEN"].strip()
remote_root = "/" + os.environ["YANDEX_REMOTE_DIR"].strip("/")
requested_snap = os.environ.get("SNAPSHOT", "").strip()
restore_base = Path(os.environ["RESTORE_BASE"])
do_download = os.environ.get("DO_DOWNLOAD", "0") == "1"

headers = {"Authorization": f"OAuth {token}"}

def api_get(url: str) -> dict:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))

daily_url = "https://cloud-api.yandex.net/v1/disk/resources?" + urllib.parse.urlencode({
    "path": f"{remote_root}/daily",
    "limit": 100,
})
data = api_get(daily_url)
items = [i for i in data.get("_embedded", {}).get("items", []) if i.get("type") == "dir"]
if not items:
    sys.stderr.write(f"ERROR: No daily backup folders found in {remote_root}/daily\n")
    sys.exit(1)

items.sort(key=lambda x: x["name"])
if requested_snap:
    chosen = next((i for i in items if i["name"] == requested_snap), None)
    if not chosen:
        sys.stderr.write(f"ERROR: Snapshot '{requested_snap}' not found. Available: {[i['name'] for i in items[-5:]]}\n")
        sys.exit(1)
else:
    chosen = items[-1]

snap_name = chosen["name"]
snap_remote = f"{remote_root}/daily/{snap_name}"
local_dir = restore_base / snap_name
sys.stderr.write(f"Selected Yandex Disk snapshot: {snap_remote}\n")

if not do_download:
    sys.stderr.write(f"[DRY-RUN] Would download files from {snap_remote} into {local_dir}\n")
    print(str(local_dir))
    sys.exit(0)

local_dir.mkdir(parents=True, exist_ok=True)
os.chmod(local_dir, 0o700)

snap_meta = api_get("https://cloud-api.yandex.net/v1/disk/resources?" + urllib.parse.urlencode({
    "path": snap_remote,
    "limit": 100,
}))
for f in snap_meta.get("_embedded", {}).get("items", []):
    if f.get("type") != "file":
        continue
    fname = f["name"]
    fpath = f"{snap_remote}/{fname}"
    dl_meta = api_get("https://cloud-api.yandex.net/v1/disk/resources/download?" + urllib.parse.urlencode({"path": fpath}))
    href = dl_meta["href"]
    dest = local_dir / fname
    sys.stderr.write(f"  Downloading {fname}...\n")
    urllib.request.urlretrieve(href, str(dest))
    os.chmod(dest, 0o600)

# Optionally download latest APK from recovery/ if present
try:
    apk_remote = f"{remote_root}/recovery/justvpn-android-latest.apk"
    dl_meta = api_get("https://cloud-api.yandex.net/v1/disk/resources/download?" + urllib.parse.urlencode({"path": apk_remote}))
    apk_dest = local_dir / "justvpn-android-latest.apk"
    sys.stderr.write("  Downloading recovery/justvpn-android-latest.apk...\n")
    urllib.request.urlretrieve(dl_meta["href"], str(apk_dest))
except Exception:
    sys.stderr.write("  Note: recovery/justvpn-android-latest.apk not found on Yandex Disk (optional).\n")

print(str(local_dir))
PYEOF
)"

  if [ "$ONLY_DOWNLOAD" -eq 1 ]; then
    echo "Download completed: $BACKUP_DIR"
    ls -lh "$BACKUP_DIR"
    exit 0
  fi
fi

# Verify backup directory contents (in APPLY mode or local DRY-RUN)
if [ -d "$BACKUP_DIR" ]; then
  echo "Backup directory contents ($BACKUP_DIR):"
  ls -lh "$BACKUP_DIR"
  for req in remnawave_db.sql.gz remnawave_config.tar.gz vpn.db.gz server_bundle.tar.gz; do
    if [ ! -f "$BACKUP_DIR/$req" ]; then
      echo "WARNING: Missing $req in $BACKUP_DIR"
    fi
  done
elif [ "$APPLY" -eq 1 ]; then
  echo "ERROR: Backup directory does not exist: $BACKUP_DIR" >&2
  exit 1
fi

if [ "$APPLY" -eq 0 ]; then
  cat <<EOF

[DRY-RUN] Planned migration actions:
  1. Install system packages (nginx, certbot, python3-venv, sqlite3, cron, curl) and Docker Engine + Compose.
  2. Extract server_bundle.tar.gz -> /opt/vpn_bot, /etc/nginx/*, /etc/letsencrypt, /etc/systemd/system/justvpn-*.service, /etc/cron.d/justvpn-backup, /var/www/just-cdn, /root/.justvpn-backup.env.
  3. Extract remnawave_config.tar.gz -> /opt/remnawave, start remnawave-db, restore remnawave_db.sql.gz, run 'docker compose up -d'.
  4. Create Python venv (/opt/vpn_bot/.venv), install requirements.txt, restore vpn.db.gz -> /var/lib/vpn-bot/vpn.db.
  5. Enable & start systemd services (justvpn-backend, justvpn-bot, justvpn-worker, justvpn-ipchecker).
  6. Test & reload Nginx, verify services and containers.

Re-run with --apply to execute the migration.
EOF
  exit 0
fi

# ------------------------------------------------------------------------------
# Step 1: Install System Packages & Docker
# ------------------------------------------------------------------------------
log "[1/6] Installing system packages and Docker..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq \
  ca-certificates curl gnupg lsb-release \
  nginx certbot python3-certbot-nginx \
  python3 python3-venv python3-pip \
  sqlite3 gzip tar cron ufw

if [ "$SKIP_DOCKER_INSTALL" -eq 0 ] && ! command -v docker >/dev/null 2>&1; then
  echo "Installing Docker Engine + Docker Compose plugin..."
  install -m 0755 -d /etc/apt/keyrings
  . /etc/os-release
  DISTRO_ID="${ID:-ubuntu}"
  curl -fsSL "https://download.docker.com/linux/${DISTRO_ID}/gpg" -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo \
    "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/${DISTRO_ID} \
    $(. /etc/os-release && echo "${VERSION_CODENAME}") stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -qq
  apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi

systemctl enable --now docker cron

# ------------------------------------------------------------------------------
# Step 2: Restore Server Configs & Code Bundle
# ------------------------------------------------------------------------------
log "[2/6] Restoring server_bundle.tar.gz..."
if [ -f "$BACKUP_DIR/server_bundle.tar.gz" ]; then
  tar -xzpf "$BACKUP_DIR/server_bundle.tar.gz" -C /
  [ -f /opt/vpn_bot/.env ] && chmod 600 /opt/vpn_bot/.env
  [ -f /root/.justvpn-backup.env ] && chmod 600 /root/.justvpn-backup.env
  [ -f /root/.justvpn-watchdog.env ] && chmod 600 /root/.justvpn-watchdog.env
  [ -f /usr/local/bin/xray ] && chmod 755 /usr/local/bin/xray
  chmod +x /opt/vpn_bot/scripts/*.sh /opt/vpn_bot/scripts/*.py 2>/dev/null || true
  mkdir -p /var/www/justvpn-downloads
  if [ -f "$BACKUP_DIR/justvpn-android-latest.apk" ]; then
    cp -a "$BACKUP_DIR/justvpn-android-latest.apk" /var/www/justvpn-downloads/justvpn-android-latest.apk
    chmod 644 /var/www/justvpn-downloads/justvpn-android-latest.apk
  fi
  echo "Server bundle extracted."
else
  echo "ERROR: server_bundle.tar.gz not found in $BACKUP_DIR" >&2
  exit 1
fi

# ------------------------------------------------------------------------------
# Step 3: Restore Remnawave Panel & PostgreSQL
# ------------------------------------------------------------------------------
log "[3/6] Restoring Remnawave Panel (/opt/remnawave)..."
mkdir -p /opt/remnawave
if [ -f "$BACKUP_DIR/remnawave_config.tar.gz" ]; then
  tar -xzpf "$BACKUP_DIR/remnawave_config.tar.gz" -C /opt/remnawave
  [ -f /opt/remnawave/.env ] && chmod 600 /opt/remnawave/.env
fi

if [ -f "$BACKUP_DIR/remnawave_db.sql.gz" ] && [ -f /opt/remnawave/docker-compose.yml ]; then
  cd /opt/remnawave
  PG_USER="postgres"
  PG_DB="postgres"
  if [ -f /opt/remnawave/.env ]; then
    PG_USER="$(grep -E '^POSTGRES_USER=' /opt/remnawave/.env | tail -n1 | cut -d= -f2- | tr -d '"\r' || echo postgres)"
    PG_DB="$(grep -E '^POSTGRES_DB=' /opt/remnawave/.env | tail -n1 | cut -d= -f2- | tr -d '"\r' || echo postgres)"
  fi
  PG_USER="${PG_USER:-postgres}"
  PG_DB="${PG_DB:-postgres}"

  docker compose pull
  docker compose up -d remnawave-db
  echo "Waiting for remnawave-db to become ready..."
  for _ in $(seq 1 60); do
    if docker exec remnawave-db pg_isready -U "$PG_USER" -d "$PG_DB" >/dev/null 2>&1; then
      break
    fi
    sleep 1
  done

  echo "Importing PostgreSQL dump into '$PG_DB'..."
  docker exec -i remnawave-db psql -U "$PG_USER" -d postgres -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$PG_DB' AND pid <> pg_backend_pid();" >/dev/null || true
  docker exec -i remnawave-db psql -U "$PG_USER" -d postgres -c "DROP DATABASE IF EXISTS \"$PG_DB\";"
  docker exec -i remnawave-db psql -U "$PG_USER" -d postgres -c "CREATE DATABASE \"$PG_DB\" OWNER \"$PG_USER\";"
  gunzip -c "$BACKUP_DIR/remnawave_db.sql.gz" | docker exec -i remnawave-db psql -U "$PG_USER" -d "$PG_DB" >/dev/null

  docker compose up -d
  echo "Remnawave containers started."
else
  echo "WARNING: Remnawave DB dump or docker-compose.yml missing — skipping Remnawave start."
fi

# ------------------------------------------------------------------------------
# Step 4: Restore Backend Python venv & SQLite Database
# ------------------------------------------------------------------------------
log "[4/6] Setting up /opt/vpn_bot/.venv and restoring SQLite DB..."
if [ -d /opt/vpn_bot ]; then
  cd /opt/vpn_bot
  if [ ! -x /opt/vpn_bot/.venv/bin/python ]; then
    python3 -m venv /opt/vpn_bot/.venv
  fi
  /opt/vpn_bot/.venv/bin/pip install --upgrade pip -q
  if [ -f /opt/vpn_bot/requirements.txt ]; then
    /opt/vpn_bot/.venv/bin/pip install -r /opt/vpn_bot/requirements.txt -q
  fi
  mkdir -p /opt/vpn_bot/logs
fi

DB_TARGET="/var/lib/vpn-bot/vpn.db"
if [ -f /opt/vpn_bot/.env ]; then
  DB_ENV="$(grep -E '^DATABASE_PATH=' /opt/vpn_bot/.env | tail -n1 | cut -d= -f2- | tr -d '"\r' || true)"
  [ -n "$DB_ENV" ] && DB_TARGET="$DB_ENV"
fi
mkdir -p "$(dirname "$DB_TARGET")"
if [ -f "$DB_TARGET" ]; then
  cp -a "$DB_TARGET" "${DB_TARGET}.pre-migrate.$(date -u +%Y%m%d-%H%M%S).bak"
fi
if [ -f "$BACKUP_DIR/vpn.db.gz" ]; then
  gunzip -c "$BACKUP_DIR/vpn.db.gz" > "${DB_TARGET}.tmp"
  mv "${DB_TARGET}.tmp" "$DB_TARGET"
elif [ -f "$BACKUP_DIR/vpn_latest.db" ]; then
  cp -a "$BACKUP_DIR/vpn_latest.db" "$DB_TARGET"
else
  echo "ERROR: Neither vpn.db.gz nor vpn_latest.db found in $BACKUP_DIR" >&2
  exit 1
fi
chmod 640 "$DB_TARGET"
rm -f "${DB_TARGET}-wal" "${DB_TARGET}-shm"
echo "SQLite database restored to $DB_TARGET"

# ------------------------------------------------------------------------------
# Step 5: Enable & Start Systemd Services
# ------------------------------------------------------------------------------
log "[5/6] Starting JustVPN systemd services..."
systemctl daemon-reload
for svc_file in /etc/systemd/system/justvpn-*.service; do
  [ -f "$svc_file" ] || continue
  svc_name="$(basename "$svc_file")"
  systemctl enable "$svc_name"
  systemctl restart "$svc_name"
done
sleep 2

# ------------------------------------------------------------------------------
# Step 6: Nginx & Verification
# ------------------------------------------------------------------------------
if [ "$SKIP_NGINX" -eq 0 ]; then
  log "[6/6] Testing and reloading Nginx..."
  rm -f /etc/nginx/sites-enabled/default
  if nginx -t; then
    systemctl enable nginx
    systemctl restart nginx
    echo "Nginx is running."
  else
    echo "WARNING: 'nginx -t' failed (most likely missing SSL cert). Run certbot after DNS points to this server."
  fi
fi

echo ""
echo "================================================================"
echo " MIGRATION COMPLETE — STATUS CHECK"
echo "================================================================"
docker ps --format 'table {{.Names}}\t{{.Status}}' || true
echo ""
for svc_file in /etc/systemd/system/justvpn-*.service; do
  [ -f "$svc_file" ] || continue
  svc_name="$(basename "$svc_file")"
  printf "  %-30s %s\n" "$svc_name" "$(systemctl is-active "$svc_name" || true)"
done
printf "  %-30s %s\n" "nginx.service" "$(systemctl is-active nginx || true)"

# Send live migration completion report to Admin in Telegram
if [ -x /opt/vpn_bot/.venv/bin/python ] && [ -f /opt/vpn_bot/scripts/watchdog_agent.py ]; then
  NEW_IP="$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
  echo ""
  echo "Sending migration completion report to Telegram (new IP: $NEW_IP)..."
  /opt/vpn_bot/.venv/bin/python - <<PYEOF || true
import sys
sys.path.insert(0, "/opt/vpn_bot/scripts")
import watchdog_agent as wa
agent = wa.WatchdogAgent(wa.Config())
msg = agent.build_status_report(f"✅ Переезд JustVPN завершён (IP: $NEW_IP)", fresh_quality=False)
msg += "\n\n👉 <b>Переключите DNS A-записи</b> (just-cdn.com, app.just-cdn.com, panel.just-cdn.com) на <code>$NEW_IP</code>."
agent.send_telegram(msg)
PYEOF
fi

cat <<'EOF'

================================================================
 NEXT STEPS AFTER MIGRATION (MANUAL CHECKLIST):
================================================================
1. DNS: Point A-records to this new server IP:
     - just-cdn.com
     - app.just-cdn.com
     - panel.just-cdn.com
2. Firewall / Ports: Ensure TCP 22, 80, 443 are open on the new VPS.
3. VPN Nodes: If your Remnawave nodes restrict management port access by
   panel IP (ufw/iptables), allow the new panel server IP on each node.
4. Verify live endpoints after DNS propagation:
     - https://panel.just-cdn.com
     - https://app.just-cdn.com/api/v1/app/update
     - Test Telegram bot (/start) and payment webhook.
5. SSL auto-renewal test (after DNS propagation):
     certbot renew --dry-run
================================================================
EOF
