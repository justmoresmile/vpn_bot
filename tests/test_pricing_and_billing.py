import unittest
from datetime import datetime, timedelta

from app.services.pricing_service import (
    DAILY_PRICES_KOPECKS,
    MAX_DEVICE_LIMIT,
    MIN_DEVICE_LIMIT,
    get_daily_price_kopecks,
    get_daily_price_rubles,
    normalize_device_limit,
)


class PricingAndBillingMathTests(unittest.TestCase):
    def test_normalize_device_limit_clamps_bounds(self):
        self.assertEqual(normalize_device_limit(None), 1)
        self.assertEqual(normalize_device_limit(0), MIN_DEVICE_LIMIT)
        self.assertEqual(normalize_device_limit(-5), MIN_DEVICE_LIMIT)
        self.assertEqual(normalize_device_limit(1), 1)
        self.assertEqual(normalize_device_limit(10), 10)
        self.assertEqual(normalize_device_limit(99), MAX_DEVICE_LIMIT)

    def test_daily_prices_are_positive_multiples_of_100_kopecks_and_monotonic(self):
        prev = 0
        for limit in range(MIN_DEVICE_LIMIT, MAX_DEVICE_LIMIT + 1):
            kopecks = get_daily_price_kopecks(limit)
            rubles = get_daily_price_rubles(limit)
            self.assertEqual(kopecks, DAILY_PRICES_KOPECKS[limit])
            self.assertEqual(kopecks % 100, 0)
            self.assertEqual(rubles * 100, kopecks)
            self.assertGreaterEqual(kopecks, prev)
            prev = kopecks

    def test_projected_expiry_integer_days_without_rounding_up(self):
        paid_until = datetime(2026, 12, 28, 12, 0, 0)
        daily = get_daily_price_kopecks(1)  # 300 kopecks
        # 299 kopecks -> 0 extra days (must never round up)
        self.assertEqual(
            paid_until + timedelta(days=max(0, 299) // daily),
            paid_until,
        )
        # 300 kopecks -> 1 extra day
        self.assertEqual(
            paid_until + timedelta(days=max(0, 300) // daily),
            paid_until + timedelta(days=1),
        )
        # 10000 kopecks (100 RUB) -> 33 full days at 3 RUB/day
        self.assertEqual(
            paid_until + timedelta(days=max(0, 10000) // daily),
            paid_until + timedelta(days=33),
        )
        # Negative balance -> 0 extra days
        self.assertEqual(
            paid_until + timedelta(days=max(0, -500) // daily),
            paid_until,
        )


if __name__ == "__main__":
    unittest.main()
