"""JWT verification and tenant resolution from the forwarded Authorization header.

AgentGateway validates the caller's Keycloak JWT and forwards the Authorization
header (backend.auth.passthrough). Every tool call re-verifies the token here and
maps its ``azp`` (authorized party / client_id) claim to a configured tenant.

Verification is synchronous (PyJWKClient may fetch JWKS over HTTP), so it runs in
a worker thread under a concurrency bound: a cold or refreshing JWKS cache never
blocks uvicorn's event loop, /healthz, or other tenants.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Mapping
from typing import Protocol

import jwt
from jwt import PyJWKClient
from mcp.server.mcpserver.exceptions import ToolError

from .config import Tenant

logger = logging.getLogger(__name__)

JWKS_LIFESPAN_SECONDS = 300.0
JWKS_TIMEOUT_SECONDS = 10.0
VERIFY_CONCURRENCY = 4

# One semaphore per running event loop (tests and servers may use several loops).
_verify_semaphores: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _verify_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _verify_semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(VERIFY_CONCURRENCY)
        _verify_semaphores[loop] = semaphore
    return semaphore


class Verifier(Protocol):
    """Anything that can verify a bearer token and return its claims (synchronous)."""

    def verify(self, token: str) -> dict: ...


class TokenVerifier:
    """Production verifier: RS256 against the Keycloak realm JWKS, checking aud/iss/exp/azp.

    The JWK *set* is cached for a bounded lifespan (retired keys stop being trusted
    within that TTL); individual keys are never cached indefinitely, and JWKS fetches
    use a short timeout so an outage fails closed quickly.
    """

    def __init__(
        self,
        issuer: str,
        audience: str,
        *,
        jwks_lifespan: float = JWKS_LIFESPAN_SECONDS,
        jwks_timeout: float = JWKS_TIMEOUT_SECONDS,
    ):
        self._issuer = issuer
        self._audience = audience
        self._jwks = PyJWKClient(
            f"{issuer}/protocol/openid-connect/certs",
            cache_keys=False,
            cache_jwk_set=True,
            lifespan=jwks_lifespan,
            timeout=jwks_timeout,
        )

    def verify(self, token: str) -> dict:
        signing_key = self._jwks.get_signing_key_from_jwt(token)
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=self._audience,
            issuer=self._issuer,
            options={"require": ["exp", "azp"]},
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


async def resolve_tenant(
    headers: Mapping[str, str] | None, verifier: Verifier, tenants: Mapping[str, Tenant]
) -> Tenant:
    """Verify the forwarded token and resolve its azp claim to a configured tenant.

    Callers only ever see a generic verification failure; diagnostics are logged
    server-side.
    """
    token = _bearer_token(headers)
    try:
        async with _verify_semaphore():
            claims = await asyncio.to_thread(verifier.verify, token)
    except Exception as exc:
        logger.warning("Bearer token verification failed: %s", exc)
        raise ToolError("Bearer token verification failed.") from None
    azp = claims.get("azp")
    if not isinstance(azp, str) or not azp:
        raise ToolError("Token is missing the 'azp' claim; cannot resolve a skills tenant.")
    tenant = tenants.get(azp)
    if tenant is None:
        raise ToolError("No skills repository is configured for this caller.")
    return tenant
