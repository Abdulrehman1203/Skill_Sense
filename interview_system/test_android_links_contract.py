import base64
import hashlib
import re
import os
from datetime import datetime, timedelta, timezone
from unittest import skipUnless
from uuid import uuid4

import jwt
import redis
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import SimpleTestCase, override_settings
from rest_framework.exceptions import AuthenticationFailed

from .authentication import ClerkJWTAuthentication


@override_settings(CLERK_ISSUER="https://clerk.example.test", CLERK_AUTHORIZED_PARTIES=["https://example.test"])
class AndroidBearerTokenTests(SimpleTestCase):
    def test_native_session_and_browser_authorized_party(self):
        signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_key = jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
        public_key["kid"] = "test-key"
        verifier = ClerkJWTAuthentication()
        claims = {
            "iss": "https://clerk.example.test",
            "sub": "user_test",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=1),
        }

        def verify(extra_claims, origin=None):
            token = jwt.encode({**claims, **extra_claims}, signing_key, algorithm="RS256", headers={"kid": "test-key"})
            return verifier._verify_token(token, {"keys": [public_key]}, request_origin=origin)

        self.assertEqual(verify({"sid": "sess_test"})["sub"], "user_test")
        self.assertEqual(verify({"azp": "https://example.test"}, "https://example.test")["sub"], "user_test")
        for invalid_claims, origin in (
            ({}, None),
            ({"sid": "sess_"}, None),
            ({"sid": "sess_test", "azp": None}, None),
            ({"sid": "sess_test", "azp": "https://untrusted.test"}, None),
            ({"sid": "sess_test"}, "https://untrusted.test"),
        ):
            with self.subTest(claims=invalid_claims, origin=origin):
                with self.assertRaisesMessage(AuthenticationFailed, "Invalid authorized party."):
                    verify(invalid_claims, origin)
        with self.assertRaisesMessage(AuthenticationFailed, "Session is pending."):
            verify({"sid": "sess_test", "sts": "pending"})


class AndroidLinksContractTests(SimpleTestCase):
    @override_settings(ANDROID_APP_LINKS_SHA256_FINGERPRINTS=(":".join(["AB"] * 32),))
    def test_public_association_has_exact_package_and_certificate(self):
        response = self.client.get("/.well-known/assetlinks.json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [{
            "relation": ["delegate_permission/common.handle_all_urls"],
            "target": {"namespace": "android_app", "package_name": "com.skillsense.skillsense_ai",
                       "sha256_cert_fingerprints": [":".join(["AB"] * 32)]},
        }])

    @override_settings(ANDROID_APP_LINKS_SHA256_FINGERPRINTS=())
    def test_unconfigured_association_is_empty(self):
        self.assertEqual(self.client.get("/.well-known/assetlinks.json").json(), [])

    @override_settings(ANDROID_APP_LINKS_SHA256_FINGERPRINTS=("*",))
    def test_malformed_certificate_fails_closed(self):
        self.assertEqual(self.client.get("/.well-known/assetlinks.json").json(), [])

    def test_callback_is_static_and_only_authorizes_the_fixed_return_script(self):
        response = self.client.get("/oauth/android/callback?rotating_token_nonce=private-test-value")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.client.get("/oauth/android/callback").content)
        self.assertNotIn(b"private-test-value", response.content)
        self.assertIn(b'id="open-app" hidden', response.content)
        self.assertNotIn("Location", response)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        script = re.search(rb"<script>(.*?)</script>", response.content, re.S)[1]
        digest = base64.b64encode(hashlib.sha256(script).digest()).decode("ascii")
        self.assertIn(f"script-src 'sha256-{digest}'", response["Content-Security-Policy"])
        self.assertIn(b"package=com.skillsense.skillsense_ai;end", script)
        self.assertEqual(self.client.post("/oauth/android/callback").status_code, 405)

    @skipUnless(os.getenv("TEST_REDIS_URL"), "requires an isolated test Redis database")
    def test_handoff_binds_to_proof_keeps_first_return_and_supports_retry(self):
        url = os.environ["TEST_REDIS_URL"]
        state = base64.urlsafe_b64encode(uuid4().bytes * 2).decode()
        proof = base64.urlsafe_b64encode(uuid4().bytes * 2).decode()
        wrong = base64.urlsafe_b64encode(uuid4().bytes * 2).decode()
        endpoint = "/oauth/android/handoff"

        def send(action, secret=proof):
            return self.client.post(endpoint, {"action": action, "state": state, "proof": secret},
                                    content_type="application/json").json()

        with override_settings(REDIS_URL=url):
            try:
                self.assertEqual(send("claim"), {})
                self.assertEqual(send("register"), {"accepted": True})
                self.assertEqual(send("register", wrong), {"accepted": False})
                for nonce in ("first-test-nonce", "second-test-nonce"):
                    response = self.client.get("/oauth/android/callback",
                                               {"state": state, "rotating_token_nonce": nonce})
                    self.assertNotIn(nonce.encode(), response.content)
                self.assertEqual(send("claim", wrong), {})
                self.assertEqual(send("clear", wrong), {"accepted": False})
                self.assertEqual(send("claim"), {"nonce": "first-test-nonce"})
                self.assertEqual(send("claim"), {"nonce": "first-test-nonce"})
                self.assertEqual(send("clear"), {"accepted": True})
                self.assertEqual(send("claim"), {})
            finally:
                with redis.Redis.from_url(url) as client:
                    client.delete(f"skillsense:android-oauth:{state}:attempt",
                                  f"skillsense:android-oauth:{state}:return")
