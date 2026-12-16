"""Environment-based configuration and tenant registry loading."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ISSUER = "https://auth.home.mirceanton.com/realms/Homelab"
DEFAULT_AUDIENCE = "agentgateway"
DEFAULT_WORKDIR = "/data/skills"
# In a source checkout the seed lives at <repo>/seed; the container overrides this
# with SKILLS_SEED_DIR=/app/seed because the wheel does not ship the seed tree.
DEFAULT_SEED_DIR = str(Path(__file__).resolve().parents[2] / "seed")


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


def parse_tenants(raw: object) -> list[Tenant]:
    """Validate a decoded tenant registry and return immutable Tenant records."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("Tenant registry must be a non-empty JSON list.")
    tenants: list[Tenant] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"Tenant at index {index} must be a JSON object.")
        client_id = entry.get("client_id")
        repo_url = entry.get("repo_url")
        token_file = entry.get("token_file")
        ref = entry.get("ref", "main")
        if not isinstance(client_id, str) or not client_id:
            raise ValueError(f"Tenant at index {index} needs a non-empty string client_id.")
        if client_id in seen:
            raise ValueError(f"Duplicate client_id {client_id!r} in tenant registry.")
        if not isinstance(repo_url, str) or not repo_url.startswith("https://"):
            raise ValueError(f"Tenant {client_id!r} repo_url must be an https:// URL.")
        if not isinstance(token_file, str) or not os.path.isabs(token_file):
            raise ValueError(f"Tenant {client_id!r} token_file must be an absolute path.")
        if not isinstance(ref, str) or not ref:
            raise ValueError(f"Tenant {client_id!r} ref must be a non-empty string.")
        seen.add(client_id)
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
