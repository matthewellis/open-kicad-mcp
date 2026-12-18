# SPDX-License-Identifier: Apache-2.0
"""Bearer-token checks for the HTTP transport: this server is an OAuth resource server only."""

from __future__ import annotations

import json
import logging
import urllib.request
from typing import Any
from urllib.parse import urlsplit

import anyio
import jwt
from mcp.server.auth.provider import AccessToken

from .settings import StartupError, is_loopback

logger = logging.getLogger(__name__)
_ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "ES256", "ES384", "EdDSA"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _require_https(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" and not (
        parts.scheme == "http" and is_loopback(parts.hostname or "")
    ):
        raise StartupError("the authorization server must use https")


class JwtVerifier:
    """Validates signature, issuer, audience and expiry against the issuer's published keys."""

    def __init__(self, issuer: str, resource: str) -> None:
        _require_https(issuer)
        self.issuer = issuer
        self.resource = resource
        self._keys: jwt.PyJWKClient | None = None

    def _discover(self) -> jwt.PyJWKClient:
        parts = urlsplit(self.issuer)
        origin, path = f"{parts.scheme}://{parts.netloc}", parts.path.rstrip("/")
        opener = urllib.request.build_opener(_NoRedirect)
        for url in (
            f"{origin}/.well-known/oauth-authorization-server{path}",
            f"{origin}{path}/.well-known/openid-configuration",
        ):
            try:
                with opener.open(url, timeout=10) as response:
                    metadata = json.loads(response.read(1 << 20))
                if metadata.get("issuer") != self.issuer:
                    continue
                _require_https(metadata["jwks_uri"])
                return jwt.PyJWKClient(metadata["jwks_uri"], timeout=10)
            except (OSError, ValueError, KeyError, AttributeError, StartupError):
                continue
        raise jwt.PyJWKClientError("the authorization server metadata is not available")

    def _verify(self, token: str) -> AccessToken:
        if self._keys is None:
            self._keys = self._discover()
        key = self._keys.get_signing_key_from_jwt(token)
        claims: dict[str, Any] = jwt.decode(
            token,
            key.key,
            algorithms=_ALGORITHMS,
            audience=self.resource,
            issuer=self.issuer,
            options={"require": ["exp", "iss", "aud"]},
        )
        return AccessToken(
            token=token,
            client_id=str(claims.get("client_id") or claims.get("azp") or claims.get("sub") or ""),
            scopes=str(claims.get("scope") or "").split(),
            expires_at=int(claims["exp"]),
            resource=self.resource,
            subject=claims.get("sub"),
            claims=claims,
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            return await anyio.to_thread.run_sync(self._verify, token)
        except jwt.PyJWTError as exc:
            logger.info("bearer token refused: %s", type(exc).__name__)
            return None
