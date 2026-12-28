import hashlib
import os
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel

from app.database.database import db
from app.services.remnawave_client import remnawave_client
from app.services.remnawave_service import DEFAULT_SQUAD_UUID

router = APIRouter(prefix="/free/guest", tags=["Free guest access"])

FREE_GUEST_SQUAD_UUID = os.getenv(
    "FREE_GUEST_SQUAD_UUID",
    "a4aefa73-abbb-4fe2-8bb7-d177d404c3c9",
).strip()

GRANT_SECONDS = 1800  # 30 minutes per watched ad
MAX_REMAINING_SECONDS = 10800  # 3 hours cap
MAX_GRANTS_PER_DAY = 6
MAX_NEW_DEVICES_PER_IP_DAY = int(os.getenv("FREE_GUEST_MAX_NEW_DEVICES_PER_IP_DAY", "2"))
GRANT_COOLDOWN_SECONDS = int(os.getenv("FREE_GUEST_GRANT_COOLDOWN_SECONDS", "25"))

_HWID_RE = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
_TABLE_READY = False


class FreeGuestStatus(BaseModel):
    expires_at: int | None = None
    seconds_remaining: int = 0
    grants_today: int = 0
    max_grants_per_day: int = MAX_GRANTS_PER_DAY
    grant_seconds: int = GRANT_SECONDS
    config: str | None = None


