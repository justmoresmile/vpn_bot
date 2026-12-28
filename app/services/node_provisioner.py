from __future__ import annotations

import ipaddress
import random
import re
import time
from pathlib import Path
from typing import Awaitable, Callable

import httpx
import paramiko
from loguru import logger

from app.services.remnawave_client import remnawave_client

PANEL_IP = "78.17.209.190"
RU_RELAY_IP = "163.5.120.156"
RU_RELAY_PORT_START = 8443
IPCHECKER_URL = "http://127.0.0.1:8765/api/check"
IPCHECKER_SUBNET_URL = "http://127.0.0.1:8765/api/check-subnet"
DEFAULT_PROFILE_UUID = "c0245da4-091a-4933-866c-62bd3e89cd6f"
DEFAULT_INBOUND_UUID = "f0e45772-081b-4637-9630-6405d60c740d"

COUNTRY_FLAGS = {
    "NL": "🇳🇱",
    "DE": "🇩🇪",
    "FI": "🇫🇮",
    "FR": "🇫🇷",
    "PL": "🇵🇱",
    "SE": "🇸🇪",
    "GB": "🇬🇧",
    "US": "🇺🇸",
    "CH": "🇨🇭",
    "AT": "🇦🇹",
    "CZ": "🇨🇿",
    "LV": "🇱🇻",
    "LT": "🇱🇹",
    "EE": "🇪🇪",
    "TR": "🇹🇷",
    "SG": "🇸🇬",
    "JP": "🇯🇵",
}


def _collect_admin_pubkeys() -> str:
    keys: list[str] = []
    for path in (
        Path("/root/.ssh/authorized_keys"),
        Path("/root/.ssh/id_ed25519.pub"),
    ):
        if path.is_file():
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if s and not s.startswith("#") and s not in keys:
                    keys.append(s)
    return "\n".join(keys)


def _check_ru_subnet(ip: str) -> tuple[bool, str]:
    try:
        r = httpx.post(
            IPCHECKER_SUBNET_URL,
            json={"ip": ip},
            timeout=30.0,
        )
        r.raise_for_status()
        d = r.json()
        ok = d.get("status") == "clean"
        detail = str(d.get("detail") or d.get("badge") or "")
        return ok, detail
    except Exception as exc:
        return True, f"пропущено ({type(exc).__name__})"


def _check_ru_ip(ip: str, port: int = 443) -> tuple[bool, str]:
    try:
        r = httpx.post(
            IPCHECKER_URL,
            json={"target": ip, "port": port, "mode": "own_ru", "force": True},
            timeout=25.0,
        )
        r.raise_for_status()
        v = r.json().get("verdict") or {}
        label = str(v.get("label") or "")
        rtt = v.get("avg_rtt_ms")
        up = label.upper()
        ok = ("ДОСТУП ЕСТЬ" in up) or ("ПОРТ ЗАКРЫТ" in up)
        detail = f"{label} ({round(rtt)} мс)" if rtt else label
        return ok, detail
    except Exception as exc:
        return True, f"пропущено ({type(exc).__name__})"


def _ensure_country_flag_asset(country_code: str) -> None:
    """Downloads a small 80px PNG flag to /var/www/justvpn-downloads/flags/{cc}.png if missing."""
    cc = country_code.strip().lower()
    if len(cc) != 2 or not cc.isalpha() or cc == "xx":
        return
    flags_dir = Path("/var/www/justvpn-downloads/flags")
    target = flags_dir / f"{cc}.png"
    if target.is_file():
        return
    try:
        flags_dir.mkdir(parents=True, exist_ok=True)
        r = httpx.get(f"https://flagcdn.com/w80/{cc}.png", timeout=8.0)
        if r.status_code == 200 and len(r.content) > 100:
            target.write_bytes(r.content)
            target.chmod(0o644)
    except Exception:
        pass


def _detect_country(ip: str) -> tuple[str, str]:
    try:
        r = httpx.get(f"https://ipinfo.io/{ip}/json", timeout=6.0)
        if r.status_code == 200:
            d = r.json()
            cc = str(d.get("country") or "XX").upper()[:2]
            org = str(d.get("org") or "")
            return cc, org
    except Exception:
        pass
    return "XX", ""


