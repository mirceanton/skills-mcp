"""Shared fixtures: local RSA keys, a local-key verifier, bare repos and tenants.

Everything runs offline: git against file:// bare repos, JWTs against a locally
generated RSA keypair. No network, no Keycloak, no GitHub.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from skills_mcp.config import Settings, Tenant
from skills_mcp.skills import render_skill_md

ISSUER = "https://issuer.test/realms/Test"
AUDIENCE = "agentgateway"


class LocalVerifier:
    """Verifier that checks RS256 against a local public key (mirrors production checks)."""

    def __init__(self, public_key, issuer: str = ISSUER, audience: str = AUDIENCE):
        self._public = public_key
        self._issuer = issuer
        self._audience = audience

    def verify(self, token: str) -> dict:
        return jwt.decode(
            token,
            self._public,
            algorithms=["RS256"],
            audience=self._audience,
            issuer=self._issuer,
            options={"require": ["exp", "azp"]},
        )


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


@pytest.fixture(scope="session")
def rsa_keypair():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private, private.public_key()


@pytest.fixture
def verifier(rsa_keypair):
    _, public = rsa_keypair
    return LocalVerifier(public)


@pytest.fixture
def mint(rsa_keypair):
    private, _ = rsa_keypair

    def _mint(drop: tuple[str, ...] = (), **claims) -> str:
        payload = {
            "azp": "kagent-maker",
            "aud": AUDIENCE,
            "iss": ISSUER,
            "sub": "test-user",
            "iat": int(time.time()),
            "exp": int(time.time()) + 3600,
        }
        payload.update(claims)
        for key in drop:
            payload.pop(key, None)
        return jwt.encode(payload, private, algorithm="RS256")

    return _mint


@pytest.fixture
def settings(tmp_path):
    return Settings(workdir=str(tmp_path / "work"), seed_dir=str(tmp_path / "seed"))


@pytest.fixture
def make_bare(tmp_path):
    def _make(name: str = "remote") -> Path:
        bare = tmp_path / f"{name}.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
        return bare

    return _make


@pytest.fixture
def make_tenant(tmp_path):
    def _make(client_id: str, bare: Path, ref: str = "main") -> Tenant:
        tokens = tmp_path / "tokens"
        tokens.mkdir(exist_ok=True)
        token = tokens / client_id
        token.write_text(f"token-{client_id}", encoding="utf-8")
        return Tenant(client_id=client_id, repo_url=bare.as_uri(), token_file=str(token), ref=ref)

    return _make


@pytest.fixture
def seed_skill(settings):
    def _write(
        client_id: str, name: str, description: str = "seed description", body: str = "seed body\n"
    ) -> Path:
        directory = Path(settings.seed_dir) / client_id / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "SKILL.md").write_text(render_skill_md(name, description, 1, body), encoding="utf-8")
        return directory

    return _write


@pytest.fixture
def external_commit(tmp_path):
    """Clone the bare repo (or reuse a clone), apply files, commit and push as a human."""

    def _commit(bare: Path, name: str, files: dict[str, str], message: str) -> str:
        clone = tmp_path / f"ext-{name}"
        if not (clone / ".git").exists():
            subprocess.run(["git", "clone", bare.as_uri(), str(clone)], check=True, capture_output=True)
        else:
            _git(clone, "pull", "--rebase")
        for rel, content in files.items():
            path = clone / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content, encoding="utf-8")
        _git(clone, "add", "-A")
        _git(
            clone,
            "-c",
            "user.name=external",
            "-c",
            "user.email=external@example.com",
            "commit",
            "-m",
            message,
        )
        _git(clone, "push")
        return _git(clone, "rev-parse", "HEAD").stdout.strip()

    return _commit
