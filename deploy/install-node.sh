#!/usr/bin/env bash
set -Eeuo pipefail

REMNA_DIR="/opt/remnanode"
TMP_COMPOSE="/tmp/remnanode-compose.yml"

restore_apt_services() {
    echo
    echo "Возвращаю автоматические обновления Ubuntu..."
    systemctl start apt-daily.timer 2>/dev/null || true
    systemctl start apt-daily-upgrade.timer 2>/dev/null || true
    systemctl start unattended-upgrades.service 2>/dev/null || true
}

trap restore_apt_services EXIT

echo
echo "============================================================"
echo "      JUSTVPN / REMNAWAVE NODE AUTO-INSTALLER"
echo "============================================================"
echo

if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: запусти скрипт от root"
    exit 1
fi

export DEBIAN_FRONTEND=noninteractive


echo "[1/9] Временно останавливаю автоматические обновления Ubuntu..."

systemctl stop apt-daily.timer 2>/dev/null || true
systemctl stop apt-daily-upgrade.timer 2>/dev/null || true
systemctl stop apt-daily.service 2>/dev/null || true
systemctl stop apt-daily-upgrade.service 2>/dev/null || true
systemctl stop unattended-upgrades.service 2>/dev/null || true

sleep 2

if pgrep -x unattended-upgr >/dev/null 2>&1; then
    echo "Останавливаю unattended-upgrades..."
    pkill -TERM -x unattended-upgr || true
    sleep 3
fi

if pgrep -x dpkg >/dev/null 2>&1; then
    echo "dpkg сейчас завершает операцию. Жду..."
    while pgrep -x dpkg >/dev/null 2>&1; do
        sleep 2
    done
fi

for i in {1..15}; do
    if ! fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1 \
       && ! fuser /var/lib/dpkg/lock >/dev/null 2>&1 \
       && ! fuser /var/cache/apt/archives/lock >/dev/null 2>&1; then
        break
    fi
    echo "Жду освобождения apt/dpkg... ($i/15)"
    sleep 2
done

dpkg --configure -a || true


echo
echo "[2/9] Обновление системы и установка утилит..."

apt-get update

apt-get install -y \
    curl \
    ca-certificates \
    gnupg \
    jq \
    htop \
    mtr-tiny \
    tcpdump \
    iproute2 \
    nftables \
    logrotate \
    openssl \
    unzip \
    psmisc

timedatectl set-ntp true || true


echo
echo "[3/9] Настройка BBR и сети..."

modprobe tcp_bbr || true

cat >/etc/modules-load.d/bbr.conf <<'EOT'
tcp_bbr
EOT

cat >/etc/sysctl.d/99-justvpn-node.conf <<'EOT'
# ============================================================
# JustVPN Remnawave / Xray Node tuning
# ============================================================

# BBR
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr

# TCP buffers
net.core.rmem_max = 33554432
net.core.wmem_max = 33554432

net.ipv4.tcp_rmem = 4096 87380 33554432
net.ipv4.tcp_wmem = 4096 65536 33554432

# Queues
net.core.somaxconn = 8192
net.core.netdev_max_backlog = 16384
net.ipv4.tcp_max_syn_backlog = 8192

# Local ports
net.ipv4.ip_local_port_range = 10240 65535

# MTU discovery
net.ipv4.tcp_mtu_probing = 1

# TCP Fast Open
net.ipv4.tcp_fastopen = 3

# Keepalive
net.ipv4.tcp_keepalive_time = 600
net.ipv4.tcp_keepalive_intvl = 30
net.ipv4.tcp_keepalive_probes = 5

# FIN
net.ipv4.tcp_fin_timeout = 30

# Conntrack
net.netfilter.nf_conntrack_max = 262144

# Forwarding
net.ipv4.ip_forward = 1
net.ipv6.conf.all.forwarding = 1

# Redirect protection
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.default.accept_redirects = 0

net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.default.send_redirects = 0

net.ipv4.conf.all.accept_source_route = 0
net.ipv4.conf.default.accept_source_route = 0
EOT

sysctl --system >/dev/null


echo
echo "[4/9] Настройка системных лимитов..."

cat >/etc/security/limits.d/99-justvpn-node.conf <<'EOT'
* soft nofile 1048576
* hard nofile 1048576

root soft nofile 1048576
root hard nofile 1048576
EOT

mkdir -p /etc/systemd/system/docker.service.d

cat >/etc/systemd/system/docker.service.d/limits.conf <<'EOT'
[Service]
LimitNOFILE=1048576
LimitNPROC=1048576
EOT

systemctl daemon-reload


echo
echo "[5/9] Проверка SWAP..."

RAM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
SWAP_MB=$(awk '/SwapTotal/ {print int($2/1024)}' /proc/meminfo)

