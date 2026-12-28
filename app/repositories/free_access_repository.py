import hashlib
import secrets


class RewardLimit(Exception):
    pass


class InvalidRewardSession(Exception):
    pass


class FreeAccessRepository:
    def __init__(self, database):
        self.db = database

    @staticmethod
    def _digest(token):
        return hashlib.sha256(token.encode("ascii")).hexdigest()

    def issue(self, user_id, now, daily_limit):
        token = secrets.token_urlsafe(24)
        expires = now + 900
        day = now - now % 86400
        with self.db.transaction() as cursor:
            earned = cursor.execute(
                "SELECT COUNT(*) FROM free_rewards WHERE user_id=? AND credited_at>=?",
                (user_id, day),
            ).fetchone()[0]
            pending = cursor.execute(
                """SELECT COUNT(*) FROM free_reward_sessions
                   WHERE user_id=? AND consumed_at IS NULL AND expires_at>=?""",
                (user_id, now),
            ).fetchone()[0]
            if earned >= daily_limit or pending >= 2:
                raise RewardLimit()
            cursor.execute(
                "INSERT INTO free_reward_sessions VALUES (?, ?, ?, ?, NULL)",
                (self._digest(token), user_id, now, expires),
            )
        return token, expires

    def credit(self, token, transaction_id, event_at, now, reward_seconds,
               daily_limit, max_seconds):
        day = now - now % 86400
        digest = self._digest(token)
        with self.db.transaction() as cursor:
            if cursor.execute(
                "SELECT 1 FROM free_rewards WHERE transaction_id=?",
                (transaction_id,),
            ).fetchone():
                return False
            session = cursor.execute(
                """SELECT user_id, created_at, expires_at, consumed_at
                   FROM free_reward_sessions WHERE token_hash=?""",
                (digest,),
            ).fetchone()
            if not session or not session[1] <= event_at <= session[2]:
                raise InvalidRewardSession()
            if session[3] is not None:
                return False
            user_id = session[0]
            count = cursor.execute(
                "SELECT COUNT(*) FROM free_rewards WHERE user_id=? AND credited_at>=?",
                (user_id, day),
            ).fetchone()[0]
            if count >= daily_limit:
                raise RewardLimit()
            current = cursor.execute(
                "SELECT expires_at FROM free_access WHERE user_id=?", (user_id,),
            ).fetchone()
            base = max(now, current[0]) if current else now
            grant = min(reward_seconds, max(0, now + max_seconds - base))
            if grant <= 0:
                raise RewardLimit()
            new_expiry = base + grant
            cursor.execute(
                """INSERT INTO free_access(user_id, expires_at) VALUES (?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET expires_at=excluded.expires_at""",
                (user_id, new_expiry),
            )
            cursor.execute(
                "INSERT INTO free_rewards VALUES (?, ?, ?, ?, ?, ?)",
                (transaction_id, digest, user_id, grant, now, new_expiry),
            )
            cursor.execute(
                "UPDATE free_reward_sessions SET consumed_at=? WHERE token_hash=?",
                (now, digest),
            )
        return True

    def expiry(self, user_id):
        row = self.db.fetchone(
            "SELECT expires_at FROM free_access WHERE user_id=?", (user_id,),
        )
        return row[0] if row else None

    def history(self, user_id):
        return self.db.fetchall(
            """SELECT seconds, credited_at, expires_at FROM free_rewards
               WHERE user_id=? ORDER BY credited_at DESC, rowid DESC LIMIT 50""",
            (user_id,),
        )
