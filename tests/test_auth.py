"""JWT verification and tenant resolution: accept valid azp, reject everything else."""

from __future__ import annotations

import time

import jwt
import pytest
from conftest import AUDIENCE, ISSUER
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.server.mcpserver.exceptions import ToolError

from skills_mcp.auth import resolve_tenant
from skills_mcp.config import Tenant

GENERIC = "Bearer token verification failed."


def _tenants():
    return {
        "kagent-maker": Tenant("kagent-maker", "https://github.com/x/maker.git", "/run/secrets/maker"),
        "other-agent": Tenant("other-agent", "https://github.com/x/other.git", "/run/secrets/other"),
    }


def _headers(token: str, key: str = "Authorization") -> dict:
    return {key: f"Bearer {token}"}


async def test_valid_azp_resolves_tenant(verifier, mint):
    tenant = await resolve_tenant(_headers(mint()), verifier, _tenants())
    assert tenant.client_id == "kagent-maker"


async def test_header_name_case_insensitive(verifier, mint):
    tenant = await resolve_tenant(_headers(mint(), key="authorization"), verifier, _tenants())
    assert tenant.client_id == "kagent-maker"


async def test_wrong_audience_rejected(verifier, mint):
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(mint(aud="someone-else")), verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_wrong_issuer_rejected(verifier, mint):
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(mint(iss="https://evil.test/realms/X")), verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_expired_rejected(verifier, mint):
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(mint(exp=int(time.time()) - 10)), verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_missing_exp_rejected(verifier, mint):
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(mint(drop=("exp",))), verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_missing_azp_rejected(verifier, mint):
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(mint(drop=("azp",))), verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_unknown_tenant_rejected_without_enumerating(verifier, mint):
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(mint(azp="not-configured")), verifier, _tenants())
    message = str(exc.value)
    assert "kagent-maker" not in message
    assert "other-agent" not in message


async def test_missing_header_rejected(verifier):
    with pytest.raises(ToolError):
        await resolve_tenant({}, verifier, _tenants())
    with pytest.raises(ToolError):
        await resolve_tenant(None, verifier, _tenants())


async def test_non_bearer_header_rejected(verifier, mint):
    with pytest.raises(ToolError):
        await resolve_tenant({"Authorization": f"Basic {mint()}"}, verifier, _tenants())


async def test_bad_signature_rejected(verifier, mint):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    forged = jwt.encode(
        {"azp": "kagent-maker", "aud": AUDIENCE, "iss": ISSUER, "exp": int(time.time()) + 3600},
        other,
        algorithm="RS256",
    )
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(forged), verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_garbage_token_rejected(verifier):
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers("not-a-jwt"), verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_verification_diagnostics_logged_server_side(verifier, mint, caplog):
    with caplog.at_level("WARNING", logger="skills_mcp.auth"), pytest.raises(ToolError):
        await resolve_tenant(_headers(mint(aud="someone-else")), verifier, _tenants())
    assert any("verification failed" in record.message for record in caplog.records)
