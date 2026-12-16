"""Environment settings and tenant-registry validation."""

from __future__ import annotations

import json

import pytest

from skills_mcp.config import Tenant, canonical_repo_identity, load_settings, load_tenants, parse_tenants
from skills_mcp.gitstore import GitStore


def _entry(client_id="kagent-maker", **overrides):
    base = {
        "client_id": client_id,
        "repo_url": "https://github.com/mirceanton/maker-skills.git",
        "token_file": "/var/run/secrets/skills/kagent-maker/token",
    }
    base.update(overrides)
    return base


def test_parse_tenants_valid_and_ref_default():
    tenants = parse_tenants([_entry()])
    assert tenants == [
        Tenant(
            client_id="kagent-maker",
            repo_url="https://github.com/mirceanton/maker-skills.git",
            token_file="/var/run/secrets/skills/kagent-maker/token",
            ref="main",
        )
    ]


def test_parse_tenants_explicit_ref():
    assert parse_tenants([_entry(ref="trunk")])[0].ref == "trunk"


@pytest.mark.parametrize(
    "raw",
    [
        [],
        {},
        "not a list",
        [_entry(), _entry()],  # duplicate client_id
        [_entry(repo_url="http://github.com/x/y.git")],  # not https
        [_entry(repo_url="git@github.com:x/y.git")],
        [_entry(token_file="relative/token")],  # not absolute
        [_entry(client_id="")],
        [_entry(ref="")],
        ["not an object"],
    ],
)
def test_parse_tenants_invalid(raw):
    with pytest.raises(ValueError):
        parse_tenants(raw)


def test_load_tenants_inline(monkeypatch):
    monkeypatch.delenv("SKILLS_TENANTS_FILE", raising=False)
    monkeypatch.setenv("SKILLS_TENANTS_JSON", json.dumps([_entry()]))
    assert load_tenants()[0].client_id == "kagent-maker"


def test_load_tenants_file_wins(monkeypatch, tmp_path):
    file = tmp_path / "tenants.json"
    file.write_text(json.dumps([_entry(client_id="from-file")]), encoding="utf-8")
    monkeypatch.setenv("SKILLS_TENANTS_FILE", str(file))
    monkeypatch.setenv("SKILLS_TENANTS_JSON", json.dumps([_entry(client_id="from-inline")]))
    assert load_tenants()[0].client_id == "from-file"


def test_load_tenants_missing_raises(monkeypatch):
    monkeypatch.delenv("SKILLS_TENANTS_FILE", raising=False)
    monkeypatch.delenv("SKILLS_TENANTS_JSON", raising=False)
    with pytest.raises(ValueError):
        load_tenants()


def test_load_tenants_bad_json(monkeypatch):
    monkeypatch.delenv("SKILLS_TENANTS_FILE", raising=False)
    monkeypatch.setenv("SKILLS_TENANTS_JSON", "{not json")
    with pytest.raises(ValueError):
        load_tenants()


def test_load_tenants_unreadable_file(monkeypatch, tmp_path):
    monkeypatch.setenv("SKILLS_TENANTS_FILE", str(tmp_path / "missing.json"))
    with pytest.raises(ValueError):
        load_tenants()


def test_load_settings_defaults(monkeypatch):
    for key in ("HOST", "PORT", "LOG_LEVEL", "SKILLS_WORKDIR", "SKILLS_OIDC_ISSUER", "SKILLS_OIDC_AUDIENCE"):
        monkeypatch.delenv(key, raising=False)
    settings = load_settings()
    assert settings.host == "0.0.0.0"
    assert settings.port == 8080
    assert settings.workdir == "/data/skills"
    assert settings.audience == "agentgateway"
    assert settings.issuer.endswith("/realms/Homelab")


@pytest.mark.parametrize("port", ["notanint", "0", "70000"])
def test_load_settings_bad_port(monkeypatch, port):
    monkeypatch.setenv("PORT", port)
    with pytest.raises(ValueError):
        load_settings()


@pytest.mark.parametrize(
    "client_id",
    ["../evil", "a/b", "Upper", "-lead", "", "a b", "a\n", ".hidden", "a" * 65, "x/../y", "a\\b", "émile"],
)
def test_parse_tenants_unsafe_client_id(client_id):
    with pytest.raises(ValueError):
        parse_tenants([_entry(client_id=client_id)])


@pytest.mark.parametrize(
    ("url_a", "url_b"),
    [
        ("https://github.com/x/y.git", "https://github.com/x/y"),
        ("https://github.com/x/y", "https://github.com/x/y/"),
        ("https://github.com/x/y.git", "https://GitHub.com/x/y.git"),
        ("https://github.com/x/y.git", "https://github.com:443/x/y.git"),
        ("https://github.com/x/y.git/", "https://github.com/x/y"),
    ],
)
def test_parse_tenants_duplicate_canonical_repo(url_a, url_b):
    with pytest.raises(ValueError):
        parse_tenants(
            [_entry(client_id="agent-a", repo_url=url_a), _entry(client_id="agent-b", repo_url=url_b)]
        )


def test_parse_tenants_distinct_repos_ok():
    tenants = parse_tenants(
        [
            _entry(client_id="agent-a", repo_url="https://github.com/x/a.git"),
            _entry(client_id="agent-b", repo_url="https://github.com/x/b.git"),
        ]
    )
    assert len(tenants) == 2


@pytest.mark.parametrize(
    "repo_url",
    [
        "https://user:pass@github.com/x/y.git",
        "https://user@github.com/x/y.git",
        "https://github.com/x/y.git?ref=main",
        "https://github.com/x/y.git#frag",
        "http://github.com/x/y.git",
        "file:///tmp/repo.git",
        "git@github.com:x/y.git",
        "https://github.com",
        "https://github.com:99999/x/y.git",
    ],
)
def test_parse_tenants_bad_repo_url(repo_url):
    with pytest.raises(ValueError):
        parse_tenants([_entry(repo_url=repo_url)])


def test_canonical_repo_identity_normalizes():
    assert canonical_repo_identity("https://GitHub.com:443/x/y.git/") == "github.com/x/y"
    assert canonical_repo_identity("https://github.com/x/y") == "github.com/x/y"
    assert canonical_repo_identity("https://github.com:8443/x/y.git") == "github.com:8443/x/y"


@pytest.mark.parametrize("ref", ["../x", "-x", "a b", "x.lock", "a//b", "x~y", "x^y", "x\\y", "/lead"])
def test_parse_tenants_bad_ref(ref):
    with pytest.raises(ValueError):
        parse_tenants([_entry(ref=ref)])


def test_gitstore_rejects_escaping_clone_path(settings):
    tenant = Tenant("../escape", "https://github.com/x/y.git", "/run/secrets/token")
    with pytest.raises(ValueError):
        GitStore(settings, [tenant])


def test_gitstore_rejects_duplicate_clone_path(settings, make_bare, make_tenant):
    tenant = make_tenant("kagent-maker", make_bare())
    with pytest.raises(ValueError):
        GitStore(settings, [tenant, tenant])
