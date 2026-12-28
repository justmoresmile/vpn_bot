import hashlib
import secrets
import time

from app.database.database import Database, db

LOGIN_TTL_SECONDS = 300
START_PREFIX = "jvpn_"
CALLBACK_PREFIX = "mobile_login:"


class LoginRateLimit(Exception):
    pass


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class MobileTelegramSessions:
    def __init__(self, database: Database):
        self.database = database

    def create_table(self) -> None:
        self.database.execute("""
            CREATE TABLE IF NOT EXISTS mobile_telegram_logins (
                start_hash TEXT PRIMARY KEY,
                poll_hash TEXT NOT NULL UNIQUE,
                origin_hash TEXT NOT NULL,
                approved_user_id INTEGER,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            )
        """)
        self.database.execute("""
            CREATE INDEX IF NOT EXISTS idx_mobile_telegram_login_attempts
            ON mobile_telegram_logins (origin_hash, created_at)
        """)

    def issue(self, origin_hash: str) -> tuple[str, str]:
        now = int(time.time())
        start = secrets.token_urlsafe(24)
        poll = secrets.token_urlsafe(32)
        with self.database.transaction() as cursor:
            cursor.execute("DELETE FROM mobile_telegram_logins WHERE expires_at <= ?", (now,))
            total = cursor.execute("SELECT COUNT(*) FROM mobile_telegram_logins").fetchone()[0]
            recent = cursor.execute(
                """SELECT COUNT(*) FROM mobile_telegram_logins
                   WHERE origin_hash = ? AND created_at > ?""",
                (origin_hash, now - 60),
            ).fetchone()[0]
            if recent >= 8 or total >= 10000:
                raise LoginRateLimit()
            cursor.execute(
                """INSERT INTO mobile_telegram_logins
                   (start_hash, poll_hash, origin_hash, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (_digest(start), _digest(poll), origin_hash, now, now + LOGIN_TTL_SECONDS),
            )
        return start, poll

    def can_confirm(self, start: str) -> bool:
        return self.database.fetchone(
            """SELECT 1 FROM mobile_telegram_logins
               WHERE start_hash = ?
                 AND expires_at > ? AND approved_user_id IS NULL""",
            (_digest(start), int(time.time())),
        ) is not None

    def approve(self, start: str, user_id: int) -> bool:
        result = self.database.execute(
            """UPDATE mobile_telegram_logins SET approved_user_id = ?
               WHERE start_hash = ?
                 AND expires_at > ? AND approved_user_id IS NULL""",
            (user_id, _digest(start), int(time.time())),
        )
        return result.rowcount == 1

    def redeem(self, poll: str) -> tuple[str, int | None]:
        with self.database.transaction() as cursor:
            digest = _digest(poll)
            row = cursor.execute(
                """SELECT approved_user_id FROM mobile_telegram_logins
                   WHERE poll_hash = ? AND expires_at > ?""",
                (digest, int(time.time())),
            ).fetchone()
            if row is None:
                return "expired", None
            if row["approved_user_id"] is None:
                return "pending", None
            cursor.execute("DELETE FROM mobile_telegram_logins WHERE poll_hash = ?", (digest,))
            return "approved", row["approved_user_id"]


mobile_telegram_sessions = MobileTelegramSessions(db)
