import base64
import binascii
import re
import time
from urllib.parse import parse_qsl

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec


KEYS_URL = "https://www.gstatic.com/admob/reward/verifier-keys.json"


class InvalidAdMobCallback(Exception):
    pass


class AdMobKeysUnavailable(Exception):
    pass


class AdMobVerifier:
    def __init__(self):
        self.keys = {}
        self.loaded_at = None

    async def _get_key(self, key_id):
        now = time.monotonic()
        if self.loaded_at is None or (
            now - self.loaded_at >= 3600 or
            (key_id not in self.keys and now - self.loaded_at >= 60)
        ):
            try:
                async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
                    response = await client.get(KEYS_URL)
                    response.raise_for_status()
                keys = {}
                for entry in response.json()["keys"]:
                    key = serialization.load_pem_public_key(entry["pem"].encode("ascii"))
                    if isinstance(key, ec.EllipticCurvePublicKey):
                        keys[str(entry["keyId"])] = key
                if not keys:
                    raise ValueError("Empty AdMob keyset")
            except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
                raise AdMobKeysUnavailable() from exc
            self.keys = keys
            self.loaded_at = time.monotonic()
        if key_id not in self.keys:
            raise InvalidAdMobCallback()
        return self.keys[key_id]

    async def verify(self, raw_query):
        if len(raw_query) > 8192:
            raise InvalidAdMobCallback()
        match = re.fullmatch(
            rb"(.+)&signature=([A-Za-z0-9_-]+={0,2})&key_id=([0-9]{1,20})",
            raw_query,
        )
        if not match:
            raise InvalidAdMobCallback()
        signed, signature, key_id = match.groups()
        try:
            pairs = parse_qsl(
                signed.decode("ascii"), keep_blank_values=True,
                strict_parsing=True, errors="strict", max_num_fields=20,
            )
            values = dict(pairs)
            if len(values) != len(pairs) or {"signature", "key_id"} & values.keys():
                raise InvalidAdMobCallback()
            binary_signature = base64.b64decode(
                signature + b"=" * (-len(signature) % 4), altchars=b"-_", validate=True,
            )
            key = await self._get_key(key_id.decode("ascii"))
            key.verify(binary_signature, signed, ec.ECDSA(hashes.SHA256()))
            return values
        except (ValueError, UnicodeError, binascii.Error, InvalidSignature) as exc:
            raise InvalidAdMobCallback() from exc


admob_verifier = AdMobVerifier()
