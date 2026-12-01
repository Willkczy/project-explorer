import copy
import re
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx2 as httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from project_explorer.bridge.app import create_app
from project_explorer.bridge.auth import OAuthConfig, OwnerTokenVerifier


class ProjectAuthTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.config = OAuthConfig(
            "https://mcp.example/mcp",
            "https://issuer.example/",
            "https://issuer.example/.well-known/jwks.json",
            ("owner-id",),
        )
        public = self.private.public_key()
        keys = SimpleNamespace(get_signing_key_from_jwt=lambda _token: SimpleNamespace(key=public))
        self.verifier = OwnerTokenVerifier(self.config, keys)
        now = int(time.time())
        self.claims = {
            "iss": self.config.issuer,
            "aud": self.config.public_url,
            "sub": "owner-id",
            "iat": now,
            "exp": now + 300,
            "scope": "project:read",
            "azp": "test-chatgpt-client",
        }

    async def test_valid_owner_token_is_accepted(self):
        token = jwt.encode(self.claims, self.private, algorithm="RS256")
        access = await self.verifier.verify_token(token)
        self.assertIsNotNone(access)
        self.assertEqual(access.subject, "owner-id")
        self.assertEqual(access.resource, self.config.public_url)
        self.assertIn("project:read", access.scopes)

    async def test_removed_signing_key_is_rejected_after_jwks_refresh(self):
        verifier = OwnerTokenVerifier(self.config)
        old = jwt.algorithms.RSAAlgorithm.to_jwk(self.private.public_key(), as_dict=True)
        old.update(kid="old", use="sig", alg="RS256")
        rotated = jwt.algorithms.RSAAlgorithm.to_jwk(self.other.public_key(), as_dict=True)
        rotated.update(kid="rotated", use="sig", alg="RS256")
        token = jwt.encode(self.claims, self.private, algorithm="RS256", headers={"kid": "old"})
        # Model a fresh JWKS response after its normal cache has expired.
        with patch.object(verifier.keys, "fetch_data", return_value={"keys": [old]}) as fetch:
            self.assertIsNotNone(await verifier.verify_token(token))
            verifier.keys.jwk_set_cache.put(None)
            fetch.return_value = {"keys": [rotated]}
            self.assertIsNone(await verifier.verify_token(token))

    async def test_wrong_owner_audience_issuer_scope_and_time_are_denied(self):
        for change in (
            {"sub": "another-user"},
            {"aud": "https://other.example/mcp"},
            {"iss": "https://other.example/"},
            {"scope": "openid"},
            {"exp": int(time.time()) - 5},
            {"nbf": int(time.time()) + 3600},
            {"azp": ""},
        ):
            claims = copy.deepcopy(self.claims)
            claims.update(change)
            with self.subTest(change=change):
                self.assertIsNone(await self.verifier.verify_token(jwt.encode(claims, self.private, algorithm="RS256")))

    async def test_bad_signature_algorithm_and_missing_claim_are_denied(self):
        missing = dict(self.claims)
        del missing["exp"]
        tokens = [
            jwt.encode(self.claims, self.other, algorithm="RS256"),
            jwt.encode(self.claims, "synthetic-test-key-longer-than-thirty-two-bytes", algorithm="HS256"),
            jwt.encode(missing, self.private, algorithm="RS256"),
            "malformed",
            "",
        ]
        for token in tokens:
            with self.subTest(kind=token[:12]):
                self.assertIsNone(await self.verifier.verify_token(token))

    async def test_unauthenticated_http_is_denied_before_tools_and_advertises_oauth(self):
        app = create_app(
            Path("/unused-test-root"),
            synthetic=False,
            name="protected-test",
            auth=self.config.settings(),
            token_verifier=self.verifier,
            backend=(["never-started"], {}),
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://mcp.example") as client:
            response = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            self.assertEqual(response.status_code, 401)
            match = re.search(r'resource_metadata="([^"]+)"', response.headers["www-authenticate"])
            self.assertIsNotNone(match)
            metadata = (await client.get(match.group(1))).json()
            self.assertEqual(metadata["resource"], self.config.public_url)
            self.assertEqual(metadata["authorization_servers"], [self.config.issuer])
            self.assertIn("project:read", metadata["scopes_supported"])
            for header in (
                "Bearer malformed",
                "Bearer " + jwt.encode({**self.claims, "sub": "other"}, self.private, algorithm="RS256"),
            ):
                denied = await client.post(
                    "/mcp", headers={"Authorization": header}, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
                )
                self.assertEqual(denied.status_code, 401)

    def test_private_mode_cannot_be_started_anonymously(self):
        with self.assertRaisesRegex(RuntimeError, "requires OAuth"):
            create_app(synthetic=False, backend=(["unused"], {}))

    def test_incomplete_profile_is_rejected(self):
        for value in (
            {},
            {"public_url": "http://mcp.example/mcp"},
            {
                "public_url": self.config.public_url,
                "oauth": {"issuer": self.config.issuer, "jwks_url": self.config.jwks_url, "allowed_subjects": []},
            },
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                OAuthConfig.from_profile(value)


if __name__ == "__main__":
    unittest.main()
