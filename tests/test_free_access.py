import asyncio
import base64
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from app.database.database import db
from app.database.free_access_schema import create_free_access_tables
from app.repositories.free_access_repository import FreeAccessRepository, RewardLimit
from app.services.admob_ssv import AdMobVerifier, InvalidAdMobCallback


class RewardRepositoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The test command sets DATABASE_PATH=:memory: before importing the app.
        assert db.fetchone("PRAGMA database_list")[2] == ""
        db.execute("CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY)")
        create_free_access_tables()
        create_free_access_tables()

    def test_one_transaction_and_one_session_are_single_use_under_concurrency(self):
        db.execute("INSERT INTO users VALUES (1)")
        repository = FreeAccessRepository(db)
        now = int(time.time())
        token, _ = repository.issue(1, now, 3)
        def submit(_):
            return repository.credit(token, "duplicate", now, now, 3600, 3, 10800)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit, range(20)))
        self.assertEqual(sum(results), 1)
        self.assertFalse(repository.credit(token, "different", now, now, 3600, 3, 10800))
        self.assertEqual(repository.expiry(1), now + 3600)
        self.assertEqual(len(repository.history(1)), 1)

    def test_accounts_are_isolated_and_time_cannot_exceed_cap(self):
        db.execute("INSERT INTO users VALUES (2)")
        repository = FreeAccessRepository(db)
        now = int(time.time())
        token, _ = repository.issue(2, now, 3)
        self.assertTrue(repository.credit(token, "limited", now, now, 3600, 3, 1800))
        second, _ = repository.issue(2, now, 3)
        with self.assertRaises(RewardLimit):
            repository.credit(second, "over-cap", now, now, 3600, 3, 1800)
        self.assertEqual(repository.expiry(2), now + 1800)
        self.assertEqual(repository.history(2)[0]["seconds"], 1800)

    def test_daily_limit(self):
        db.execute("INSERT INTO users VALUES (3)")
        repository = FreeAccessRepository(db)
        now = int(time.time())
        token, _ = repository.issue(3, now, 1)
        self.assertTrue(repository.credit(token, "daily", now, now, 3600, 1, 10800))
        with self.assertRaises(RewardLimit):
            repository.issue(3, now, 1)


class AdMobVerifierTests(unittest.TestCase):
    def test_raw_encoded_payload_is_verified_and_rewrites_are_rejected(self):
        key = ec.generate_private_key(ec.SECP256R1())
        verifier = AdMobVerifier()
        verifier.keys = {"42": key.public_key()}
        verifier.loaded_at = time.monotonic()
        signed = urlencode({"custom_data": "test token", "transaction_id": "one"}).encode()
        signature = base64.urlsafe_b64encode(
            key.sign(signed, ec.ECDSA(hashes.SHA256())),
        ).rstrip(b"=")
        query = signed + b"&signature=" + signature + b"&key_id=42"
        self.assertEqual(asyncio.run(verifier.verify(query))["custom_data"], "test token")
        with self.assertRaises(InvalidAdMobCallback):
            asyncio.run(verifier.verify(query.replace(b"one", b"two")))
        with self.assertRaises(InvalidAdMobCallback):
            asyncio.run(verifier.verify(query + b"&key_id=42"))

