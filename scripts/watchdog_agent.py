#!/usr/bin/env python3
"""
JustVPN 24/7 Server Watchdog & Telegram Controller.

Monitors:
  - Systemd services (justvpn-backend, justvpn-bot, justvpn-worker, nginx, justvpn-ipchecker) + auto-restart
  - Remnawave Docker containers (remnawave, remnawave-db, remnawave-redis) + auto-heal
  - HTTP/HTTPS endpoints (local backend, app.just-cdn.com, panel.just-cdn.com)
  - Remnawave VPN nodes (online/offline transitions, usersOnline, traffic)
  - Node RU IP / TSPU reachability (via local justvpn-ipchecker own_ru + checkhost)
  - Real end-to-end YouTube accessibility & IP ban detection through each node's VLESS+REALITY tunnel (xray)
  - Daily & payment backups freshness
  - Disk, RAM, and Let's Encrypt SSL certificate expiry
  - Payments (instant alerts on new paid payments + 24h revenue in daily summary)
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx

ENV_MAIN = Path(os.getenv("JUSTVPN_ENV_FILE", "/opt/vpn_bot/.env"))
ENV_WATCHDOG = Path(os.getenv("JUSTVPN_WATCHDOG_ENV", "/root/.justvpn-watchdog.env"))
STATE_FILE = Path(os.getenv("JUSTVPN_WATCHDOG_STATE", "/var/lib/justvpn-watchdog/state.json"))
BACKUP_ROOT = Path(os.getenv("JUSTVPN_BACKUP_DIR", "/root/backups/justvpn-auto"))
XRAY_BIN = Path(os.getenv("JUSTVPN_XRAY_BIN", "/usr/local/bin/xray"))
IPCHECKER_URL = os.getenv("JUSTVPN_IPCHECKER_URL", "http://127.0.0.1:8765/api/check")

DEFAULT_SQUAD_UUID = "5c2b57b1-ca16-4f5d-ac57-ae7523628e0e"
PROBE_USERNAME = "WATCHDOG_PROBE"
PROBE_HWID = "justvpn-watchdog-probe-01"
PROBE_SOCKS_PORT = 18999

CORE_SERVICES = [
    "justvpn-backend.service",
    "justvpn-bot.service",
    "justvpn-worker.service",
    "nginx.service",
]
OPTIONAL_SERVICES = [
    "justvpn-ipchecker.service",
]
DOCKER_CONTAINERS = [
    "remnawave",
    "remnawave-db",
    "remnawave-redis",
]
HTTP_ENDPOINTS = [
    ("Local Backend", "http://127.0.0.1:8000/api/v1/app/update"),
    ("Public API", "https://app.just-cdn.com/api/v1/app/update"),
    ("Remnawave Panel", "https://panel.just-cdn.com"),
]

RESTART_WINDOW_SEC = 900  # 15 min
MAX_RESTARTS_PER_WINDOW = 3
NODE_FAIL_THRESHOLD = 2
HTTP_FAIL_THRESHOLD = 2
QUALITY_FAIL_THRESHOLD = 2


def load_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.is_file():
        return data
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


class Config:
    def __init__(self) -> None:
        main = load_env_file(ENV_MAIN)
        wd = load_env_file(ENV_WATCHDOG)
        merged = {**main, **wd, **os.environ}

        self.watchdog_bot_token = wd.get("WATCHDOG_BOT_TOKEN", os.getenv("WATCHDOG_BOT_TOKEN", "")).strip()
        self.main_bot_token = main.get("BOT_TOKEN", os.getenv("BOT_TOKEN", "")).strip()
        self.bot_token = self.watchdog_bot_token or self.main_bot_token
        self.interactive_enabled = bool(self.watchdog_bot_token)

        raw_admin = wd.get("WATCHDOG_ADMIN_ID") or merged.get("ADMIN_ID", "0")
        self.admin_id = int(str(raw_admin).strip() or "0")

        self.db_path = Path(merged.get("DATABASE_PATH", "/var/lib/vpn-bot/vpn.db"))
        self.remnawave_url = merged.get("REMNAWAVE_API_URL", "").rstrip("/")
        self.remnawave_token = merged.get("REMNAWAVE_API_TOKEN", "").strip()

        self.daily_report_utc_hour = int(merged.get("WATCHDOG_DAILY_REPORT_UTC_HOUR", "6"))  # 06:00 UTC = 09:00 MSK
        self.notify_payments = merged.get("WATCHDOG_NOTIFY_PAYMENTS", "true").lower() in ("1", "true", "yes")


def run_cmd(cmd: list[str], timeout: int = 20) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except Exception as exc:
        return 1, "", str(exc)


def fmt_bytes(num: int | float | None) -> str:
    if not num:
        return "0 B"
    val = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(val) < 1024.0:
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} PB"


def esc(text: Any) -> str:
    return html.escape(str(text))


def _wait_tcp_port(host: str, port: int, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.4):
                return True
        except OSError:
            time.sleep(0.15)
    return False


def _parse_vless_uri(uri: str) -> dict[str, Any] | None:
    if not uri.startswith("vless://"):
        return None
    parsed = urlparse(uri)
    qs = parse_qs(parsed.query)
    if not parsed.username or not parsed.hostname or not parsed.port:
        return None
    return {
        "uuid": parsed.username,
        "host": parsed.hostname,
        "port": int(parsed.port),
        "remark": unquote(parsed.fragment or parsed.hostname),
        "security": (qs.get("security") or ["none"])[0],
        "type": (qs.get("type") or ["tcp"])[0],
        "flow": (qs.get("flow") or [""])[0],
        "sni": (qs.get("sni") or [""])[0],
        "pbk": (qs.get("pbk") or [""])[0],
        "sid": (qs.get("sid") or [""])[0],
        "fp": (qs.get("fp") or ["chrome"])[0],
        "spx": (qs.get("spx") or ["/"])[0],
    }


def _build_xray_config(vless: dict[str, Any], socks_port: int) -> dict[str, Any]:
    user_obj: dict[str, Any] = {"id": vless["uuid"], "encryption": "none"}
    if vless.get("flow"):
        user_obj["flow"] = vless["flow"]

    stream_settings: dict[str, Any] = {
        "network": vless.get("type") or "tcp",
        "security": vless.get("security") or "none",
    }
    if stream_settings["security"] == "reality":
        stream_settings["realitySettings"] = {
            "show": False,
            "fingerprint": vless.get("fp") or "chrome",
            "serverName": vless.get("sni") or "",
            "publicKey": vless.get("pbk") or "",
            "shortId": vless.get("sid") or "",
            "spiderX": vless.get("spx") or "/",
        }

    return {
        "log": {"loglevel": "error"},
        "inbounds": [
            {
                "tag": "socks-in",
                "listen": "127.0.0.1",
                "port": socks_port,
                "protocol": "socks",
                "settings": {"udp": False},
            }
        ],
        "outbounds": [
            {
                "tag": "proxy",
                "protocol": "vless",
                "settings": {
                    "vnext": [
                        {
                            "address": vless["host"],
                            "port": vless["port"],
                            "users": [user_obj],
                        }
                    ]
                },
                "streamSettings": stream_settings,
            }
        ],
    }


class WatchdogAgent:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.state = self._load_state()
        self._state_lock = threading.Lock()
        self._probe_lock = threading.Lock()
        self._last_node_check = 0.0
        self._last_slow_check = 0.0
        self._last_quality_check = 0.0

    def _load_state(self) -> dict[str, Any]:
        if STATE_FILE.is_file():
            try:
                return json.loads(STATE_FILE.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {
            "service_restarts": {},
            "service_down": {},
            "docker_restarts": [],
            "docker_down": {},
            "http_fails": {},
            "http_down": {},
            "node_fails": {},
            "node_down": {},
            "ru_fails": {},
            "ru_down": {},
            "yt_fails": {},
            "yt_down": {},
            "last_quality_snapshot": {},
            "last_paid_payment_id": None,
            "last_daily_report_date": "",
            "last_backup_alert_ts": 0,
            "last_resource_alert_ts": {},
            "last_ssl_alert_ts": {},
        }

    def _save_state(self) -> None:
        with self._state_lock:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, STATE_FILE)

    def send_telegram(self, text: str) -> bool:
        if not self.cfg.bot_token or not self.cfg.admin_id:
            print(f"[TELEGRAM-DRY] {text}")
            return False
        url = f"https://api.telegram.org/bot{self.cfg.bot_token}/sendMessage"
        payload = {
            "chat_id": self.cfg.admin_id,
            "text": text[:4000],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            r = httpx.post(url, json=payload, timeout=15.0)
            if r.status_code != 200:
                print(f"[TELEGRAM-ERR] HTTP {r.status_code}: {r.text[:200]}", file=sys.stderr)
                return False
            return True
        except Exception as exc:
            print(f"[TELEGRAM-ERR] {exc}", file=sys.stderr)
            return False

    # ------------------------------------------------------------------
    # 1. Systemd Services + Auto-Restart
    # ------------------------------------------------------------------
    def _active_service_list(self) -> list[str]:
        svcs = list(CORE_SERVICES)
        for opt in OPTIONAL_SERVICES:
            rc, out, _ = run_cmd(["systemctl", "is-enabled", opt])
            if rc == 0 and out == "enabled":
                svcs.append(opt)
        return svcs

    def check_services(self, auto_heal: bool = True) -> dict[str, str]:
        now = time.time()
        results: dict[str, str] = {}
        restarts = self.state.setdefault("service_restarts", {})
        down_map = self.state.setdefault("service_down", {})

        for svc in self._active_service_list():
            rc, out, _ = run_cmd(["systemctl", "is-active", svc])
            status = out or ("active" if rc == 0 else "inactive")
            results[svc] = status

            if status == "active":
                if down_map.get(svc):
                    down_map[svc] = False
                    self.send_telegram(f"✅ <b>Служба восстановлена:</b> <code>{esc(svc)}</code>")
                continue

            if not auto_heal:
                continue

            hist = [t for t in restarts.get(svc, []) if now - t < RESTART_WINDOW_SEC]
            if len(hist) < MAX_RESTARTS_PER_WINDOW:
                hist.append(now)
                restarts[svc] = hist
                run_cmd(["systemctl", "restart", svc], timeout=30)
                time.sleep(3)
                rc2, out2, _ = run_cmd(["systemctl", "is-active", svc])
                status2 = out2 or ("active" if rc2 == 0 else "failed")
                results[svc] = status2
                if status2 == "active":
                    down_map[svc] = False
                    self.send_telegram(
                        f"🔄 <b>Авторестарт службы:</b> <code>{esc(svc)}</code>\n"
                        f"Была в статусе <code>{esc(status)}</code>, успешно перезапущена "
                        f"({len(hist)}/{MAX_RESTARTS_PER_WINDOW} за 15 мин)."
                    )
                else:
                    down_map[svc] = True
                    _, logs, _ = run_cmd(["journalctl", "-u", svc, "-n", "8", "--no-pager", "-o", "cat"])
                    self.send_telegram(
                        f"🚨 <b>CRITICAL: служба не поднялась!</b>\n"
                        f"Служба: <code>{esc(svc)}</code> (статус: <code>{esc(status2)}</code>)\n"
                        f"<pre>{esc(logs[-1200:])}</pre>"
                    )
            else:
                if not down_map.get(svc):
                    down_map[svc] = True
                    self.send_telegram(
                        f"🚨 <b>CRITICAL: превышен лимит авторестартов!</b>\n"
                        f"Служба <code>{esc(svc)}</code> падает снова ({MAX_RESTARTS_PER_WINDOW} попытки за 15 мин). "
                        f"Требуется ручная проверка."
                    )
        return results

    # ------------------------------------------------------------------
    # 2. Docker / Remnawave Containers + Auto-Heal
    # ------------------------------------------------------------------
    def check_docker(self, auto_heal: bool = True) -> dict[str, str]:
        now = time.time()
        rc, out, _ = run_cmd(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Status}}"])
        if rc != 0:
            return {"docker": "error"}
        statuses: dict[str, str] = {}
        for line in out.splitlines():
            if "\t" in line:
                name, st = line.split("\t", 1)
                statuses[name.strip()] = st.strip()

        results: dict[str, str] = {}
        down_map = self.state.setdefault("docker_down", {})
        need_heal: list[str] = []

        for cname in DOCKER_CONTAINERS:
            st = statuses.get(cname, "missing")
            results[cname] = st
            is_ok = st.startswith("Up") and "unhealthy" not in st.lower()
            if is_ok:
                if down_map.get(cname):
                    down_map[cname] = False
                    self.send_telegram(f"✅ <b>Контейнер восстановлен:</b> <code>{esc(cname)}</code> ({esc(st)})")
            else:
                need_heal.append(cname)

        if need_heal and auto_heal:
            hist = [t for t in self.state.get("docker_restarts", []) if now - t < RESTART_WINDOW_SEC]
            if len(hist) < MAX_RESTARTS_PER_WINDOW:
                hist.append(now)
                self.state["docker_restarts"] = hist
                run_cmd(["docker", "compose", "-f", "/opt/remnawave/docker-compose.yml", "up", "-d"], timeout=60)
                time.sleep(5)
                rc2, out2, _ = run_cmd(["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"])
                up_now = {}
                for line in out2.splitlines():
                    if "\t" in line:
                        n, s = line.split("\t", 1)
                        up_now[n.strip()] = s.strip()
                still_bad = [c for c in need_heal if not up_now.get(c, "").startswith("Up")]
                if not still_bad:
                    for c in need_heal:
                        down_map[c] = False
                        results[c] = up_now.get(c, "Up")
                    self.send_telegram(
                        f"🔄 <b>Автовосстановление Remnawave Docker:</b>\n"
                        f"Перезапущены: <code>{esc(', '.join(need_heal))}</code>"
                    )
                else:
                    for c in still_bad:
                        down_map[c] = True
                    self.send_telegram(
                        f"🚨 <b>CRITICAL: контейнеры Remnawave не поднялись!</b>\n"
                        f"Проблемные: <code>{esc(', '.join(still_bad))}</code>"
                    )
            else:
                unalerted = [c for c in need_heal if not down_map.get(c)]
                if unalerted:
                    for c in unalerted:
                        down_map[c] = True
                    self.send_telegram(
                        f"🚨 <b>CRITICAL: Remnawave Docker не стабилизируется:</b> <code>{esc(', '.join(unalerted))}</code>"
                    )
        return results

    # ------------------------------------------------------------------
    # 3. HTTP Endpoints
    # ------------------------------------------------------------------
    def check_http(self, alert: bool = True) -> dict[str, str]:
        fails = self.state.setdefault("http_fails", {})
        down_map = self.state.setdefault("http_down", {})
        results: dict[str, str] = {}

        with httpx.Client(timeout=12.0, follow_redirects=True) as client:
            for label, url in HTTP_ENDPOINTS:
                try:
                    r = client.get(url)
                    ok = 200 <= r.status_code < 400
                    results[label] = f"HTTP {r.status_code}"
                except Exception as exc:
                    ok = False
                    results[label] = f"ERR ({type(exc).__name__})"

                if ok:
                    fails[label] = 0
                    if down_map.get(label) and alert:
                        down_map[label] = False
                        self.send_telegram(f"✅ <b>Endpoint восстановлен:</b> {esc(label)} ({esc(results[label])})")
                else:
                    fails[label] = int(fails.get(label, 0)) + 1
                    if alert and fails[label] >= HTTP_FAIL_THRESHOLD and not down_map.get(label):
                        down_map[label] = True
                        self.send_telegram(
                            f"🚨 <b>Endpoint недоступен:</b> {esc(label)}\n"
                            f"URL: <code>{esc(url)}</code>\nОтвет: <code>{esc(results[label])}</code>"
                        )
        return results

    # ------------------------------------------------------------------
    # 4. Remnawave VPN Nodes
    # ------------------------------------------------------------------
    def _remnawave_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.cfg.remnawave_token}"}

    def fetch_nodes(self) -> list[dict[str, Any]]:
        if not self.cfg.remnawave_url or not self.cfg.remnawave_token:
            return []
        r = httpx.get(
            f"{self.cfg.remnawave_url}/api/nodes",
            headers=self._remnawave_headers(),
            timeout=15.0,
        )
        r.raise_for_status()
        data = r.json()
        nodes = data.get("response", data)
        return nodes if isinstance(nodes, list) else []

    def fetch_hosts(self) -> list[dict[str, Any]]:
        if not self.cfg.remnawave_url or not self.cfg.remnawave_token:
            return []
        r = httpx.get(
            f"{self.cfg.remnawave_url}/api/hosts",
            headers=self._remnawave_headers(),
            timeout=15.0,
        )
        r.raise_for_status()
        data = r.json()
        hosts = data.get("response", data)
        return hosts if isinstance(hosts, list) else []

    def check_nodes(self, alert: bool = True) -> list[dict[str, Any]]:
        fails = self.state.setdefault("node_fails", {})
        down_map = self.state.setdefault("node_down", {})
        try:
            nodes = self.fetch_nodes()
        except Exception as exc:
            if alert and not down_map.get("__api__"):
                down_map["__api__"] = True
                self.send_telegram(f"⚠️ <b>Не удалось опросить Remnawave /api/nodes:</b> <code>{esc(exc)}</code>")
            return []

        if down_map.get("__api__") and alert:
            down_map["__api__"] = False
            self.send_telegram("✅ <b>Remnawave API снова отвечает.</b>")

        for node in nodes:
            if node.get("isDisabled"):
                continue
            name = str(node.get("name") or node.get("address") or "unknown")
            connected = bool(node.get("isConnected"))
            if connected:
                fails[name] = 0
                if down_map.get(name) and alert:
                    down_map[name] = False
                    self.send_telegram(
                        f"✅ <b>VPN-нода снова онлайн:</b> <b>{esc(name)}</b> "
                        f"(<code>{esc(node.get('address', ''))}</code>)"
                    )
            else:
                fails[name] = int(fails.get(name, 0)) + 1
                if alert and fails[name] >= NODE_FAIL_THRESHOLD and not down_map.get(name):
                    down_map[name] = True
                    msg = node.get("lastStatusMessage") or "disconnected"
                    self.send_telegram(
                        f"🚨 <b>VPN-нода ОФЛАЙН:</b> <b>{esc(name)}</b>\n"
                        f"IP: <code>{esc(node.get('address', ''))}</code>\n"
                        f"Причина: <code>{esc(msg)}</code>"
                    )
        return nodes

    # ------------------------------------------------------------------
    # 4b. Node Quality: RU IP / TSPU Reachability + YouTube Tunnel Probe
    # ------------------------------------------------------------------
    def _ensure_probe_subscription_links(self) -> list[dict[str, Any]]:
        """Ensures WATCHDOG_PROBE user exists in Remnawave and returns parsed VLESS links for all active hosts."""
        if not self.cfg.remnawave_url or not self.cfg.remnawave_token:
            return []
        headers = self._remnawave_headers()
        user_obj: dict[str, Any] | None = None

        with httpx.Client(timeout=15.0) as client:
            r = client.get(
                f"{self.cfg.remnawave_url}/api/users/by-username/{PROBE_USERNAME}",
                headers=headers,
            )
            if r.status_code == 200:
                user_obj = r.json().get("response", r.json())
            elif r.status_code == 404:
                cr = client.post(
                    f"{self.cfg.remnawave_url}/api/users",
                    headers=headers,
                    json={
                        "username": PROBE_USERNAME,
                        "expireAt": "2035-01-01T00:00:00.000Z",
                        "trafficLimitBytes": 0,
                        "trafficLimitStrategy": "NO_RESET",
                        "hwidDeviceLimit": 1,
                        "activeInternalSquads": [DEFAULT_SQUAD_UUID],
                        "description": "Internal 24/7 Watchdog YouTube/Tunnel Probe",
                    },
                )
                cr.raise_for_status()
                user_obj = cr.json().get("response", cr.json())
            else:
                r.raise_for_status()

            if not user_obj:
                return []

            sub_url = user_obj.get("subscriptionUrl")
            if not sub_url and user_obj.get("shortUuid"):
                sub_url = f"https://panel.just-cdn.com/api/sub/{user_obj['shortUuid']}"
            if not sub_url:
                return []

            sr = client.get(
                sub_url,
                headers={"x-hwid": PROBE_HWID, "User-Agent": "Happ/1.0"},
                follow_redirects=True,
            )
            sr.raise_for_status()
            raw_text = sr.text.strip()
            if not raw_text.startswith("vless://"):
                try:
                    padded = raw_text + "=" * (-len(raw_text) % 4)
                    raw_text = base64.b64decode(padded).decode("utf-8", errors="ignore")
                except Exception:
                    pass

            links: list[dict[str, Any]] = []
            for line in raw_text.splitlines():
                line = line.strip()
                parsed = _parse_vless_uri(line)
                if parsed:
                    links.append(parsed)
            return links

    def _probe_ru_ip(self, ip: str, port: int) -> dict[str, Any]:
        """Checks IP:port reachability from Russia using local justvpn-ipchecker (own_ru + checkhost fallback)."""
        try:
            r = httpx.post(
                IPCHECKER_URL,
                json={"target": ip, "port": port, "mode": "own_ru", "force": True},
                timeout=25.0,
            )
            r.raise_for_status()
            j = r.json()
            verdict = j.get("verdict") or {}
            if verdict.get("code") == "ok":
                return {
                    "ok": True,
                    "rtt_ms": verdict.get("avg_rtt_ms"),
                    "detail": f"OK ({int(verdict.get('avg_rtt_ms') or 0)}ms)",
                    "confirmed_block": False,
                }
            # Own RU probe failed — cross-check via checkhost to confirm TSPU block
            r2 = httpx.post(
                IPCHECKER_URL,
                json={"target": ip, "port": port, "mode": "checkhost", "force": True},
                timeout=35.0,
            )
            if r2.status_code == 200:
                v2 = (r2.json().get("verdict") or {})
                pct2 = int(v2.get("pct") or 0)
                if pct2 >= 80:
                    return {
                        "ok": True,
                        "rtt_ms": v2.get("avg_rtt_ms"),
                        "detail": f"OK (checkhost {pct2}%)",
                        "confirmed_block": False,
                    }
                return {
                    "ok": False,
                    "rtt_ms": None,
                    "detail": f"БЛОК РФ (own_ru: {verdict.get('label')}, checkhost: {pct2}%)",
                    "confirmed_block": True,
                }
            return {
                "ok": False,
                "rtt_ms": None,
                "detail": f"FAIL (own_ru: {verdict.get('label')})",
                "confirmed_block": False,
            }
        except Exception as exc:
            return {"ok": True, "rtt_ms": None, "detail": f"skip ({type(exc).__name__})", "confirmed_block": False}

    def _probe_youtube_via_vless(self, vless: dict[str, Any]) -> dict[str, Any]:
        """Runs a short-lived xray tunnel through this specific node and checks YouTube accessibility & IP ban."""
        if not XRAY_BIN.is_file():
            return {"ok": True, "status": "no_xray", "detail": "xray not installed"}

        cfg = _build_xray_config(vless, PROBE_SOCKS_PORT)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump(cfg, tf)
            cfg_path = tf.name

        proc: subprocess.Popen[str] | None = None
        try:
            proc = subprocess.Popen(
                [str(XRAY_BIN), "run", "-c", cfg_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            if not _wait_tcp_port("127.0.0.1", PROBE_SOCKS_PORT, timeout=3.0):
                return {"ok": False, "status": "tunnel_error", "detail": "xray не запустился"}

            socks = f"socks5h://127.0.0.1:{PROBE_SOCKS_PORT}"

            # 1. Fast YouTube 204 reachability check
            rc1, code1, _ = run_cmd(
                [
                    "curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}",
                    "--proxy", socks, "--max-time", "12",
                    "https://www.youtube.com/generate_204",
                ],
                timeout=15,
            )
            if rc1 != 0 or code1 not in ("204", "200"):
                return {
                    "ok": False,
                    "status": "yt_unreachable",
                    "detail": f"YouTube недоступен (curl rc={rc1}, HTTP={code1 or '0'})",
                }

            # 2. Watch page check for YouTube IP ban / bot-verification wall
            rc2, body, _ = run_cmd(
                [
                    "curl", "-sS", "-L",
                    "-A", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                    "-H", "Accept-Language: en-US,en;q=0.9",
                    "-w", "\n__HTTP_CODE__:%{http_code}",
                    "--proxy", socks, "--max-time", "15",
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                ],
                timeout=18,
            )
            http_code = "0"
            if "__HTTP_CODE__:" in body:
                body, http_code = body.rsplit("__HTTP_CODE__:", 1)
                http_code = http_code.strip()

            if rc2 != 0 or http_code in ("403", "429", "0"):
                return {
                    "ok": False,
                    "status": "yt_banned",
                    "detail": f"YouTube бан/блок (HTTP {http_code})",
                }

            low = body.lower()
            if (
                "sign in to confirm you" in low
                or "confirm you\u2019re not a bot" in low
                or "confirm you're not a bot" in low
                or '"status":"login_required"' in low
            ):
                return {
                    "ok": False,
                    "status": "yt_banned",
                    "detail": "IP забанен YouTube (требует вход / bot-check)",
                }

            return {"ok": True, "status": "ok", "detail": "OK"}
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            try:
                os.unlink(cfg_path)
            except OSError:
                pass

    def check_nodes_quality(self, alert: bool = True) -> dict[str, dict[str, Any]]:
        """Checks RU IP reachability + YouTube via VLESS tunnel for every active Remnawave host."""
        with self._probe_lock:
            ru_fails = self.state.setdefault("ru_fails", {})
            ru_down = self.state.setdefault("ru_down", {})
            yt_fails = self.state.setdefault("yt_fails", {})
            yt_down = self.state.setdefault("yt_down", {})
            snapshot: dict[str, dict[str, Any]] = {}

            try:
                hosts = [h for h in self.fetch_hosts() if not h.get("isDisabled")]
            except Exception as exc:
                print(f"[ERR hosts] {exc}", file=sys.stderr)
                return self.state.get("last_quality_snapshot", {})

            vless_by_ip: dict[str, dict[str, Any]] = {}
            try:
                for vl in self._ensure_probe_subscription_links():
                    vless_by_ip[vl["host"]] = vl
            except Exception as exc:
                print(f"[ERR probe_sub] {exc}", file=sys.stderr)

            for h in hosts:
                ip = str(h.get("address") or "")
                port = int(h.get("port") or 443)
                label = str(h.get("remark") or ip)
                if not ip:
                    continue

                # 1. RU reachability check
                ru_res = self._probe_ru_ip(ip, port)
                if ru_res["ok"]:
                    ru_fails[ip] = 0
                    if ru_down.get(ip) and alert:
                        ru_down[ip] = False
                        self.send_telegram(
                            f"✅ <b>Доступ из РФ восстановлен:</b> <b>{esc(label)}</b> "
                            f"(<code>{esc(ip)}:{port}</code>) — {esc(ru_res['detail'])}"
                        )
                else:
                    ru_fails[ip] = int(ru_fails.get(ip, 0)) + 1
                    should_alert = ru_res.get("confirmed_block") or ru_fails[ip] >= QUALITY_FAIL_THRESHOLD
                    if alert and should_alert and not ru_down.get(ip):
                        ru_down[ip] = True
                        self.send_telegram(
                            f"🚨 <b>IP НОДЫ НЕДОСТУПЕН ИЗ РФ (возможен бан ТСПУ)!</b>\n"
                            f"Хост: <b>{esc(label)}</b> (<code>{esc(ip)}:{port}</code>)\n"
                            f"Проверка: <code>{esc(ru_res['detail'])}</code>\n"
                            f"👉 Рекомендуется поднять новую ноду и отключить этот хост."
                        )

                # 2. YouTube through VLESS+REALITY tunnel
                vl = vless_by_ip.get(ip)
                if vl:
                    yt_res = self._probe_youtube_via_vless(vl)
                else:
                    yt_res = {"ok": True, "status": "no_link", "detail": "нет ссылки"}

                if yt_res["ok"]:
                    yt_fails[ip] = 0
                    if yt_down.get(ip) and alert:
                        yt_down[ip] = False
                        self.send_telegram(
                            f"✅ <b>YouTube на ноде восстановлен:</b> <b>{esc(label)}</b> "
                            f"(<code>{esc(ip)}</code>)"
                        )
                else:
                    yt_fails[ip] = int(yt_fails.get(ip, 0)) + 1
                    if alert and yt_fails[ip] >= QUALITY_FAIL_THRESHOLD and not yt_down.get(ip):
                        yt_down[ip] = True
                        self.send_telegram(
                            f"🚨 <b>ПРОБЛЕМА С YOUTUBE НА НОДЕ!</b>\n"
                            f"Хост: <b>{esc(label)}</b> (<code>{esc(ip)}</code>)\n"
                            f"Причина: <code>{esc(yt_res['detail'])}</code>\n"
                            f"👉 Если IP забанен YouTube — стоит подготовить новую ноду."
                        )

                snapshot[ip] = {
                    "remark": label,
                    "port": port,
                    "ru_ok": ru_res["ok"],
                    "ru_detail": ru_res["detail"],
                    "yt_ok": yt_res["ok"],
                    "yt_detail": yt_res["detail"],
                    "checked_at": int(time.time()),
                }

            self.state["last_quality_snapshot"] = snapshot
            return snapshot

    # ------------------------------------------------------------------
    # 5. Backups Freshness
    # ------------------------------------------------------------------
    def check_backups(self, alert: bool = True) -> dict[str, Any]:
        daily_dir = BACKUP_ROOT / "daily"
        now = time.time()
        info: dict[str, Any] = {"ok": False, "latest": "none", "age_hours": None, "size_mb": 0.0, "missing": []}

        if daily_dir.is_dir():
            dirs = sorted([d for d in daily_dir.iterdir() if d.is_dir()])
            if dirs:
                latest = dirs[-1]
                mtime = latest.stat().st_mtime
                age_h = (now - mtime) / 3600.0
                required = ["remnawave_db.sql.gz", "vpn.db.gz", "server_bundle.tar.gz"]
                missing = [f for f in required if not (latest / f).is_file() or (latest / f).stat().st_size == 0]
                total_size = sum(f.stat().st_size for f in latest.iterdir() if f.is_file())
                info = {
                    "ok": (age_h <= 26.0) and (len(missing) == 0),
                    "latest": latest.name,
                    "age_hours": round(age_h, 1),
                    "size_mb": round(total_size / (1024 * 1024), 2),
                    "missing": missing,
                }

        if alert and not info["ok"]:
            last_alert = float(self.state.get("last_backup_alert_ts", 0))
            if now - last_alert > 6 * 3600:
                self.state["last_backup_alert_ts"] = now
                self.send_telegram(
                    f"⚠️ <b>Проблема с ежедневным бэкапом!</b>\n"
                    f"Последний: <code>{esc(info['latest'])}</code> (возраст: {info['age_hours']} ч)\n"
                    f"Не хватает файлов: <code>{esc(', '.join(info['missing']) or 'нет папки')}</code>"
                )
        return info

    # ------------------------------------------------------------------
    # 6. Disk, RAM, SSL Certs
    # ------------------------------------------------------------------
    def check_resources_and_ssl(self, alert: bool = True) -> dict[str, Any]:
        now = time.time()
        du = shutil.disk_usage("/")
        disk_pct = round(du.used / du.total * 100.0, 1)

        ram_pct = 0.0
        try:
            meminfo = Path("/proc/meminfo").read_text(encoding="utf-8")
            vals = {}
            for line in meminfo.splitlines():
                parts = line.split()
                if len(parts) >= 2:
                    vals[parts[0].rstrip(":")] = int(parts[1])
            total = vals.get("MemTotal", 0)
            avail = vals.get("MemAvailable", 0)
            if total > 0:
                ram_pct = round((total - avail) / total * 100.0, 1)
        except Exception:
            pass

        res_alerts = self.state.setdefault("last_resource_alert_ts", {})
        if alert and disk_pct >= 85.0 and now - float(res_alerts.get("disk", 0)) > 6 * 3600:
            res_alerts["disk"] = now
            lvl = "🚨 CRITICAL" if disk_pct >= 92.0 else "⚠️ Внимание"
            self.send_telegram(
                f"{lvl}: <b>Диск заполнен на {disk_pct}%</b>\n"
                f"Свободно: {fmt_bytes(du.free)} из {fmt_bytes(du.total)}"
            )
        if alert and ram_pct >= 90.0 and now - float(res_alerts.get("ram", 0)) > 3 * 3600:
            res_alerts["ram"] = now
            self.send_telegram(f"⚠️ <b>Высокая загрузка RAM:</b> {ram_pct}%")

        ssl_days: dict[str, int] = {}
        live_dir = Path("/etc/letsencrypt/live")
        ssl_alerts = self.state.setdefault("last_ssl_alert_ts", {})
        if live_dir.is_dir():
            for dom_dir in sorted(live_dir.iterdir()):
                cert = dom_dir / "fullchain.pem"
                if not cert.is_file():
                    continue
                rc, out, _ = run_cmd(["openssl", "x509", "-enddate", "-noout", "-in", str(cert)])
                if rc == 0 and "=" in out:
                    dt_str = out.split("=", 1)[1].strip()
                    try:
                        exp = datetime.strptime(dt_str, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
                        days_left = (exp - datetime.now(timezone.utc)).days
                        ssl_days[dom_dir.name] = days_left
                        if alert and days_left < 14 and now - float(ssl_alerts.get(dom_dir.name, 0)) > 24 * 3600:
                            ssl_alerts[dom_dir.name] = now
                            self.send_telegram(
                                f"⚠️ <b>Истекает SSL-сертификат:</b> <code>{esc(dom_dir.name)}</code>\n"
                                f"Осталось дней: <b>{days_left}</b>"
                            )
                    except Exception:
                        pass

        return {
            "disk_pct": disk_pct,
            "disk_free": fmt_bytes(du.free),
            "ram_pct": ram_pct,
            "ssl_days": ssl_days,
        }

    # ------------------------------------------------------------------
    # 7. Payments & Business Stats
    # ------------------------------------------------------------------
    def _query_db_stats(self) -> dict[str, Any]:
        if not self.cfg.db_path.is_file():
            return {}
        conn = sqlite3.connect(f"file:{self.cfg.db_path}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            now = int(time.time())
            day_ago = now - 86400
            active_subs = conn.execute(
                "SELECT COUNT(*) FROM subscriptions WHERE status = 'active' AND expires_at > ?",
                (now,),
            ).fetchone()[0]
            total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            row_24h = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(COALESCE(amount_kopecks, amount * 100, 0)), 0) AS sum_kop
                FROM payments
                WHERE status IN ('paid', 'succeeded', 'completed')
                  AND COALESCE(paid_at, created_at) >= ?
                """,
                (day_ago,),
            ).fetchone()
            return {
                "active_subs": int(active_subs),
                "total_users": int(total_users),
                "paid_24h_count": int(row_24h["cnt"]),
                "paid_24h_rub": round(int(row_24h["sum_kop"]) / 100.0, 2),
            }
        finally:
            conn.close()

    def check_new_payments(self) -> None:
        if not self.cfg.notify_payments or not self.cfg.db_path.is_file():
            return
        conn = sqlite3.connect(f"file:{self.cfg.db_path}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            last_id = self.state.get("last_paid_payment_id")
            if last_id is None:
                row = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) AS mx FROM payments WHERE status IN ('paid', 'succeeded', 'completed')"
                ).fetchone()
                self.state["last_paid_payment_id"] = int(row["mx"])
                return

            rows = conn.execute(
                """
                SELECT p.id, p.user_id, p.amount, p.amount_kopecks, p.payment_type,
                       u.username, u.email
                FROM payments p
                LEFT JOIN users u ON u.id = p.user_id
                WHERE p.status IN ('paid', 'succeeded', 'completed') AND p.id > ?
                ORDER BY p.id ASC
                """,
                (int(last_id),),
            ).fetchall()

            for r in rows:
                kop = r["amount_kopecks"] if r["amount_kopecks"] is not None else int((r["amount"] or 0) * 100)
                rub = kop / 100.0
                who = r["username"] or r["email"] or f"user#{r['user_id']}"
                self.send_telegram(
                    f"💰 <b>Новая оплата JustVPN!</b>\n"
                    f"Сумма: <b>{rub:.0f} ₽</b>\n"
                    f"Пользователь: <code>{esc(who)}</code> (ID {r['user_id']})\n"
                    f"Тип: <code>{esc(r['payment_type'] or 'topup')}</code> | Платёж #{r['id']}"
                )
                self.state["last_paid_payment_id"] = int(r["id"])
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Summary Report Builder
    # ------------------------------------------------------------------
    def build_status_report(self, title: str = "📊 Сводка JustVPN", fresh_quality: bool = False) -> str:
        svcs = self.check_services(auto_heal=False)
        dock = self.check_docker(auto_heal=False)
        http = self.check_http(alert=False)
        nodes = self.check_nodes(alert=False)
        quality = self.check_nodes_quality(alert=False) if fresh_quality else self.state.get("last_quality_snapshot", {})
        bkp = self.check_backups(alert=False)
        res = self.check_resources_and_ssl(alert=False)
        db = self._query_db_stats()

        lines = [f"<b>{esc(title)}</b>", ""]

        svc_ok = all(v == "active" for v in svcs.values())
        dock_ok = all(v.startswith("Up") for v in dock.values())
        lines.append(f"{'✅' if svc_ok else '🚨'} <b>Службы:</b> " + ", ".join(
            f"{s.replace('.service','').replace('justvpn-','')}:{'ok' if v=='active' else v}"
            for s, v in svcs.items()
        ))
        lines.append(f"{'✅' if dock_ok else '🚨'} <b>Remnawave:</b> " + ", ".join(
            f"{k}:{'up' if v.startswith('Up') else v}" for k, v in dock.items()
        ))

        http_ok = all(v.startswith("HTTP 2") or v.startswith("HTTP 3") for v in http.values())
        lines.append(f"{'✅' if http_ok else '🚨'} <b>HTTP:</b> " + ", ".join(
            f"{k} ({v})" for k, v in http.items()
        ))

        if nodes:
            lines.append("")
            lines.append("<b>🌍 VPN-ноды:</b>")
            for n in nodes:
                if n.get("isDisabled"):
                    continue
                ip = str(n.get("address") or "")
                q = quality.get(ip) or {}
                icon = "🟢" if n.get("isConnected") else "🔴"
                online = n.get("usersOnline") or 0
                traffic = fmt_bytes(n.get("trafficUsedBytes"))
                extra = ""
                if q:
                    ru_tag = "✅" if q.get("ru_ok") else "🚨"
                    yt_tag = "✅" if q.get("yt_ok") else "🚨"
                    extra = f" | РФ:{ru_tag} {q.get('ru_detail','')} | YT:{yt_tag} {q.get('yt_detail','')}"
                lines.append(f"  {icon} {esc(n.get('name'))} — онл: {online}, траф: {traffic}{esc(extra)}")

        if db:
            lines.append("")
            lines.append(
                f"💰 <b>За 24 ч:</b> {db['paid_24h_count']} оплат на <b>{db['paid_24h_rub']:.0f} ₽</b> | "
                f"Активных подписок: <b>{db['active_subs']}</b> (всего юзеров: {db['total_users']})"
            )

        b_icon = "✅" if bkp["ok"] else "⚠️"
        lines.append(
            f"{b_icon} <b>Бэкап:</b> <code>{esc(bkp['latest'])}</code> "
            f"({bkp['age_hours']} ч назад, {bkp['size_mb']} МБ)"
        )
        ssl_min = min(res["ssl_days"].values()) if res["ssl_days"] else None
        ssl_txt = f", SSL мин: {ssl_min} дн." if ssl_min is not None else ""
        lines.append(
            f"🖥 <b>Сервер:</b> Диск {res['disk_pct']}% (своб. {res['disk_free']}), RAM {res['ram_pct']}%{ssl_txt}"
        )

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Optional Interactive Bot Loop (ONLY when WATCHDOG_BOT_TOKEN is set)
    # ------------------------------------------------------------------
    def _handle_command(self, text: str) -> None:
        cmd = text.strip().split()
        if not cmd:
            return
        head = cmd[0].lower().split("@")[0]
        if head in ("/start", "/help"):
            self.send_telegram(
                "🛡 <b>JustVPN Watchdog Controller</b>\n\n"
                "/status — полная сводка сервера\n"
                "/nodes — статус VPN-нод + свежая проверка РФ и YouTube\n"
                "/backups — статус бэкапов\n"
                "/backup_now — запустить полный бэкап сейчас\n"
                "/restart &lt;backend|bot|worker|nginx|panel&gt; — перезапуск компонента"
            )
        elif head == "/status":
            self.send_telegram(self.build_status_report("📊 Статус JustVPN", fresh_quality=False))
        elif head == "/nodes":
            self.send_telegram("⏳ Проверяю доступность нод из РФ и YouTube через туннели...")
            nodes = self.check_nodes(alert=False)
            quality = self.check_nodes_quality(alert=False)
            self._save_state()
            if not nodes:
                self.send_telegram("⚠️ Нет данных по нодам.")
                return
            out = ["<b>🌍 VPN-ноды (РФ + YouTube):</b>"]
            for n in nodes:
                ip = str(n.get("address") or "")
                q = quality.get(ip) or {}
                icon = "⚪️" if n.get("isDisabled") else ("🟢" if n.get("isConnected") else "🔴")
                line = (
                    f"{icon} <b>{esc(n.get('name'))}</b> (<code>{esc(ip)}</code>) — "
                    f"онл: {n.get('usersOnline') or 0}, траф: {fmt_bytes(n.get('trafficUsedBytes'))}"
                )
                if q:
                    ru_i = "✅" if q.get("ru_ok") else "🚨"
                    yt_i = "✅" if q.get("yt_ok") else "🚨"
                    line += f"\n    РФ: {ru_i} {esc(q.get('ru_detail',''))} | YouTube: {yt_i} {esc(q.get('yt_detail',''))}"
                out.append(line)
            self.send_telegram("\n".join(out))
        elif head == "/backups":
            bkp = self.check_backups(alert=False)
            self.send_telegram(
                f"{'✅' if bkp['ok'] else '⚠️'} <b>Последний ежедневный бэкап:</b>\n"
                f"Папка: <code>{esc(bkp['latest'])}</code>\n"
                f"Возраст: {bkp['age_hours']} ч | Размер: {bkp['size_mb']} МБ"
            )
        elif head == "/backup_now":
            self.send_telegram("⏳ Запускаю полный бэкап + выгрузку на Яндекс.Диск...")
            rc, out, err = run_cmd(["/opt/vpn_bot/scripts/backup_all.sh"], timeout=180)
            if rc == 0:
                self.send_telegram(f"✅ <b>Бэкап завершён!</b>\n<pre>{esc(out[-1000:])}</pre>")
            else:
                self.send_telegram(f"🚨 <b>Ошибка бэкапа (rc={rc}):</b>\n<pre>{esc((err or out)[-1000:])}</pre>")
        elif head == "/restart" and len(cmd) >= 2:
            target = cmd[1].lower()
            mapping = {
                "backend": "justvpn-backend.service",
                "bot": "justvpn-bot.service",
                "worker": "justvpn-worker.service",
                "nginx": "nginx.service",
                "ipchecker": "justvpn-ipchecker.service",
            }
            if target == "panel":
                rc, _, err = run_cmd(["docker", "compose", "-f", "/opt/remnawave/docker-compose.yml", "restart"], timeout=90)
                self.send_telegram("✅ Панель Remnawave перезапущена." if rc == 0 else f"🚨 Ошибка: {esc(err)}")
            elif target in mapping:
                svc = mapping[target]
                run_cmd(["systemctl", "restart", svc], timeout=30)
                time.sleep(2)
                _, st, _ = run_cmd(["systemctl", "is-active", svc])
                self.send_telegram(f"🔄 <code>{esc(svc)}</code> → <b>{esc(st)}</b>")
            else:
                self.send_telegram("Используйте: /restart backend | bot | worker | nginx | panel")

    def _poll_commands_forever(self) -> None:
        offset = 0
        url = f"https://api.telegram.org/bot{self.cfg.watchdog_bot_token}/getUpdates"
        while True:
            try:
                r = httpx.get(url, params={"timeout": 30, "offset": offset}, timeout=40.0)
                if r.status_code == 200:
                    for upd in r.json().get("result", []):
                        offset = int(upd["update_id"]) + 1
                        msg = upd.get("message") or {}
                        chat_id = (msg.get("chat") or {}).get("id")
                        text = msg.get("text") or ""
                        if chat_id == self.cfg.admin_id and text.startswith("/"):
                            self._handle_command(text)
            except Exception as exc:
                print(f"[POLL-ERR] {exc}", file=sys.stderr)
                time.sleep(5)

    # ------------------------------------------------------------------
    # Main Loop
    # ------------------------------------------------------------------
    def run_cycle(self) -> None:
        now = time.time()
        try:
            self.check_services(auto_heal=True)
        except Exception as exc:
            print(f"[ERR services] {exc}", file=sys.stderr)
        try:
            self.check_docker(auto_heal=True)
        except Exception as exc:
            print(f"[ERR docker] {exc}", file=sys.stderr)
        try:
            self.check_http(alert=True)
        except Exception as exc:
            print(f"[ERR http] {exc}", file=sys.stderr)
        try:
            self.check_new_payments()
        except Exception as exc:
            print(f"[ERR payments] {exc}", file=sys.stderr)

        if now - self._last_node_check >= 180:
            self._last_node_check = now
            try:
                self.check_nodes(alert=True)
            except Exception as exc:
                print(f"[ERR nodes] {exc}", file=sys.stderr)

        if now - self._last_quality_check >= 900:
            self._last_quality_check = now
            try:
                self.check_nodes_quality(alert=True)
            except Exception as exc:
                print(f"[ERR quality] {exc}", file=sys.stderr)

        if now - self._last_slow_check >= 900:
            self._last_slow_check = now
            try:
                self.check_backups(alert=True)
                self.check_resources_and_ssl(alert=True)
            except Exception as exc:
                print(f"[ERR slow] {exc}", file=sys.stderr)

        utc_now = datetime.now(timezone.utc)
        today_str = utc_now.strftime("%Y-%m-%d")
        if (
            utc_now.hour == self.cfg.daily_report_utc_hour
            and self.state.get("last_daily_report_date") != today_str
        ):
            self.state["last_daily_report_date"] = today_str
            try:
                self.send_telegram(self.build_status_report("☀️ Утренняя сводка JustVPN", fresh_quality=True))
            except Exception as exc:
                print(f"[ERR daily_report] {exc}", file=sys.stderr)

        self._save_state()

    def run_forever(self) -> None:
        print(
            f"JustVPN Watchdog started (admin_id={self.cfg.admin_id}, "
            f"interactive={self.cfg.interactive_enabled}, xray={XRAY_BIN.is_file()})",
            flush=True,
        )
        if self.cfg.interactive_enabled:
            t = threading.Thread(target=self._poll_commands_forever, daemon=True)
            t.start()

        while True:
            self.run_cycle()
            time.sleep(60)


def main() -> None:
    parser = argparse.ArgumentParser(description="JustVPN 24/7 Server Watchdog Agent")
    parser.add_argument("--once", action="store_true", help="Run all checks once (including RU + YouTube) and print status")
    parser.add_argument("--send-report", action="store_true", help="Send immediate full status report to Admin in Telegram")
    args = parser.parse_args()

    cfg = Config()
    agent = WatchdogAgent(cfg)

    if args.once:
        print(agent.build_status_report("JustVPN Full Check", fresh_quality=True))
        agent._save_state()
        return

    if args.send_report:
        report = agent.build_status_report("🛡 JustVPN Watchdog: проверка РФ + YouTube", fresh_quality=True)
        agent._save_state()
        ok = agent.send_telegram(report)
        print("REPORT_SENT=" + str(ok))
        return

    agent.run_forever()


if __name__ == "__main__":
    main()
