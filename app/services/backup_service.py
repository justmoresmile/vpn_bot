import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from loguru import logger

from app.config import settings

BACKUP_ROOT = Path(
    os.getenv("JUSTVPN_BACKUP_DIR", "/root/backups/justvpn-auto")
)
MAX_PAYMENT_SNAPSHOTS = 50


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(row[1]) for row in rows}
    except sqlite3.Error:
        return set()


def _export_paid_users(db_path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        user_cols = _table_columns(conn, "users")
        sub_cols = _table_columns(conn, "subscriptions")
        wallet_cols = _table_columns(conn, "wallets")
        pay_cols = _table_columns(conn, "payments")

        if not user_cols:
            return {"generated_at": int(time.time()), "users": []}

        paid_user_ids: set[int] = set()
        if "user_id" in pay_cols and "status" in pay_cols:
            for row in conn.execute(
                "SELECT DISTINCT user_id FROM payments WHERE status IN ('paid', 'succeeded', 'completed')"
            ):
                if row["user_id"] is not None:
                    paid_user_ids.add(int(row["user_id"]))

        if "user_id" in sub_cols and "status" in sub_cols:
            for row in conn.execute(
                "SELECT DISTINCT user_id FROM subscriptions WHERE status = 'active'"
            ):
                if row["user_id"] is not None:
                    paid_user_ids.add(int(row["user_id"]))

        if "user_id" in wallet_cols and "balance_kopecks" in wallet_cols:
            for row in conn.execute(
                "SELECT DISTINCT user_id FROM wallets WHERE balance_kopecks > 0"
            ):
                if row["user_id"] is not None:
                    paid_user_ids.add(int(row["user_id"]))

        users_out: list[dict[str, Any]] = []
        for uid in sorted(paid_user_ids):
            u_row = conn.execute(
                "SELECT * FROM users WHERE id = ?", (uid,)
            ).fetchone()
            if not u_row:
                continue
            u_dict = dict(u_row)

            w_row = (
                conn.execute(
                    "SELECT * FROM wallets WHERE user_id = ?", (uid,)
                ).fetchone()
                if wallet_cols
                else None
            )
            subs = (
                [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM subscriptions WHERE user_id = ? ORDER BY id DESC",
                        (uid,),
                    ).fetchall()
                ]
                if sub_cols
                else []
            )
            pay_summary = None
            if "user_id" in pay_cols and "amount_kopecks" in pay_cols:
                p_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt,
                           COALESCE(SUM(amount_kopecks), 0) AS total_kopecks,
                           MAX(created_at) AS last_paid_at
                    FROM payments
                    WHERE user_id = ? AND status IN ('paid', 'succeeded', 'completed')
                    """,
                    (uid,),
                ).fetchone()
                if p_row:
                    pay_summary = dict(p_row)

            users_out.append(
                {
                    "user": {
                        k: u_dict.get(k)
                        for k in (
                            "id",
                            "email",
                            "telegram_id",
                            "username",
                            "first_name",
                            "remnawave_uuid",
                            "created_at",
                        )
                        if k in u_dict
                    },
                    "wallet": dict(w_row) if w_row else None,
                    "subscriptions": subs,
                    "payments_summary": pay_summary,
                }
            )

        return {
            "generated_at": int(time.time()),
            "generated_iso": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "database_path": str(db_path),
            "paid_users_count": len(users_out),
            "users": users_out,
        }
    finally:
        conn.close()


def _sqlite_hot_backup(src_path: Path, dst_path: Path) -> None:
    tmp_path = dst_path.with_suffix(".db.tmp")
    src = sqlite3.connect(str(src_path), timeout=20)
    dst = sqlite3.connect(str(tmp_path), timeout=20)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, dst_path)


def backup_paid_users_snapshot(reason: str = "manual") -> dict[str, Any]:
    """Creates a JSON snapshot of all paid/active users plus a hot SQLite backup."""
    db_path = Path(settings.database_path)
    out_dir = BACKUP_ROOT / "payments"
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(BACKUP_ROOT, 0o700)
        os.chmod(out_dir, 0o700)
    except OSError:
        pass

    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    safe_reason = "".join(c if c.isalnum() or c in "_-" else "_" for c in reason)[:40]

    snapshot = _export_paid_users(db_path)
    snapshot["reason"] = safe_reason
    payload = json.dumps(snapshot, ensure_ascii=False, indent=2)

    snap_file = out_dir / f"paid_users_{ts}_{safe_reason}.json"
    latest_file = out_dir / "paid_users_latest.json"

    snap_file.write_text(payload, encoding="utf-8")
    os.chmod(snap_file, 0o600)

    tmp_latest = latest_file.with_suffix(".json.tmp")
    tmp_latest.write_text(payload, encoding="utf-8")
    os.chmod(tmp_latest, 0o600)
    os.replace(tmp_latest, latest_file)

    if db_path.is_file():
        _sqlite_hot_backup(db_path, out_dir / "vpn_latest.db")

    # Optional off-site upload to Yandex Disk (non-fatal if unconfigured/offline)
    try:
        import importlib.util

        uploader_path = Path("/opt/vpn_bot/scripts/upload_yandex_disk.py")
        if uploader_path.is_file():
            spec = importlib.util.spec_from_file_location(
                "upload_yandex_disk", str(uploader_path)
            )
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                files = [str(latest_file)]
                if (out_dir / "vpn_latest.db").is_file():
                    files.append(str(out_dir / "vpn_latest.db"))
                mod.upload_files("payments", files)
    except Exception:
        logger.exception("Yandex Disk payment backup upload failed (local backup preserved)")

    # Rotate older payment JSON snapshots
    snaps = sorted(out_dir.glob("paid_users_20*.json"))
    if len(snaps) > MAX_PAYMENT_SNAPSHOTS:
        for old in snaps[: len(snaps) - MAX_PAYMENT_SNAPSHOTS]:
            try:
                old.unlink()
            except OSError:
                pass

    logger.info(
        "Paid users backup saved: file={} count={}",
        snap_file.name,
        snapshot.get("paid_users_count", 0),
    )
    return {
        "file": str(snap_file),
        "latest": str(latest_file),
        "paid_users_count": snapshot.get("paid_users_count", 0),
    }
