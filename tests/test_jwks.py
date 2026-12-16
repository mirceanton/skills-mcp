"""Production TokenVerifier against a controlled local JWKS endpoint.

Everything is offline: a ThreadingHTTPServer on 127.0.0.1 serves the JWK set, and
tokens are minted with locally generated RSA keys. Covers algorithm pinning, required
claims, unknown keys, key retirement within the bounded cache TTL, JWKS outage
fail-closed behaviour, generic caller-facing errors, and event-loop freedom.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import jwt
import pytest
from conftest import AUDIENCE
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from mcp.server.mcpserver.exceptions import ToolError

from skills_mcp.auth import TokenVerifier, resolve_tenant
from skills_mcp.config import Tenant

GENERIC = "Bearer token verification failed."
JWKS_PATH = "/realms/Test/protocol/openid-connect/certs"


def _jwk(public_key, kid: str) -> dict:
    data = RSAAlgorithm.to_jwk(public_key, as_dict=True)
    data.update({"kid": kid, "use": "sig", "alg": "RS256"})
    return data


@pytest.fixture(scope="module")
def jwks_keys():
    keys = {}
    for kid in ("key-a", "key-b"):
        keys[kid] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return keys


@pytest.fixture
def jwks_server(jwks_keys):
    state = {"keys": [_jwk(jwks_keys["key-a"].public_key(), "key-a")], "status": 200, "delay": 0.0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if state["delay"]:
                time.sleep(state["delay"])
            if self.path != JWKS_PATH or state["status"] != 200:
                self.send_response(state["status"] if state["status"] != 200 else 404)
                self.end_headers()
                return
            body = json.dumps({"keys": state["keys"]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    issuer = f"http://127.0.0.1:{server.server_address[1]}/realms/Test"
    yield SimpleNamespace(issuer=issuer, state=state)
    server.shutdown()
    server.server_close()


@pytest.fixture
def prod_verifier(jwks_server):
    # Short lifespan so key retirement is observable without waiting the production TTL.
    return TokenVerifier(jwks_server.issuer, AUDIENCE, jwks_lifespan=0.2, jwks_timeout=2.0)


def _mint(keys, kid, issuer, drop=(), **claims):
    payload = {"azp": "kagent-maker", "aud": AUDIENCE, "iss": issuer, "exp": int(time.time()) + 3600}
    payload.update(claims)
    for key in drop:
        payload.pop(key, None)
    return jwt.encode(payload, keys[kid], algorithm="RS256", headers={"kid": kid})


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _tenants():
    return {"kagent-maker": Tenant("kagent-maker", "https://github.com/x/maker.git", "/run/secrets/maker")}


async def test_valid_token_resolves_tenant(prod_verifier, jwks_server, jwks_keys):
    token = _mint(jwks_keys, "key-a", jwks_server.issuer)
    tenant = await resolve_tenant(_headers(token), prod_verifier, _tenants())
    assert tenant.client_id == "kagent-maker"


async def test_wrong_algorithm_rejected(prod_verifier, jwks_server, jwks_keys):
    # Classic alg-confusion: HS256 token "signed" with the RSA public key as HMAC secret.
    # Built by hand because PyJWT refuses to mint HS256 with an asymmetric key.
    pub_pem = (
        jwks_keys["key-a"]
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )

    def b64url(data: bytes) -> bytes:
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    header = b64url(json.dumps({"alg": "HS256", "typ": "JWT", "kid": "key-a"}).encode())
    payload = b64url(
        json.dumps(
            {
                "azp": "kagent-maker",
                "aud": AUDIENCE,
                "iss": jwks_server.issuer,
                "exp": int(time.time()) + 3600,
            }
        ).encode()
    )
    signing_input = header + b"." + payload
    signature = b64url(hmac.new(pub_pem, signing_input, hashlib.sha256).digest())
    forged = (signing_input + b"." + signature).decode()
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(forged), prod_verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_missing_exp_rejected(prod_verifier, jwks_server, jwks_keys):
    token = _mint(jwks_keys, "key-a", jwks_server.issuer, drop=("exp",))
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(token), prod_verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_missing_azp_rejected(prod_verifier, jwks_server, jwks_keys):
    token = _mint(jwks_keys, "key-a", jwks_server.issuer, drop=("azp",))
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(token), prod_verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_unknown_kid_rejected(prod_verifier, jwks_server, jwks_keys):
    token = _mint(jwks_keys, "key-a", jwks_server.issuer)
    forged = jwt.encode(
        jwt.decode(token, options={"verify_signature": False}),
        jwks_keys["key-a"],
        algorithm="RS256",
        headers={"kid": "ghost-key"},
    )
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(forged), prod_verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_bad_signature_rejected(prod_verifier, jwks_server, jwks_keys):
    # Signed by key-b but claiming key-a's kid.
    token = jwt.encode(
        {"azp": "kagent-maker", "aud": AUDIENCE, "iss": jwks_server.issuer, "exp": int(time.time()) + 3600},
        jwks_keys["key-b"],
        algorithm="RS256",
        headers={"kid": "key-a"},
    )
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(token), prod_verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_key_retirement_bounded_by_cache_ttl(prod_verifier, jwks_server, jwks_keys):
    token_a = _mint(jwks_keys, "key-a", jwks_server.issuer)
    assert (await resolve_tenant(_headers(token_a), prod_verifier, _tenants())).client_id == "kagent-maker"

    # Retire key-a server-side. Within the bounded TTL the cached set still trusts it.
    jwks_server.state["keys"] = [_jwk(jwks_keys["key-b"].public_key(), "key-b")]
    assert (await resolve_tenant(_headers(token_a), prod_verifier, _tenants())).client_id == "kagent-maker"

    # After the TTL the refreshed set no longer contains key-a: fail closed.
    await asyncio.sleep(0.3)
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(token_a), prod_verifier, _tenants())
    assert str(exc.value) == GENERIC

    # The replacement key verifies once the set is refreshed.
    token_b = _mint(jwks_keys, "key-b", jwks_server.issuer)
    assert (await resolve_tenant(_headers(token_b), prod_verifier, _tenants())).client_id == "kagent-maker"


async def test_jwks_outage_fails_closed(jwks_server, jwks_keys):
    jwks_server.state["status"] = 500
    verifier = TokenVerifier(jwks_server.issuer, AUDIENCE, jwks_lifespan=0.2, jwks_timeout=2.0)
    token = _mint(jwks_keys, "key-a", jwks_server.issuer)
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(token), verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_jwks_connection_refused_fails_closed(jwks_keys):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
    issuer = f"http://127.0.0.1:{dead_port}/realms/Test"
    verifier = TokenVerifier(issuer, AUDIENCE, jwks_lifespan=0.2, jwks_timeout=2.0)
    token = _mint(jwks_keys, "key-a", issuer)
    with pytest.raises(ToolError) as exc:
        await resolve_tenant(_headers(token), verifier, _tenants())
    assert str(exc.value) == GENERIC


async def test_parallel_verifications(prod_verifier, jwks_server, jwks_keys):
    token = _mint(jwks_keys, "key-a", jwks_server.issuer)
    results = await asyncio.gather(
        *(resolve_tenant(_headers(token), prod_verifier, _tenants()) for _ in range(12))
    )
    assert all(t.client_id == "kagent-maker" for t in results)


async def test_event_loop_not_blocked_during_slow_jwks_fetch(jwks_server, jwks_keys):
    jwks_server.state["delay"] = 0.5
    verifier = TokenVerifier(jwks_server.issuer, AUDIENCE, jwks_lifespan=0.2, jwks_timeout=5.0)
    token = _mint(jwks_keys, "key-a", jwks_server.issuer)

    beats = {"n": 0}

    async def heartbeat():
        while True:
            beats["n"] += 1
            await asyncio.sleep(0.01)

    hb = asyncio.create_task(heartbeat())
    try:
        tenant = await asyncio.wait_for(resolve_tenant(_headers(token), verifier, _tenants()), timeout=10)
    finally:
        hb.cancel()
    assert tenant.client_id == "kagent-maker"
    # The loop kept ticking while the JWKS fetch ran in a worker thread.
    assert beats["n"] >= 3