def _ssh_exec(client: paramiko.SSHClient, cmd: str, timeout: int = 300) -> tuple[int, str, str]:
    _, stdout, stderr = client.exec_command(cmd, timeout=timeout)
    out = stdout.read().decode("utf-8", errors="replace").strip()
    err = stderr.read().decode("utf-8", errors="replace").strip()
    code = stdout.channel.recv_exit_status()
    return code, out, err


def _connect_relay_ssh() -> paramiko.SSHClient:
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(
        hostname=RU_RELAY_IP,
        port=22,
        username="root",
        key_filename="/root/.ssh/id_ed25519",
        timeout=15,
    )
    return ssh


def add_relay_route(node_name: str, target_ip: str, target_port: int = 443) -> int:
    """Adds a transparent L4 TCP relay port on RU_RELAY_IP -> target_ip:target_port."""
    ssh = _connect_relay_ssh()
    try:
        sftp = ssh.open_sftp()
        with sftp.file("/etc/haproxy/haproxy.cfg", "r") as f:
            cfg = f.read().decode("utf-8", errors="replace")

        # If target_ip already has a route, reuse its port
        existing = re.search(
            rf"bind \*:(\d+)\s+default_backend\s+\S+\s+backend\s+\S+\s+server\s+\S+\s+{re.escape(target_ip)}:{target_port}\b",
            cfg,
        )
        if existing:
            sftp.close()
            return int(existing.group(1))

        used_ports = {int(m) for m in re.findall(r"bind \*:(\d+)", cfg)}
        relay_port = RU_RELAY_PORT_START
        while relay_port in used_ports:
            relay_port += 1

        safe_name = re.sub(r"[\r\n]+", " ", node_name).strip()
        block = (
            f"\n# NODE: {safe_name}\n"
            f"frontend vpn_{relay_port}_in\n"
            f"    bind *:{relay_port}\n"
            f"    default_backend vpn_{relay_port}_out\n"
            f"backend vpn_{relay_port}_out\n"
            f"    server node_{relay_port} {target_ip}:{target_port} check inter 10s fall 3 rise 2\n"
        )
        marker = "# JUSTVPN_RELAY_END"
        if marker in cfg:
            new_cfg = cfg.replace(marker, block + marker, 1)
        else:
            new_cfg = cfg.rstrip() + "\n" + block + "\n"

        with sftp.file("/etc/haproxy/haproxy.cfg", "w") as f:
            f.write(new_cfg)
        sftp.close()

        code, out, err = _ssh_exec(
            ssh,
            f"haproxy -c -f /etc/haproxy/haproxy.cfg && "
            f"(ufw status 2>/dev/null | grep -q 'Status: active' && ufw allow {relay_port}/tcp >/dev/null || true) && "
            f"(systemctl reload haproxy || systemctl restart haproxy)",
            timeout=30,
        )
        if code != 0:
            raise RuntimeError(f"HAProxy reload failed: {err or out}")
        return relay_port
    finally:
        ssh.close()


def update_relay_target(old_ip: str, new_ip: str, target_port: int = 443) -> list[int]:
    """Switches backend IP on RU_RELAY_IP HAProxy without changing client-facing port."""
    ssh = _connect_relay_ssh()
    try:
        sftp = ssh.open_sftp()
        with sftp.file("/etc/haproxy/haproxy.cfg", "r") as f:
            cfg = f.read().decode("utf-8", errors="replace")

        old_token = f"{old_ip}:{target_port}"
        if old_token not in cfg:
            sftp.close()
            return []

        ports = [
            int(m)
            for m in re.findall(
                rf"server\s+node_(\d+)\s+{re.escape(old_token)}\b",
                cfg,
            )
        ]
        new_cfg = cfg.replace(old_token, f"{new_ip}:{target_port}")
        with sftp.file("/etc/haproxy/haproxy.cfg", "w") as f:
            f.write(new_cfg)
        sftp.close()

        code, out, err = _ssh_exec(
            ssh,
            "haproxy -c -f /etc/haproxy/haproxy.cfg && (systemctl reload haproxy || systemctl restart haproxy)",
            timeout=30,
        )
        if code != 0:
            raise RuntimeError(f"HAProxy reload failed: {err or out}")
        return ports
    finally:
        ssh.close()


