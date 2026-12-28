from app.database.database import db


def create_free_access_tables():
    with db.transaction() as cursor:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS free_access (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS free_reward_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                consumed_at INTEGER
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_free_reward_sessions_user
            ON free_reward_sessions(user_id, expires_at)
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS free_rewards (
                transaction_id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL UNIQUE REFERENCES free_reward_sessions(token_hash) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                seconds INTEGER NOT NULL CHECK(seconds > 0),
                credited_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_free_rewards_user
            ON free_rewards(user_id, credited_at)
        """)
