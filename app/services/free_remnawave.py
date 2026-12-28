import os
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from app.services.remnawave_service import DEFAULT_SQUAD_UUID


class FreeProvisioningUnavailable(Exception):
    pass


class FreeAccessExpired(Exception):
    pass


def _settings():
    base = os.getenv("FREE_REMNAWAVE_API_URL", "").rstrip("/")
    token = os.getenv("FREE_REMNAWAVE_API_TOKEN", "")
    squad = os.getenv("FREE_REMNAWAVE_SQUAD_UUID", "")
    try:
        parsed = urlsplit(base)
        squad = str(UUID(squad))
    except ValueError:
        return None
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
        or parsed.query or parsed.fragment or not token or squad == DEFAULT_SQUAD_UUID
    ):
        return None
    return base, token, squad


def provisioning_enabled():
    return _settings() is not None


def _user(response):
    response.raise_for_status()
    result = response.json()["response"]
    if not isinstance(result, dict):
        raise ValueError("Unexpected Remnawave user")
    return result


def _expiry_string(expiry):
    return datetime.fromtimestamp(expiry, tz=timezone.utc).isoformat(timespec="seconds")


def subscription_link(repository, user_id):
    settings = _settings()
    if not settings:
        raise FreeProvisioningUnavailable()
    base, token, squad = settings
    expiry = repository.expiry(user_id)
    if expiry is None or expiry <= int(time.time()):
        raise FreeAccessExpired()
    username = f"FREE_USERS_{user_id}"
    payload = {
        "username": username,
        "expireAt": _expiry_string(expiry),
        "trafficLimitBytes": 0,
        "trafficLimitStrategy": "NO_RESET",
        "hwidDeviceLimit": 1,
        "activeInternalSquads": [squad],
        "description": "JustVPN Free",
    }

    try:
        with httpx.Client(
            base_url=base, timeout=5, follow_redirects=False,
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            path = f"/api/users/by-username/{username}"
            response = client.get(path)
            if response.status_code == 404:
                response = client.post("/api/users", json=payload)
                if response.status_code in (400, 409):
                    # Remnawave 3.4.4 documents duplicate creation as 400.
                    existing = client.get(path)
                    if existing.is_success:
                        response = existing
            user = _user(response)
            if user.get("username") != username or type(user.get("id")) is not int or user["id"] <= 0:
                raise ValueError("Unexpected Free user")
            remote_expiry = datetime.fromisoformat(user["expireAt"].replace("Z", "+00:00"))
            expiry = repository.expiry(user_id)
            if expiry is None or expiry <= int(time.time()):
                raise FreeAccessExpired()
            squads = user.get("activeInternalSquads")
            if not isinstance(squads, list):
                raise ValueError("Cannot verify Free squads")
            squad_ids = {item.get("uuid") if isinstance(item, dict) else item for item in squads}
            if squad_ids != {squad}:
                # A mismatched record must never yield credentials or be migrated implicitly.
                raise FreeProvisioningUnavailable()
            if remote_expiry.timestamp() < expiry:
                user = _user(client.patch("/api/users", json={
                    "id": user["id"],
                    "expireAt": _expiry_string(expiry),
                    "status": "ACTIVE",
                    "activeInternalSquads": [squad],
                    "hwidDeviceLimit": 1,
                }))
            elif remote_expiry.timestamp() > expiry:
                raise FreeProvisioningUnavailable()
            if user.get("username") != username or type(user.get("id")) is not int or user["id"] <= 0:
                raise ValueError("Unexpected Free update response")
            final_squads = user.get("activeInternalSquads")
            if not isinstance(final_squads, list) or {
                item.get("uuid") if isinstance(item, dict) else item for item in final_squads
            } != {squad}:
                raise FreeProvisioningUnavailable()
            if repository.expiry(user_id) is None or expiry <= int(time.time()):
                raise FreeAccessExpired()
            url = user["subscriptionUrl"]
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
                raise ValueError("Unexpected subscription link")
            return url
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise FreeProvisioningUnavailable() from exc
