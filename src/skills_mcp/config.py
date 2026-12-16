"""Environment-based configuration and tenant registry loading."""

from __future__ import annotations

import json
import os
import re
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ISSUER = "https://auth.home.mirceanton.com/realms/Homelab"
DEFAULT_AUDIENCE = "agentgateway"
DEFAULT_WORKDIR = "/data/skills"
# In a source checkout the seed lives at <repo>/seed; the container overrides this
# with SKILLS_SEED_DIR=/app/seed because the wheel does not ship the seed tree.
DEFAULT_SEED_DIR = str(Path(__file__).resolve().parents[2] / "seed")

# client_id becomes a single path component under SKILLS_WORKDIR: same rule as skill names.
CLIENT_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_REF_FORBIDDEN = set(" ~^:?*[\\\x00")


@dataclass(frozen=True)
class Settings:
    host: str = "0.0.0.0"
    port: int = 8080
    log_level: str = "INFO"
    workdir: str = DEFAULT_WORKDIR
    issuer: str = DEFAULT_ISSUER
    audience: str = DEFAULT_AUDIENCE
    seed_dir: str = DEFAULT_SEED_DIR


@dataclass(frozen=True)
class Tenant:
    client_id: str
    repo_url: str
    token_file: str
    ref: str = "main"


def load_settings() -> Settings:
    """Load server settings from the environment, validating numeric fields."""
    try:
        port = int(os.environ.get("PORT", "8080"))
    except ValueError:
        raise ValueError("PORT must be an integer.") from None
    if not 1 <= port <= 65535:
        raise ValueError("PORT must be between 1 and 65535.")
    return Settings(
        host=os.environ.get("HOST", "0.0.0.0"),
        port=port,
        log_level=os.environ.get("LOG_LEVEL", "INFO"),
        workdir=os.environ.get("SKILLS_WORKDIR", DEFAULT_WORKDIR),
        issuer=os.environ.get("SKILLS_OIDC_ISSUER", DEFAULT_ISSUER),
        audience=os.environ.get("SKILLS_OIDC_AUDIENCE", DEFAULT_AUDIENCE),
        seed_dir=os.environ.get("SKILLS_SEED_DIR", DEFAULT_SEED_DIR),
    )


def canonical_repo_identity(repo_url: str) -> str:
    """Normalize an https repo URL to host+path so aliases of one repository collide.

    Lowercases the host, drops a default port, strips a trailing '.git' and '/', and
    rejects embedded credentials, query strings and fragments.
    """
    parsed = urllib.parse.urlsplit(repo_url)
    if parsed.scheme != "https":
        raise ValueError("repo_url must use the https scheme.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("repo_url must not embed credentials; supply the token via token_file.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("repo_url must name a host.")
    if parsed.query or parsed.fragment:
        raise ValueError("repo_url must not carry a query string or fragment.")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("repo_url has an invalid port.") from None
    path = parsed.path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not path.strip("/"):
        raise ValueError("repo_url must name a repository path.")
    netloc = host if port in (None, 443) else f"{host}:{port}"
    return f"{netloc}{path}"


def _valid_ref(ref: str) -> bool:
    """Reject refs that are not safe git branch names (path-like, option-like, control chars)."""
    if not ref or ref.startswith(("/", "-")) or ref.endswith(("/", ".lock")):
        return False
    if ".." in ref or "@{" in ref or "//" in ref:
        return False
    return not any(c in _REF_FORBIDDEN for c in ref)


def parse_tenants(raw: object) -> list[Tenant]:
    """Validate a decoded tenant registry and return immutable Tenant records."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("Tenant registry must be a non-empty JSON list.")
    tenants: list[Tenant] = []
    seen_ids: set[str] = set()
    seen_repos: dict[str, str] = {}
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"Tenant at index {index} must be a JSON object.")
        client_id = entry.get("client_id")
        repo_url = entry.get("repo_url")
        token_file = entry.get("token_file")
        ref = entry.get("ref", "main")
        if not isinstance(client_id, str) or not CLIENT_ID_RE.fullmatch(client_id):
            raise ValueError(
                f"Tenant at index {index} client_id must match [a-z0-9][a-z0-9-]{{0,63}} "
                "(a safe single path component)."
            )
        if client_id in seen_ids:
            raise ValueError(f"Duplicate client_id {client_id!r} in tenant registry.")
        if not isinstance(repo_url, str):
            raise ValueError(f"Tenant {client_id!r} repo_url must be an https URL string.")
        try:
            identity = canonical_repo_identity(repo_url)
        except ValueError as exc:
            raise ValueError(f"Tenant {client_id!r} repo_url is invalid: {exc}") from None
        if identity in seen_repos:
            raise ValueError(
                f"Tenants {seen_repos[identity]!r} and {client_id!r} point at the same repository "
                f"({identity}); each tenant needs its own repository."
            )
        if not isinstance(token_file, str) or not os.path.isabs(token_file) or "\x00" in token_file:
            raise ValueError(f"Tenant {client_id!r} token_file must be an absolute path.")
        if not isinstance(ref, str) or not _valid_ref(ref):
            raise ValueError(f"Tenant {client_id!r} ref must be a valid git branch name.")
        seen_ids.add(client_id)
        seen_repos[identity] = client_id
        tenants.append(Tenant(client_id=client_id, repo_url=repo_url, token_file=token_file, ref=ref))
    return tenants


def load_tenants() -> list[Tenant]:
    """Load the tenant registry from SKILLS_TENANTS_FILE (preferred) or SKILLS_TENANTS_JSON."""
    file_path = os.environ.get("SKILLS_TENANTS_FILE")
    inline = os.environ.get("SKILLS_TENANTS_JSON")
    if file_path:
        try:
            text = Path(file_path).read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"Cannot read SKILLS_TENANTS_FILE {file_path!r}: {exc}") from None
    elif inline:
        text = inline
    else:
        raise ValueError("Set SKILLS_TENANTS_FILE or SKILLS_TENANTS_JSON to configure tenants.")
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Tenant registry is not valid JSON: {exc}") from None
    return parse_tenants(raw)
