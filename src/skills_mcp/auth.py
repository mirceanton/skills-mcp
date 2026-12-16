"""JWT verification and tenant resolution from the forwarded Authorization header.

AgentGateway validates the caller's Keycloak JWT and forwards the Authorization
header (backend.auth.passthrough). Every tool call re-verifies the token here and
maps its ``azp`` (authorized party / client_id) claim to a configured tenant.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

import jwt
from jwt import PyJWKClient
from mcp.server.mcpserver.exceptions import ToolError

from .config import Tenant


class Verifier(Protocol):
    """Anything that can verify a bearer token and return its claims."""

    def verify(self, token: str) -> dict: ...


class TokenVerifier:
    """Production verifier: RS256 against the Keycloak realm JWKS, checking aud/iss."""

    def __init__(self, issuer: str, audience: str):
        self._issuer = issuer
        self._audience = audience
        self._jwks = PyJWKClient(f"{issuer}/protocol/openid-connect/certs", cache_keys=True)

    def verify(self, token: str) -> dict:
        signing_key = self._jwks.get_signing_key_from_jwt(token)
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=self._audience,
            issuer=self._issuer,
        )


def _bearer_token(headers: Mapping[str, str] | None) -> str:
    if not headers:
        raise ToolError("Missing Authorization header; a Bearer token is required.")
    value = next((v for k, v in headers.items() if k.lower() == "authorization"), None)
    if not value:
        raise ToolError("Missing Authorization header; a Bearer token is required.")
    parts = value.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise ToolError("Authorization header must be of the form 'Bearer <token>'.")
    return parts[1]


def resolve_tenant(
    headers: Mapping[str, str] | None, verifier: Verifier, tenants: Mapping[str, Tenant]
) -> Tenant:
    """Verify the forwarded token and resolve its azp claim to a configured tenant."""
    token = _bearer_token(headers)
    try:
        claims = verifier.verify(token)
    except Exception as exc:
        raise ToolError(f"Bearer token verification failed: {exc}") from None
    azp = claims.get("azp")
    if not isinstance(azp, str) or not azp:
        raise ToolError("Token is missing the 'azp' claim; cannot resolve a skills tenant.")
    tenant = tenants.get(azp)
    if tenant is None:
        raise ToolError("No skills repository is configured for this caller.")
    return tenant
