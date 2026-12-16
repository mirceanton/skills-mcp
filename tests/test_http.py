"""End-to-end HTTP tests: healthz, MCP initialize/tools-list/tools-call, auth refusal.

Mirrors utils-mcp's TestClient approach. The async git store is initialized once via
asyncio.run before the TestClient serves requests in its own event loop.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from skills_mcp.gitstore import GitStore
from skills_mcp.server import create_app
from skills_mcp.skills import render_skill_md

EXPECTED_TOOLS = {
    "list_skills",
    "get_skill",
    "read_skill_resource",
    "write_skill",
    "write_skill_resource",
    "delete_skill",
    "list_skill_versions",
    "get_skill_version",
    "diff_skill",
}


@pytest.fixture
def mcp(settings, make_bare, make_tenant, verifier, mint):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    asyncio.run(store.initialize_all())
    app = create_app(settings, [tenant], verifier=verifier, store=store)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, token=mint(), tenant=tenant, bare=bare, store=store, mint=mint)


def _headers(token: str | None) -> dict:
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _rpc(client, token, method, params=None, rid=1):
    response = client.post(
        "/mcp",
        headers=_headers(token),
        json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}},
    )
    assert response.status_code == 200
    return response.json()


def _call(mcp, name, arguments, token=None, rid=1):
    return _rpc(
        mcp.client,
        token if token is not None else mcp.token,
        "tools/call",
        {"name": name, "arguments": arguments},
        rid,
    )["result"]


def _ok(result):
    assert not result.get("isError"), result
    return result["structuredContent"]


def test_healthz(mcp):
    assert mcp.client.get("/healthz").json() == {"status": "ok"}


def test_initialize_and_tools_list(mcp):
    init = _rpc(
        mcp.client,
        mcp.token,
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
    )
    assert init["result"]["serverInfo"]["name"] == "skills"
    listed = _rpc(mcp.client, mcp.token, "tools/list", rid=2)
    tools = listed["result"]["tools"]
    assert {t["name"] for t in tools} == EXPECTED_TOOLS
    by_name = {t["name"]: t for t in tools}
    assert by_name["get_skill"]["annotations"]["readOnlyHint"] is True
    assert by_name["delete_skill"]["annotations"]["destructiveHint"] is True
    # Every tool publishes a structured output schema.
    assert all("outputSchema" in t for t in tools)


def test_end_to_end_write_get_versions_diff(mcp):
    first = _ok(
        _call(
            mcp,
            "write_skill",
            {"name": "demo", "description": "a demo", "content": "# Demo\nv1", "rationale": "create"},
        )
    )
    assert first["version"] == 1
    c1 = first["commit"]
    assert len(c1) == 40

    got = _ok(_call(mcp, "get_skill", {"name": "demo"}))
    assert got["version"] == 1
    assert "v1" in got["content"]
    assert got["commit"] == c1

    second = _ok(
        _call(
            mcp,
            "write_skill",
            {"name": "demo", "description": "a demo", "content": "# Demo\nv2", "rationale": "update"},
        )
    )
    assert second["version"] == 2
    c2 = second["commit"]
    assert c2 != c1

    versions = _ok(_call(mcp, "list_skill_versions", {"name": "demo"}))
    assert [v["commit"] for v in versions["versions"]][:2] == [c2, c1]
    assert all({"commit", "date", "author", "message"} <= set(v) for v in versions["versions"])

    diff = _ok(_call(mcp, "diff_skill", {"name": "demo", "from_version": c1, "to_version": c2}))
    assert diff["from"] == c1 and diff["to"] == c2
    assert "v1" in diff["diff"] and "v2" in diff["diff"]


def test_write_skill_idempotent_same_content(mcp):
    args = {"name": "demo", "description": "d", "content": "body"}
    first = _ok(_call(mcp, "write_skill", args))
    again = _ok(_call(mcp, "write_skill", args))
    assert first["version"] == again["version"] == 1
    assert first["commit"] == again["commit"]


def test_resources_write_read_and_list(mcp):
    _ok(_call(mcp, "write_skill", {"name": "demo", "description": "d", "content": "body"}))
    wrote = _ok(
        _call(mcp, "write_skill_resource", {"name": "demo", "path": "sub/notes.md", "content": "note text"})
    )
    assert wrote["path"] == "sub/notes.md"
    read = _ok(_call(mcp, "read_skill_resource", {"name": "demo", "path": "sub/notes.md"}))
    assert read["content"] == "note text"
    got = _ok(_call(mcp, "get_skill", {"name": "demo"}))
    assert "sub/notes.md" in got["resources"]
    listed = _ok(_call(mcp, "list_skills", {}))
    assert listed["commit"]
    assert any(s["name"] == "demo" for s in listed["skills"])


def test_resource_requires_existing_skill(mcp):
    result = _call(mcp, "write_skill_resource", {"name": "ghost", "path": "a.md", "content": "x"})
    assert result["isError"]


def test_delete_skill(mcp):
    _ok(_call(mcp, "write_skill", {"name": "demo", "description": "d", "content": "body"}))
    deleted = _ok(_call(mcp, "delete_skill", {"name": "demo", "rationale": "cleanup"}))
    assert deleted["name"] == "demo"
    assert _call(mcp, "get_skill", {"name": "demo"})["isError"]
    listed = _ok(_call(mcp, "list_skills", {}))
    assert all(s["name"] != "demo" for s in listed["skills"])


def test_get_skill_version_short_sha(mcp):
    first = _ok(_call(mcp, "write_skill", {"name": "demo", "description": "d", "content": "v1"}))
    _ok(_call(mcp, "write_skill", {"name": "demo", "description": "d", "content": "v2"}))
    old = _ok(_call(mcp, "get_skill_version", {"name": "demo", "version": first["commit"][:8]}))
    assert old["commit"] == first["commit"]
    assert "v1" in old["content"]


def test_no_token_refused(mcp):
    result = _call(mcp, "list_skills", {}, token="")
    # token="" -> no Authorization header sent
    assert result["isError"]


def test_foreign_token_refused(mcp):
    foreign = mcp.mint(azp="not-configured")
    assert _call(mcp, "list_skills", {}, token=foreign)["isError"]
    wrong_aud = mcp.mint(aud="someone-else")
    assert _call(mcp, "list_skills", {}, token=wrong_aud)["isError"]


def test_validation_error_via_http(mcp):
    result = _call(mcp, "write_skill", {"name": "Bad Name", "description": "d", "content": "x"})
    assert result["isError"]
    assert "name" in result["content"][0]["text"].lower()


def test_two_tenant_isolation_over_http(settings, make_bare, make_tenant, verifier, mint):
    ta = make_tenant("agent-a", make_bare("a"))
    tb = make_tenant("agent-b", make_bare("b"))
    store = GitStore(settings, [ta, tb])
    asyncio.run(store.initialize_all())
    app = create_app(settings, [ta, tb], verifier=verifier, store=store)
    token_a = mint(azp="agent-a")
    token_b = mint(azp="agent-b")
    with TestClient(app) as client:
        ns_a = SimpleNamespace(client=client, token=token_a)
        ns_b = SimpleNamespace(client=client, token=token_b)
        _ok(_call(ns_a, "write_skill", {"name": "private-a", "description": "a", "content": "a"}))
        listed_b = _ok(_call(ns_b, "list_skills", {}))
        assert listed_b["skills"] == []
        assert _call(ns_b, "get_skill", {"name": "private-a"})["isError"]
        listed_a = _ok(_call(ns_a, "list_skills", {}))
        assert [s["name"] for s in listed_a["skills"]] == ["private-a"]


def test_cross_tenant_history_and_writes_refused(settings, make_bare, make_tenant, verifier, mint):
    ta = make_tenant("agent-a", make_bare("a"))
    tb = make_tenant("agent-b", make_bare("b"))
    store = GitStore(settings, [ta, tb])
    asyncio.run(store.initialize_all())
    app = create_app(settings, [ta, tb], verifier=verifier, store=store)
    token_a = mint(azp="agent-a")
    token_b = mint(azp="agent-b")
    with TestClient(app) as client:
        ns_a = SimpleNamespace(client=client, token=token_a)
        ns_b = SimpleNamespace(client=client, token=token_b)
        wrote = _ok(_call(ns_a, "write_skill", {"name": "private-a", "description": "a", "content": "a"}))
        sha_a = wrote["commit"]
        _ok(_call(ns_b, "write_skill", {"name": "private-b", "description": "b", "content": "b"}))

        # B cannot read A's history even holding a valid SHA from A's repo.
        assert _call(ns_b, "get_skill_version", {"name": "private-b", "version": sha_a})["isError"]
        assert _call(ns_b, "get_skill_version", {"name": "private-a", "version": sha_a})["isError"]
        assert _call(ns_b, "get_skill_version", {"name": "private-b", "version": sha_a[:8]})["isError"]
        assert _call(ns_b, "diff_skill", {"name": "private-b", "from_version": sha_a})["isError"]

        # B cannot write resources into or delete A's skill.
        assert _call(ns_b, "write_skill_resource", {"name": "private-a", "path": "x.md", "content": "x"})[
            "isError"
        ]
        assert _call(ns_b, "delete_skill", {"name": "private-a"})["isError"]

        # A is unaffected.
        assert _ok(_call(ns_a, "get_skill", {"name": "private-a"}))["version"] == 1
        assert (
            _ok(_call(ns_a, "get_skill_version", {"name": "private-a", "version": sha_a}))["commit"] == sha_a
        )


def test_same_skill_conflict_read_remote_then_rewrite(mcp, external_commit):
    _ok(_call(mcp, "write_skill", {"name": "demo", "description": "d", "content": "v1"}))
    store = mcp.store
    orig = store._push_with_retry
    state = {"done": False}

    async def wrapped(tenant, *args, **kwargs):
        if not state["done"]:
            state["done"] = True
            external_commit(
                mcp.bare,
                "human",
                {"demo/SKILL.md": render_skill_md("demo", "d", 2, "EXTERNAL\n")},
                "human: v2",
            )
        return await orig(tenant, *args, **kwargs)

    store._push_with_retry = wrapped
    result = _call(mcp, "write_skill", {"name": "demo", "description": "d", "content": "OURS"})
    assert result["isError"]
    assert "same skill" in result["content"][0]["text"].lower()
    store._push_with_retry = orig

    # Immediate read (inside the debounce window) sees the remote state, not the failed write.
    got = _ok(_call(mcp, "get_skill", {"name": "demo"}))
    assert "EXTERNAL" in got["content"] and "OURS" not in got["content"]
    assert got["version"] == 2

    # A second write succeeds cleanly from the remote version.
    third = _ok(
        _call(mcp, "write_skill", {"name": "demo", "description": "d", "content": "v3", "rationale": "retry"})
    )
    assert third["version"] == 3


def test_yaml_dash_description_round_trips(mcp):
    description = "line1\n---\nline2"
    _ok(_call(mcp, "write_skill", {"name": "demo", "description": description, "content": "body"}))
    got = _ok(_call(mcp, "get_skill", {"name": "demo"}))
    assert got["description"] == description
    listed = _ok(_call(mcp, "list_skills", {}))
    assert listed["skills"][0]["description"] == description


def test_nul_and_binary_writes_rejected(mcp):
    assert _call(mcp, "write_skill", {"name": "demo", "description": "d", "content": "a\x00b"})["isError"]
    assert _call(mcp, "write_skill", {"name": "demo", "description": "d\x00", "content": "x"})["isError"]
    _ok(_call(mcp, "write_skill", {"name": "demo", "description": "d", "content": "ok"}))
    assert _call(mcp, "write_skill_resource", {"name": "demo", "path": "r.md", "content": "a\x00b"})[
        "isError"
    ]
    # Rejected writes left the repository untouched.
    got = _ok(_call(mcp, "get_skill", {"name": "demo"}))
    assert got["version"] == 1
    assert got["resources"] == []
    assert got["content"].endswith("ok")


def test_binary_resource_read_refused(mcp, external_commit):
    _ok(_call(mcp, "write_skill", {"name": "demo", "description": "d", "content": "body"}))
    external_commit(mcp.bare, "human", {"demo/bin.dat": b"\xff\xfe\x00binary"}, "human: binary")
    result = _call(mcp, "read_skill_resource", {"name": "demo", "path": "bin.dat"})
    assert result["isError"]


def test_tracked_symlinks_over_http(mcp, tmp_path):
    _ok(_call(mcp, "write_skill", {"name": "demo", "description": "d", "content": "body"}))
    clone = tmp_path / "human"
    subprocess.run(["git", "clone", mcp.bare.as_uri(), str(clone)], check=True, capture_output=True)
    os.symlink("demo", clone / "linkskill")
    os.symlink("../outside.txt", clone / "demo" / "link.md")
    subprocess.run(["git", "-C", str(clone), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(clone),
            "-c",
            "user.name=h",
            "-c",
            "user.email=h@h",
            "commit",
            "-m",
            "human: symlinks",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(clone), "push"], check=True, capture_output=True)

    listed = _ok(_call(mcp, "list_skills", {}))
    assert [s["name"] for s in listed["skills"]] == ["demo"]
    assert _call(mcp, "get_skill", {"name": "linkskill"})["isError"]
    assert _call(mcp, "read_skill_resource", {"name": "demo", "path": "link.md"})["isError"]
    got = _ok(_call(mcp, "get_skill", {"name": "demo"}))
    assert "link.md" not in got["resources"]


def test_version_params_must_be_shas(mcp):
    first = _ok(_call(mcp, "write_skill", {"name": "demo", "description": "d", "content": "v1"}))
    assert _call(mcp, "get_skill_version", {"name": "demo", "version": "HEAD"})["isError"]
    assert _call(mcp, "get_skill_version", {"name": "demo", "version": "main"})["isError"]
    assert _call(mcp, "diff_skill", {"name": "demo", "from_version": "HEAD"})["isError"]
    # Only diff_skill's to_version may be HEAD (the default).
    diff = _ok(_call(mcp, "diff_skill", {"name": "demo", "from_version": first["commit"]}))
    assert diff["to"] == first["commit"]