def _ensure_table() -> None:
    global _TABLE_READY
    if _TABLE_READY:
        return
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS free_guest_grants (
            device_hash TEXT PRIMARY KEY,
            expires_at INTEGER NOT NULL DEFAULT 0,
            grants_day TEXT NOT NULL DEFAULT '',
            grants_today INTEGER NOT NULL DEFAULT 0,
            subscription_url TEXT,
            updated_at INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS free_guest_ip_creations (
            ip_hash TEXT NOT NULL,
            day TEXT NOT NULL,
            new_devices INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (ip_hash, day)
        )
        """
    )
    _TABLE_READY = True


def _client_ip_hash(request: Request) -> str | None:
    raw = (
        request.headers.get("x-real-ip")
        or (request.headers.get("x-forwarded-for") or "").split(",")[0]
        or (request.client.host if request.client else "")
    ).strip()
    if not raw:
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _utc_day(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _iso_utc(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _validate_hwid(hwid: str | None) -> str:
    value = (hwid or "").strip()
    if not _HWID_RE.fullmatch(value):
        raise HTTPException(400, "Valid x-hwid header is required")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _unwrap_user(data: Any) -> dict[str, Any]:
    if isinstance(data, dict) and isinstance(data.get("response"), dict):
        return data["response"]
    if isinstance(data, dict):
        return data
    raise ValueError("Unexpected Remnawave response")


def _provision_guest_user(device_hash: str, expiry: int) -> str:
    squad = FREE_GUEST_SQUAD_UUID
    if not squad or squad == DEFAULT_SQUAD_UUID:
        raise HTTPException(503, "Free guest squad is not configured")

    username = f"FREE_G_{device_hash[:12]}"
    expire_iso = _iso_utc(expiry)
    create_payload = {
        "username": username,
        "expireAt": expire_iso,
        "trafficLimitBytes": 0,
        "trafficLimitStrategy": "NO_RESET",
        "hwidDeviceLimit": 1,
        "activeInternalSquads": [squad],
        "description": "JustVPN Free Guest",
    }

    try:
        user: dict[str, Any] | None = None
        try:
            user = _unwrap_user(remnawave_client.get_user_by_username(username))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise

        if user is None:
            try:
                user = _unwrap_user(remnawave_client.create_user(create_payload))
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (400, 409):
                    user = _unwrap_user(remnawave_client.get_user_by_username(username))
                else:
                    raise
        else:
            squads = user.get("activeInternalSquads") or []
            squad_ids = {
                item.get("uuid") if isinstance(item, dict) else item
                for item in squads
            }
            if squad_ids != {squad}:
                raise HTTPException(503, "Free guest user squad mismatch")
            user = _unwrap_user(
                remnawave_client.update_user(
                    {
                        "id": user["id"],
                        "expireAt": expire_iso,
                        "status": "ACTIVE",
                        "activeInternalSquads": [squad],
                        "hwidDeviceLimit": 1,
                    }
                )
            )

        url = str(user.get("subscriptionUrl") or "").strip()
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("Invalid subscription URL from Remnawave")
        return url
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(503, "Free VPN provisioning unavailable") from exc


@router.get("/status", response_model=FreeGuestStatus)
def guest_status(
    response: Response,
    x_hwid: str | None = Header(default=None, alias="x-hwid"),
) -> FreeGuestStatus:
    response.headers["Cache-Control"] = "no-store"
    _ensure_table()
    device_hash = _validate_hwid(x_hwid)
    now = int(time.time())
    today = _utc_day(now)

    row = db.fetchone(
        "SELECT expires_at, grants_day, grants_today, subscription_url FROM free_guest_grants WHERE device_hash = ?",
        (device_hash,),
    )
    if not row:
        return FreeGuestStatus()

    expires_at = int(row["expires_at"] or 0)
    grants_today = int(row["grants_today"] or 0) if row["grants_day"] == today else 0
    remaining = max(0, expires_at - now)
    return FreeGuestStatus(
        expires_at=expires_at if remaining > 0 else None,
        seconds_remaining=remaining,
        grants_today=grants_today,
        max_grants_per_day=MAX_GRANTS_PER_DAY,
        grant_seconds=GRANT_SECONDS,
        config=row["subscription_url"] if remaining > 0 else None,
    )


@router.post("/grant", response_model=FreeGuestStatus)
def guest_grant(
    request: Request,
    response: Response,
    x_hwid: str | None = Header(default=None, alias="x-hwid"),
) -> FreeGuestStatus:
    response.headers["Cache-Control"] = "no-store"
    _ensure_table()
    device_hash = _validate_hwid(x_hwid)
    ip_hash = _client_ip_hash(request)
    now = int(time.time())
    today = _utc_day(now)

    with db.transaction() as cur:
        cur.execute(
            "SELECT expires_at, grants_day, grants_today, updated_at FROM free_guest_grants WHERE device_hash = ?",
            (device_hash,),
        )
        row = cur.fetchone()
        is_new_device = row is None
        if not is_new_device and GRANT_COOLDOWN_SECONDS > 0:
            last_updated = int(row["updated_at"] or 0)
            elapsed = now - last_updated
            if 0 <= elapsed < GRANT_COOLDOWN_SECONDS:
                wait = GRANT_COOLDOWN_SECONDS - elapsed
                raise HTTPException(
                    429,
                    f"Подождите {wait} сек. перед следующим начислением.",
                )
        if is_new_device and ip_hash and MAX_NEW_DEVICES_PER_IP_DAY > 0:
            cur.execute(
                "SELECT new_devices FROM free_guest_ip_creations WHERE ip_hash = ? AND day = ?",
                (ip_hash, today),
            )
            ip_row = cur.fetchone()
            created_today = int(ip_row["new_devices"] or 0) if ip_row else 0
            if created_today >= MAX_NEW_DEVICES_PER_IP_DAY:
                raise HTTPException(
                    429,
                    "Слишком много новых бесплатных устройств с этого IP сегодня. Попробуйте завтра.",
                )
            cur.execute(
                """
                INSERT INTO free_guest_ip_creations (ip_hash, day, new_devices, updated_at)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(ip_hash, day) DO UPDATE SET
                    new_devices = new_devices + 1,
                    updated_at = excluded.updated_at
                """,
                (ip_hash, today, now),
            )

        current_expiry = int(row["expires_at"] or 0) if row else 0
        grants_today = (
            int(row["grants_today"] or 0)
            if row and row["grants_day"] == today
            else 0
        )

        if grants_today >= MAX_GRANTS_PER_DAY:
            raise HTTPException(429, "Дневной лимит бесплатных начислений достигнут")

        base_expiry = max(now, current_expiry)
        new_expiry = min(base_expiry + GRANT_SECONDS, now + MAX_REMAINING_SECONDS)
        new_grants = grants_today + 1

        cur.execute(
            """
            INSERT INTO free_guest_grants (device_hash, expires_at, grants_day, grants_today, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(device_hash) DO UPDATE SET
                expires_at = excluded.expires_at,
                grants_day = excluded.grants_day,
                grants_today = excluded.grants_today,
                updated_at = excluded.updated_at
            """,
            (device_hash, new_expiry, today, new_grants, now),
        )

    sub_url = _provision_guest_user(device_hash, new_expiry)
    db.execute(
        "UPDATE free_guest_grants SET subscription_url = ?, updated_at = ? WHERE device_hash = ?",
        (sub_url, int(time.time()), device_hash),
    )

    return FreeGuestStatus(
        expires_at=new_expiry,
        seconds_remaining=max(0, new_expiry - int(time.time())),
        grants_today=new_grants,
        max_grants_per_day=MAX_GRANTS_PER_DAY,
        grant_seconds=GRANT_SECONDS,
        config=sub_url,
    )
