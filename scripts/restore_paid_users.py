#!/usr/bin/env python3
"""
Restore paid/active JustVPN users from paid_users_latest.json into a Remnawave panel.

Usage:
  python3 restore_paid_users.py --dry-run
  python3 restore_paid_users.py --apply --file /root/backups/justvpn-auto/payments/paid_users_latest.json
"""
import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, "/opt/vpn_bot")

from app.services.remnawave_client import remnawave_client
from app.services.remnawave_service import DEFAULT_SQUAD_UUID


def iso_utc(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def main() -> None:
    parser = argparse.ArgumentParser(description="Restore paid JustVPN users to Remnawave")
    parser.add_argument(
        "--file",
        default="/root/backups/justvpn-auto/payments/paid_users_latest.json",
        help="Path to paid_users JSON snapshot",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually create/update users in Remnawave (default is dry-run)",
    )
    args = parser.parse_args()

    snap = json.loads(Path(args.file).read_text(encoding="utf-8"))
    users = snap.get("users", [])
    now = int(time.time())
    print(f"Loaded {len(users)} paid/active user records from {args.file} (apply={args.apply})")

    restored = 0
    skipped = 0
    for entry in users:
        user = entry.get("user") or {}
        wallet = entry.get("wallet") or {}
        subs = entry.get("subscriptions") or []
        uid = user.get("id")
        if not uid:
            continue

        active_sub = next(
            (s for s in subs if s.get("status") == "active" and int(s.get("expires_at") or 0) > now),
            None,
        )
        if not active_sub:
            skipped += 1
            continue

        username = f"u_{uid}"
        expires_at = int(active_sub["expires_at"])
        device_limit = int(wallet.get("device_limit") or active_sub.get("device_limit") or 1)
        payload = {
            "username": username,
            "expireAt": iso_utc(expires_at),
            "trafficLimitBytes": 0,
            "trafficLimitStrategy": "NO_RESET",
            "hwidDeviceLimit": max(1, min(10, device_limit)),
            "activeInternalSquads": [DEFAULT_SQUAD_UUID],
            "description": f"Restored JustVPN user {uid}",
        }
        if not args.apply:
            print(f"[DRY-RUN] would restore {username} expireAt={payload['expireAt']} devices={payload['hwidDeviceLimit']}")
            restored += 1
            continue

        try:
            existing = remnawave_client.get_user_by_username(username)
            rem_user = existing.get("response", existing) if isinstance(existing, dict) else None
            if rem_user and rem_user.get("id"):
                remnawave_client.update_user({
                    "id": rem_user["id"],
                    "expireAt": payload["expireAt"],
                    "status": "ACTIVE",
                    "activeInternalSquads": [DEFAULT_SQUAD_UUID],
                    "hwidDeviceLimit": payload["hwidDeviceLimit"],
                })
                print(f"[UPDATED] {username}")
            else:
                remnawave_client.create_user(payload)
                print(f"[CREATED] {username}")
            restored += 1
        except Exception as exc:
            print(f"[ERROR] {username}: {exc}")

    print(f"Done: restored={restored} skipped_expired={skipped}")


if __name__ == "__main__":
    main()
