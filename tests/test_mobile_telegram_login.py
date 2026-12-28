import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from app.database.database import Database
from app.services.auth.mobile_telegram import LoginRateLimit, MobileTelegramSessions


class MobileTelegramSessionsTests(unittest.TestCase):
    def setUp(self):
        self.database = Database()
        self.assertEqual(self.database.fetchone("PRAGMA database_list")[2], "")
        self.addCleanup(self.database.close)
        self.sessions = MobileTelegramSessions(self.database)
        self.sessions.create_table()

    def test_approval_redeems_once_and_start_cannot_redeem(self):
        start, poll = self.sessions.issue("test-origin")
        self.assertEqual(self.sessions.redeem(start), ("expired", None))
        self.assertEqual(self.sessions.redeem(poll), ("pending", None))
        self.assertTrue(self.sessions.approve(start, 42))
        with ThreadPoolExecutor(max_workers=4) as threads:
            results = list(threads.map(self.sessions.redeem, [poll] * 8))
        self.assertEqual(results.count(("approved", 42)), 1)
        self.assertEqual(results.count(("expired", None)), 7)

    def test_rate_limit_and_expiry(self):
        with patch("app.services.auth.mobile_telegram.time.time", return_value=1000):
            start, poll = self.sessions.issue("test-origin")
            for _ in range(7):
                self.sessions.issue("test-origin")
            with self.assertRaises(LoginRateLimit):
                self.sessions.issue("test-origin")
        with patch("app.services.auth.mobile_telegram.time.time", return_value=1300):
            self.assertFalse(self.sessions.can_confirm(start))
            self.assertFalse(self.sessions.approve(start, 42))
            self.assertEqual(self.sessions.redeem(poll), ("expired", None))


if __name__ == "__main__":
    unittest.main()