class FreeApiTests(unittest.TestCase):
    def test_auth_signed_callback_and_replay(self):
        import os
        from types import SimpleNamespace
        from unittest.mock import patch

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.dependencies.auth import get_current_user
        from app.api.routes.free_access import admob_verifier, router

        db.execute("CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO users VALUES (42)")
        create_free_access_tables()
        app = FastAPI()
        app.include_router(router)
        key = ec.generate_private_key(ec.SECP256R1())
        with (
            TestClient(app) as client,
            patch.dict(os.environ, {"FREE_ADMOB_SSV_AD_UNITS": "test-unit"}),
            patch.object(admob_verifier, "keys", {"42": key.public_key()}),
            patch.object(admob_verifier, "loaded_at", time.monotonic()),
        ):
            self.assertEqual(client.get("/free/status").status_code, 401)
            app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=42)
            self.assertEqual(client.get("/free/status").json()["seconds_remaining"], 0)
            self.assertEqual(client.get("/free/link").status_code, 503)
            token = client.post("/free/reward-session").json()["custom_data"]
            signed = urlencode({
                "ad_unit": "test-unit",
                "custom_data": token,
                "timestamp": int(time.time() * 1000),
                "transaction_id": "api-verified",
            }).encode()
            signature = base64.urlsafe_b64encode(
                key.sign(signed, ec.ECDSA(hashes.SHA256())),
            ).rstrip(b"=")
            query = (signed + b"&signature=" + signature + b"&key_id=42").decode()
            path = "/free/admob/ssv?"
            self.assertEqual(client.get(path + query.replace("api-verified", "tampered")).status_code, 400)
            self.assertTrue(client.get(path + query).json()["credited"])
            self.assertFalse(client.get(path + query).json()["credited"])
            self.assertEqual(len(client.get("/free/rewards").json()), 1)
            self.assertGreater(client.get("/free/status").json()["seconds_remaining"], 3500)


class FreeRemnawaveTests(unittest.TestCase):
    def test_creates_isolated_user_and_rejects_expired_or_wrong_squad(self):
        import json
        import os
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from unittest.mock import patch

        import httpx

        from app.services import free_remnawave

        expires = int(time.time()) + 3600
        squad = "aa88cf1e-61a6-47ed-b9de-46c06e0bd134"
        config = {
            "FREE_REMNAWAVE_API_URL": "https://staging.example.invalid",
            "FREE_REMNAWAVE_API_TOKEN": "test",
            "FREE_REMNAWAVE_SQUAD_UUID": squad,
        }
        expected = "https://sub.example.invalid/free"
        calls = []
        wrong_squad = False
        old_expiry = False

        def handle(request):
            calls.append((request.method, request.url.path))
            if request.method == "GET":
                return httpx.Response(404)
            payload = json.loads(request.content)
            if request.method == "PATCH":
                self.assertEqual(payload["id"], 92)
                self.assertNotIn("uuid", payload)
            else:
                self.assertEqual(payload["username"], "FREE_USERS_123")
            self.assertEqual(payload["hwidDeviceLimit"], 1)
            self.assertEqual(payload["activeInternalSquads"], [squad])
            return httpx.Response(200, json={"response": {
                "username": "FREE_USERS_123",
                "id": 92,
                "expireAt": datetime.fromtimestamp(expires - (60 if old_expiry and request.method == "POST" else 0), tz=timezone.utc).isoformat(),
                "activeInternalSquads": [{
                    "uuid": free_remnawave.DEFAULT_SQUAD_UUID if wrong_squad else squad
                }],
                "subscriptionUrl": expected,
            }})

        original_client = httpx.Client
        with (
            patch.dict(os.environ, config),
            patch.object(free_remnawave.httpx, "Client",
                         side_effect=lambda **kwargs: original_client(
                             transport=httpx.MockTransport(handle), **kwargs)),
        ):
            repo = SimpleNamespace(expiry=lambda _: expires)
            self.assertEqual(free_remnawave.subscription_link(repo, 123), expected)
            self.assertEqual(len(calls), 2)
            wrong_squad = True
            with self.assertRaises(free_remnawave.FreeProvisioningUnavailable):
                free_remnawave.subscription_link(repo, 123)
            repo.expiry = lambda _: int(time.time()) - 1
            with self.assertRaises(free_remnawave.FreeAccessExpired):
                free_remnawave.subscription_link(repo, 123)
            self.assertEqual(len(calls), 4)
            wrong_squad = False
            old_expiry = True
            repo.expiry = lambda _: expires
            self.assertEqual(free_remnawave.subscription_link(repo, 123), expected)
            self.assertEqual(calls[-1], ("PATCH", "/api/users"))
