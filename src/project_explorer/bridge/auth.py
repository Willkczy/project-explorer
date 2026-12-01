"""OAuth resource-server verification for an explicitly authorized owner."""

import asyncio
from dataclasses import dataclass
from urllib.parse import urlsplit

import jwt
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings


def https_url(value, label):
    if not isinstance(value, str):
        raise ValueError(f"{label} must be an HTTPS URL")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"{label} must be an HTTPS URL without credentials, query, or fragment")
    return value


@dataclass(frozen=True)
class OAuthConfig:
    public_url: str
    issuer: str
    jwks_url: str
    allowed_subjects: tuple[str, ...]
    scope: str = "project:read"

    @classmethod
    def from_profile(cls, value):
        public_url = https_url(value.get("public_url"), "public_url")
        if urlsplit(public_url).path != "/mcp":
            raise ValueError("public_url must identify the /mcp endpoint exactly")
        oauth = value.get("oauth")
        if not isinstance(oauth, dict):
            raise ValueError("OAuth configuration is required")
        issuer = https_url(oauth.get("issuer"), "oauth.issuer")
        jwks_url = https_url(oauth.get("jwks_url"), "oauth.jwks_url")
        subjects = oauth.get("allowed_subjects")
        if (
            not isinstance(subjects, list)
            or not subjects
            or not all(isinstance(item, str) and 0 < len(item) <= 512 for item in subjects)
        ):
            raise ValueError("oauth.allowed_subjects must explicitly list the authorized owner")
        return cls(public_url, issuer, jwks_url, tuple(subjects))

    def settings(self):
        return AuthSettings(
            issuer_url=self.issuer,
            resource_server_url=self.public_url,
            required_scopes=[self.scope],
            validate_token_resource=True,
        )


class OwnerTokenVerifier:
    """Pin issuer/JWKS/audience, accept RS256 only, and enforce owner and scope."""

    def __init__(self, config: OAuthConfig, jwks_client=None):
        self.config = config
        self.keys = jwks_client or jwt.PyJWKClient(
            # Keep the bounded JWKS cache, but do not retain removed keys forever.
            config.jwks_url,
            cache_keys=False,
            lifespan=300,
            timeout=5,
            cooldown_duration=30,
        )

    def _verify(self, token):
        if not isinstance(token, str) or not token or len(token) > 16_384:
            return None
        try:
            key = self.keys.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.config.public_url,
                issuer=self.config.issuer,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
            subject = claims["sub"]
            if subject not in self.config.allowed_subjects:
                return None
            scope = claims.get("scope", "")
            if not isinstance(scope, str) or self.config.scope not in scope.split():
                return None
            client = claims.get("azp") or claims.get("client_id")
            if not isinstance(client, str) or not client:
                return None
            return AccessToken(
                token=token,
                client_id=client,
                scopes=scope.split(),
                expires_at=claims["exp"],
                resource=self.config.public_url,
                subject=subject,
                claims=claims,
            )
        except (jwt.PyJWTError, ValueError, TypeError, KeyError, OSError):
            return None

    async def verify_token(self, token):
        # JWKS retrieval must not block the HTTP event loop.
        return await asyncio.to_thread(self._verify, token)