def _build_remote_setup_script(node_port: int, secret_key: str, pubkeys: str) -> str:
    return f"""#!/usr/bin/env bash
set -Eeuo pipefail
export DEBIAN_FRONTEND=noninteractive

# 1. SSH keys + disable password auth
mkdir -p /root/.ssh
chmod 700 /root/.ssh
touch /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys
cat <<'KEYS_EOF' >> /root/.ssh/authorized_keys
{pubkeys}
KEYS_EOF
sort -u /root/.ssh/authorized_keys -o /root/.ssh/authorized_keys

mkdir -p /etc/ssh/sshd_config.d
cat > /etc/ssh/sshd_config.d/00-justvpn-hardening.conf <<'SSH_EOF'
PermitRootLogin prohibit-password
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
SSH_EOF
sshd -t && (systemctl reload ssh || systemctl reload sshd || true)

# 2. Stop apt timers temporarily
systemctl stop apt-daily.timer apt-daily-upgrade.timer apt-daily.service apt-daily-upgrade.service unattended-upgrades.service 2>/dev/null || true
pkill -TERM -x unattended-upgr 2>/dev/null || true
sleep 2
for i in $(seq 1 20); do
    if ! fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1 && ! fuser /var/lib/dpkg/lock >/dev/null 2>&1; then
        break
    fi
    sleep 2
done
dpkg --configure -a || true

# 3. Packages
apt-get update -qq
apt-get install -y -qq curl ca-certificates gnupg jq htop mtr-tiny iproute2 ufw logrotate openssl unzip psmisc
timedatectl set-ntp true || true

# 4. BBR & sysctl tuning (from JustVPN install-node.sh)
modprobe tcp_bbr || true
echo tcp_bbr > /etc/modules-load.d/bbr.conf
cat > /etc/sysctl.d/99-justvpn-node.conf <<'SYS_EOF'
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
net.core.rmem_max = 33554432
net.core.wmem_max = 33554432
net.ipv4.tcp_rmem = 4096 87380 33554432
net.ipv4.tcp_wmem = 4096 65536 33554432
net.core.somaxconn = 8192
net.core.netdev_max_backlog = 16384
net.ipv4.tcp_max_syn_backlog = 8192
net.ipv4.ip_local_port_range = 10240 65535
net.ipv4.tcp_mtu_probing = 1
net.ipv4.tcp_fastopen = 3
net.ipv4.tcp_keepalive_time = 600
net.ipv4.tcp_keepalive_intvl = 30
net.ipv4.tcp_keepalive_probes = 5
net.ipv4.tcp_fin_timeout = 30
net.netfilter.nf_conntrack_max = 262144
net.ipv4.ip_forward = 1
net.ipv6.conf.all.forwarding = 1
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.default.accept_redirects = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.default.send_redirects = 0
net.ipv4.conf.all.accept_source_route = 0
net.ipv4.conf.default.accept_source_route = 0
SYS_EOF
sysctl --system >/dev/null

# 5. Limits & SWAP
cat > /etc/security/limits.d/99-justvpn-node.conf <<'LIM_EOF'
* soft nofile 1048576
* hard nofile 1048576
root soft nofile 1048576
root hard nofile 1048576
LIM_EOF

RAM_MB=$(awk '/MemTotal/ {{print int($2/1024)}}' /proc/meminfo)
SWAP_MB=$(awk '/SwapTotal/ {{print int($2/1024)}}' /proc/meminfo)
if [ "$RAM_MB" -lt 1900 ] && [ "$SWAP_MB" -lt 256 ] && [ ! -f /swapfile ]; then
    fallocate -l 1G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=1024
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null 2>&1 || true
    swapon /swapfile || true
    grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# 6. Docker
if ! command -v docker >/dev/null 2>&1; then
    curl -fsSL https://get.docker.com | sh
fi
mkdir -p /etc/docker /etc/systemd/system/docker.service.d /etc/systemd/journald.conf.d
cat > /etc/systemd/system/docker.service.d/limits.conf <<'DL_EOF'
[Service]
LimitNOFILE=1048576
LimitNPROC=1048576
DL_EOF
if [ ! -f /etc/docker/daemon.json ]; then
cat > /etc/docker/daemon.json <<'DJ_EOF'
{{
  "log-driver": "json-file",
  "log-opts": {{
    "max-size": "50m",
    "max-file": "5"
  }}
}}
DJ_EOF
fi
cat > /etc/systemd/journald.conf.d/99-justvpn-limit.conf <<'JL_EOF'
[Journal]
SystemMaxUse=200M
MaxRetentionSec=14day
JL_EOF
systemctl daemon-reload
systemctl enable docker >/dev/null 2>&1 || true
systemctl restart docker systemd-journald 2>/dev/null || true

# 7. Free port 443 if preinstalled web server holds it
for svc in apache2 nginx; do
    if systemctl is-active --quiet "$svc" 2>/dev/null; then
        systemctl stop "$svc" || true
        systemctl disable "$svc" || true
    fi
done

# 8. Firewall (only 22, 443, and node management port strictly from panel IP)
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow 22/tcp >/dev/null
ufw allow 443/tcp >/dev/null
ufw allow from {PANEL_IP} to any port {node_port} proto tcp >/dev/null
ufw --force enable >/dev/null

# 9. Deploy Remnawave Node
mkdir -p /opt/remnanode
cat > /opt/remnanode/docker-compose.yml <<'DC_EOF'
services:
  remnanode:
    container_name: remnanode
    hostname: remnanode
    image: remnawave/node:latest
    network_mode: host
    restart: always
    environment:
      - NODE_PORT={node_port}
      - SECRET_KEY={secret_key}
DC_EOF

cd /opt/remnanode
docker compose pull -q
docker compose down --remove-orphans 2>/dev/null || true
docker compose up -d
sleep 5
docker compose ps
"""