echo "RAM: ${RAM_MB} MB"
echo "SWAP: ${SWAP_MB} MB"

if [ "$RAM_MB" -lt 1900 ] && [ "$SWAP_MB" -lt 256 ]; then
    echo "Создаю SWAP 1G..."

    if [ ! -f /swapfile ]; then
        fallocate -l 1G /swapfile || \
            dd if=/dev/zero of=/swapfile bs=1M count=1024
    fi

    chmod 600 /swapfile

    if ! swapon --show | grep -q '/swapfile'; then
        mkswap /swapfile >/dev/null 2>&1 || true
        swapon /swapfile
    fi

    if ! grep -q '^/swapfile ' /etc/fstab; then
        echo '/swapfile none swap sw 0 0' >> /etc/fstab
    fi

    cat >/etc/sysctl.d/98-justvpn-memory.conf <<'EOT'
vm.swappiness = 10
vm.vfs_cache_pressure = 50
EOT

    sysctl --system >/dev/null
else
    echo "SWAP создавать не требуется."
fi


echo
echo "[6/9] Установка Docker..."

if ! command -v docker >/dev/null 2>&1; then
    curl -fsSL https://get.docker.com | sh
else
    echo "Docker уже установлен."
fi

systemctl enable docker >/dev/null 2>&1 || true
systemctl restart docker


echo
echo "[7/9] Настройка Docker..."

mkdir -p /etc/docker

if [ ! -f /etc/docker/daemon.json ]; then
cat >/etc/docker/daemon.json <<'EOT'
{
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "50m",
    "max-file": "5"
  }
}
EOT
else
    echo "/etc/docker/daemon.json уже существует. Не перезаписываю."
fi

systemctl restart docker

# Ограничение размера системного журнала (journald), чтобы не забивал диск
mkdir -p /etc/systemd/journald.conf.d
cat >/etc/systemd/journald.conf.d/99-justvpn-limit.conf <<'EOT'
[Journal]
SystemMaxUse=200M
MaxRetentionSec=14day
EOT
systemctl restart systemd-journald 2>/dev/null || true
journalctl --vacuum-size=200M >/dev/null 2>&1 || true

# Еженедельная автоочистка неиспользуемых Docker-образов
mkdir -p /etc/cron.weekly
cat >/etc/cron.weekly/justvpn-docker-prune <<'EOT'
#!/usr/bin/env bash
docker image prune -f >/dev/null 2>&1 || true
EOT
chmod +x /etc/cron.weekly/justvpn-docker-prune


echo
echo "[8/9] Подготовка Remnawave Node..."

mkdir -p "$REMNA_DIR"
cd "$REMNA_DIR"

echo
echo "============================================================"
echo "      ВСТАВЬ docker-compose.yml ИЗ ПАНЕЛИ REMNAWAVE"
echo "============================================================"
echo
echo "  1. Скопируй docker-compose.yml в панели Remnawave"
echo "  2. Просто вставь его сюда (ПКМ или Ctrl+Shift+V)"
echo "  3. Ничего дописывать и нажимать Enter не нужно — через 2 сек"
echo "     после вставки установка продолжится АВТОМАТИЧЕСКИ!"
echo
echo "============================================================"
echo

read_tty_paste() {
    local out_file="$1"
    python3 - "$out_file" <<'PYEOF'
import os, sys, select, termios, tty

out_path = sys.argv[1]
fd = os.open('/dev/tty', os.O_RDWR)
old_attrs = termios.tcgetattr(fd)
buf = bytearray()
try:
    tty.setcbreak(fd)
    # Wait for first byte (ignore leading whitespace/newlines)
    while True:
        r, _, _ = select.select([fd], [], [], None)
        if fd in r:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            # Handle Ctrl+C / Ctrl+D
            if b'\x03' in chunk:
                raise KeyboardInterrupt
            if b'\x04' in chunk:
                buf.extend(chunk.replace(b'\x04', b''))
                break
            buf.extend(chunk)
            if buf.strip():
                break

    # Keep reading until 2.0 seconds of silence after the last pasted byte
    while True:
        r, _, _ = select.select([fd], [], [], 2.0)
        if not r:
            break
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        if b'\x03' in chunk:
            raise KeyboardInterrupt
        if b'\x04' in chunk:
            buf.extend(chunk.replace(b'\x04', b''))
            break
        buf.extend(chunk)
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
    os.close(fd)

text = buf.decode('utf-8', errors='replace')
# Strip bracketed-paste markers and Windows CR
text = text.replace('\x1b[200~', '').replace('\x1b[201~', '').replace('\r\n', '\n').replace('\r', '\n')
lines = [l for l in text.split('\n') if l.strip() != 'EOF_COMPOSE']
clean = '\n'.join(lines).strip()
with open(out_path, 'w', encoding='utf-8') as f:
    if clean:
        f.write(clean + '\n')
PYEOF
}

