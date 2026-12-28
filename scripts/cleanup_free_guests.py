#!/usr/bin/env python3
"""
Автоматическая очистка неактивных бесплатных гостей (FREE_G_*)
из Remnawave и SQLite (таблица free_guest_grants).

Безопасность:
- Трогает ТОЛЬКО записи с префиксом username `FREE_G_`.
- Перед удалением из Remnawave проверяет, что пользователь состоит
  исключительно в FREE_GUEST_SQUAD_UUID и не относится к Default/Premium.
- Поддерживает --dry-run для безопасной проверки.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.database.database import db
from app.services.remnawave_client import remnawave_client
from app.services.remnawave_service import DEFAULT_SQUAD_UUID

FREE_GUEST_SQUAD_UUID = os.getenv(
    "FREE_GUEST_SQUAD_UUID",
    "a4aefa73-abbb-4fe2-8bb7-d177d404c3c9",
).strip()

DEFAULT_RETENTION_DAYS = int(os.getenv("FREE_GUEST_RETENTION_DAYS", "7"))


def _unwrap_user(data: object) -> dict | None:
    if isinstance(data, dict) and isinstance(data.get("response"), dict):
        return data["response"]
    if isinstance(data, dict):
        return data
    return None


def cleanup_stale_free_guests(
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    dry_run: bool = False,
) -> dict[str, int]:
    if not FREE_GUEST_SQUAD_UUID or FREE_GUEST_SQUAD_UUID == DEFAULT_SQUAD_UUID:
        raise RuntimeError("FREE_GUEST_SQUAD_UUID is not configured safely")

    now = int(time.time())
    cutoff = now - max(1, retention_days) * 86400

    # Проверяем, существует ли таблица
    table_exists = db.fetchone(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='free_guest_grants'"
    )
    if not table_exists:
        return {"candidates": 0, "deleted_remnawave": 0, "deleted_db": 0, "skipped": 0}

    rows = db.fetchall(
        """
        SELECT device_hash, expires_at, updated_at
        FROM free_guest_grants
        WHERE expires_at < ? AND updated_at < ?
        ORDER BY updated_at ASC
        """,
        (cutoff, cutoff),
    )

    stats = {
        "candidates": len(rows),
        "deleted_remnawave": 0,
        "deleted_db": 0,
        "skipped": 0,
        "errors": 0,
    }

    for row in rows:
        device_hash = str(row["device_hash"] or "").strip()
        if not device_hash:
            stats["skipped"] += 1
            continue

        username = f"FREE_G_{device_hash[:12]}"
        if not username.startswith("FREE_G_"):
            stats["skipped"] += 1
            continue

        user = None
        try:
            user = _unwrap_user(remnawave_client.get_user_by_username(username))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                print(f"[WARN] {username}: HTTP {exc.response.status_code}", flush=True)
                stats["errors"] += 1
                continue
        except Exception as exc:
            print(f"[WARN] {username}: {exc}", flush=True)
            stats["errors"] += 1
            continue

        if user is not None:
            # Жёсткая проверка: только Free Squad, никаких Premium/Default!
            squads = user.get("activeInternalSquads") or []
            squad_ids = {
                item.get("uuid") if isinstance(item, dict) else item
                for item in squads
            }
            if squad_ids != {FREE_GUEST_SQUAD_UUID}:
                print(
                    f"[SKIP] {username}: squad mismatch ({squad_ids})",
                    flush=True,
                )
                stats["skipped"] += 1
                continue

            remna_id = user.get("uuid") or user.get("id")
            if not remna_id:
                stats["skipped"] += 1
                continue

            if dry_run:
                print(f"[DRY-RUN] Would delete Remnawave user {username} ({remna_id})", flush=True)
                stats["deleted_remnawave"] += 1
            else:
                try:
                    remnawave_client.delete_user(remna_id)
                    stats["deleted_remnawave"] += 1
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 404:
                        print(
                            f"[WARN] Failed to delete {username} from Remnawave: HTTP {exc.response.status_code}",
                            flush=True,
                        )
                        stats["errors"] += 1
                        continue
                except Exception as exc:
                    print(f"[WARN] Failed to delete {username}: {exc}", flush=True)
                    stats["errors"] += 1
                    continue

        if dry_run:
            print(f"[DRY-RUN] Would delete DB row {device_hash}", flush=True)
            stats["deleted_db"] += 1
        else:
            db.execute(
                "DELETE FROM free_guest_grants WHERE device_hash = ?",
                (device_hash,),
            )
            stats["deleted_db"] += 1

    # Также чистим старые записи дневного IP rate-limit (> 2 дней)
    ip_table_exists = db.fetchone(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='free_guest_ip_creations'"
    )
    if ip_table_exists and not dry_run:
        db.execute(
            "DELETE FROM free_guest_ip_creations WHERE updated_at < ?",
            (now - 2 * 86400,),
        )

    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Clean up expired FREE_G_* guest users")
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_RETENTION_DAYS,
        help="Delete Free guest profiles expired for more than N days (default: 7)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be deleted without making changes",
    )
    args = parser.parse_args()

    stats = cleanup_stale_free_guests(retention_days=args.days, dry_run=args.dry_run)
    print(
        f"Free guest cleanup (days={args.days}, dry_run={args.dry_run}): {stats}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