def _provision_sync(
    ip: str,
    password: str,
    display_name: str,
    force: bool,
    report: Callable[[str], None],
) -> str:
    # Validate IPv4
    ip_obj = ipaddress.IPv4Address(ip.strip())
    ip_str = str(ip_obj)
    gw = ".".join(ip_str.split(".")[:3]) + ".1"

    # 1. Check subnet reachability from Russia (smart ICMP + TCP + neighbors)
    report(f"🔍 [1/6] Проверяю подсеть {ip_str} из РФ...")
    subnet_ok, subnet_detail = _check_ru_subnet(ip_str)
    if not subnet_ok and not force:
        raise RuntimeError(
            f"Подсеть {gw[:-2]}.0/24 заблокирована в РФ ({subnet_detail}).\n"
            f"Добавьте --force в конце команды, если всё равно нужно установить."
        )

    country_code, org = _detect_country(ip_str)
    _ensure_country_flag_asset(country_code)
    flag = COUNTRY_FLAGS.get(country_code, "🌍")
    clean_name = display_name.strip()
    remark = clean_name if any(ord(ch) > 127 for ch in clean_name[:4]) else f"{flag} {clean_name}"

    # 2. Fetch Remnawave keygen pubKey & pick management port
    report(f"🔑 [2/6] Получаю ключ Remnawave ({country_code}, {org or 'ASN n/a'})...")
    kg = remnawave_client.request("GET", "/api/keygen")
    kg_r = kg.get("response", kg) if isinstance(kg, dict) else kg
    secret_key = str((kg_r or {}).get("pubKey") or "").strip()
    if not secret_key:
        raise RuntimeError("Не удалось получить pubKey из Remnawave /api/keygen")

    existing_nodes = remnawave_client.request("GET", "/api/nodes")
    nl = existing_nodes.get("response", existing_nodes) if isinstance(existing_nodes, dict) else existing_nodes
    used_ports = {int(n.get("port") or 0) for n in (nl or [])}
    node_port = random.choice([p for p in range(5100, 6900) if p not in used_ports])

    pubkeys = _collect_admin_pubkeys()
    if not pubkeys:
        raise RuntimeError("На панели не найдены публичные SSH-ключи")

    # 3. Connect via SSH and run full setup
    report(f"🔐 [3/6] Подключаюсь по SSH к {ip_str} и настраиваю сервер (BBR, Docker, UFW, Remnanode)...")
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        ssh.connect(
            hostname=ip_str,
            port=22,
            username="root",
            password=password,
            timeout=20,
            banner_timeout=20,
            auth_timeout=20,
        )
        script = _build_remote_setup_script(node_port, secret_key, pubkeys)
        sftp = ssh.open_sftp()
        with sftp.file("/tmp/justvpn-autonode.sh", "w") as f:
            f.write(script)
        sftp.chmod("/tmp/justvpn-autonode.sh", 0o700)
        sftp.close()

        code, out, err = _ssh_exec(
            ssh,
            "bash /tmp/justvpn-autonode.sh; rc=$?; rm -f /tmp/justvpn-autonode.sh; exit $rc",
            timeout=420,
        )
        if code != 0:
            tail = (err or out)[-600:]
            raise RuntimeError(f"Ошибка установки на VPS (exit {code}):\n{tail}")
    finally:
        ssh.close()

    # 4. Register Node in Remnawave
    report(f"📡 [4/6] Регистрирую ноду «{clean_name}» в Remnawave (порт управления {node_port})...")
    node_res = remnawave_client.request(
        "POST",
        "/api/nodes",
        json={
            "name": clean_name,
            "address": ip_str,
            "port": node_port,
            "countryCode": country_code,
            "configProfile": {
                "activeConfigProfileUuid": DEFAULT_PROFILE_UUID,
                "activeInbounds": [DEFAULT_INBOUND_UUID],
            },
            "isTrafficTrackingActive": False,
            "consumptionMultiplier": 1,
        },
    )
    node_obj = node_res.get("response", node_res) if isinstance(node_res, dict) else node_res
    node_uuid = node_obj.get("uuid")

    # 5. Wait for node to connect
    report("⏳ [5/6] Жду подключения ноды к панели Remnawave...")
    connected = False
    for _ in range(15):
        time.sleep(3)
        try:
            check = remnawave_client.request("GET", f"/api/nodes/{node_uuid}")
            obj = check.get("response", check) if isinstance(check, dict) else check
            if obj and obj.get("isConnected"):
                connected = True
                break
        except Exception:
            pass

    # 6. Configure RU HAProxy relay & create Host in Remnawave pointing to RU relay
    report(f"🔀 [6/6] Настраиваю RU-каскад ({RU_RELAY_IP}) и добавляю хост «{remark}»...")
    relay_port = add_relay_route(clean_name, ip_str, 443)
    remnawave_client.request(
        "POST",
        "/api/hosts",
        json={
            "remark": remark,
            "address": RU_RELAY_IP,
            "port": relay_port,
            "inbound": {
                "configProfileUuid": DEFAULT_PROFILE_UUID,
                "configProfileInboundUuid": DEFAULT_INBOUND_UUID,
            },
            "securityLayer": "DEFAULT",
            "isDisabled": False,
            "fingerprint": "chrome",
        },
    )

    time.sleep(2)
    final_ok, final_detail = _check_ru_ip(RU_RELAY_IP, relay_port)

    return (
        f"✅ <b>Нода установлена и подключена через RU-каскад!</b>\n\n"
        f"• <b>Хост:</b> {remark}\n"
        f"• <b>Вход (RU-мост):</b> <code>{RU_RELAY_IP}:{relay_port}</code>\n"
        f"• <b>Целевая нода:</b> <code>{ip_str}:443</code> ({org or country_code})\n"
        f"• <b>Порт управления:</b> <code>{node_port}</code> (UFW: только панель)\n"
        f"• <b>SSH:</b> вход по паролю отключён, прописан ваш ключ\n"
        f"• <b>Remnawave Node:</b> {'🟢 Подключена' if connected else '🟡 Запускается (проверьте через минуту)'}\n"
        f"• <b>Проверка каскада из РФ:</b> {'🟢 ' if final_ok else '🟡 '}{final_detail}"
    )


async def provision_node_async(
    ip: str,
    password: str,
    display_name: str,
    force: bool,
    progress_cb: Callable[[str], Awaitable[None]],
) -> str:
    import asyncio

    loop = asyncio.get_running_loop()

    def report_sync(text: str) -> None:
        fut = asyncio.run_coroutine_threadsafe(progress_cb(text), loop)
        try:
            fut.result(timeout=5)
        except Exception:
            pass

    return await asyncio.to_thread(
        _provision_sync,
        ip,
        password,
        display_name,
        force,
        report_sync,
    )