while true; do
    : > "$TMP_COMPOSE"
    read_tty_paste "$TMP_COMPOSE"

    if [ ! -s "$TMP_COMPOSE" ]; then
        echo "Пустой ввод — вставь docker-compose.yml ещё раз:"
        continue
    fi

    cp "$TMP_COMPOSE" "$REMNA_DIR/docker-compose.yml"

    echo
    echo "Вставка принята! Проверяю docker-compose.yml..."

    if ! docker compose -f "$REMNA_DIR/docker-compose.yml" config >/tmp/remnanode-compose-check.txt 2>&1; then
        echo
        echo "============================================================"
        echo "ERROR: ошибка в docker-compose.yml"
        echo "============================================================"
        cat /tmp/remnanode-compose-check.txt
        echo
        echo "Скопируй docker-compose.yml из панели и вставь ещё раз:"
        echo
        continue
    fi

    # Проверяем наличие SECRET_KEY (в самом compose или через env_file .env)
    if grep -qE 'SECRET_KEY[=:]\s*["'"'"']?[A-Za-z0-9+/=._-]{20,}' "$REMNA_DIR/docker-compose.yml"; then
        echo "Compose и SECRET_KEY корректны! Продолжаю установку..."
        break
    elif grep -q 'env_file' "$REMNA_DIR/docker-compose.yml"; then
        echo
        echo "В compose используется .env — вставь содержимое .env (или строку SECRET_KEY=...):"
        : > "$REMNA_DIR/.env"
        read_tty_paste "$REMNA_DIR/.env"
        if grep -qE 'SECRET_KEY=' "$REMNA_DIR/.env"; then
            echo ".env с SECRET_KEY сохранён! Продолжаю установку..."
            break
        else
            echo "ERROR: в .env не найден SECRET_KEY. Вставь docker-compose.yml ещё раз:"
            continue
        fi
    else
        echo
        echo "============================================================"
        echo "ERROR: в docker-compose.yml отсутствует или обрезался SECRET_KEY!"
        echo "============================================================"
        echo "Скопируй docker-compose.yml полностью (включая строку SECRET_KEY) и вставь ещё раз:"
        echo
    fi
done


echo
echo "[9/9] Запуск Remnawave Node..."

# Проверка занятости порта 443 до запуска ноды
if ss -lntup 2>/dev/null | grep -qE '[:.]443\s'; then
    echo "ВНИМАНИЕ: порт 443 уже занят:"
    ss -lntup 2>/dev/null | grep -E '[:.]443\s' || true
    for svc in apache2 nginx; do
        if systemctl is-active --quiet "$svc" 2>/dev/null; then
            echo "Останавливаю и отключаю предустановленный $svc, чтобы освободить порт 443..."
            systemctl stop "$svc" 2>/dev/null || true
            systemctl disable "$svc" 2>/dev/null || true
        fi
    done
fi

docker compose pull
docker compose down --remove-orphans || true
docker compose up -d

echo
echo "Жду запуск ноды..."
sleep 8


echo
echo "============================================================"
echo "                    ПРОВЕРКА"
echo "============================================================"

echo
echo "===== PUBLIC IP & TIME ====="
NODE_IP=$(curl -4 -fsSL --max-time 5 https://api.ipify.org 2>/dev/null || curl -4 -fsSL --max-time 5 https://ifconfig.me 2>/dev/null || echo "unknown")
echo "Public IPv4: $NODE_IP"
timedatectl status 2>/dev/null | grep -E 'Local time|Universal time|System clock synchronized|NTP service' || date

echo
echo "===== CONTAINERS ====="
docker compose ps

echo
echo "===== BBR ====="
echo -n "Congestion control: "
sysctl -n net.ipv4.tcp_congestion_control
echo -n "Qdisc: "
sysctl -n net.ipv4.tcp_congestion_control >/dev/null && sysctl -n net.core.default_qdisc

echo
echo "BBR module:"
lsmod | grep bbr || true

echo
echo "===== PORTS ====="
ss -lntup | grep -E 'rw-node|rw-core|xray|:443|:7111' || true

echo
echo "===== MEMORY ====="
free -h

echo
echo "===== DISK ====="
df -h /

echo
echo "===== NODE LOGS ====="
docker compose logs --tail 80

echo
echo "============================================================"
echo "          JUSTVPN NODE INSTALL COMPLETED"
echo "============================================================"
echo
echo "Каталог:   $REMNA_DIR"
echo "Статус:    cd $REMNA_DIR && docker compose ps"
echo "Логи:      cd $REMNA_DIR && docker compose logs -f"
echo "Перезапуск: cd $REMNA_DIR && docker compose restart"
echo "Обновление: cd $REMNA_DIR && docker compose pull && docker compose up -d"
echo "============================================================"
