"""Git engine behaviour against local bare repos: seed, sync, write, retry, isolation."""

from __future__ import annotations

import os
import subprocess

import pytest

from skills_mcp.gitstore import GitStore, GitStoreError, credential_helper
from skills_mcp.skills import render_skill_md


def _skill(name: str, description: str, version: int, body: str) -> str:
    return render_skill_md(name, description, version, body)


async def test_clone_and_seed_empty_repo(settings, make_bare, make_tenant, seed_skill):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    seed_skill("kagent-maker", "alpha", body="alpha seed body\n")
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)

    head = await store.head_sha(tenant)
    assert head
    assert store.root_entries(tenant) == ["alpha"]
    text = store.read_bytes(tenant, "alpha/SKILL.md", confine="alpha").decode()
    assert "alpha seed body" in text
    # The seed commit landed on the remote.
    log = await store.log(tenant, "alpha", 10)
    assert log[-1]["message"] == "seed: initial skills"
    verify = subprocess.run(["git", "clone", bare.as_uri(), str(bare.parent / "verify")], capture_output=True)
    assert verify.returncode == 0
    assert (bare.parent / "verify" / "alpha" / "SKILL.md").exists()


async def test_seed_idempotent_second_start(settings, make_bare, make_tenant, seed_skill):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    seed_skill("kagent-maker", "alpha", body="original seed\n")
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)

    # Customize the skill and push; a second start must not re-seed or overwrite it.
    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        await store.commit_changes(
            tenant,
            {"alpha/SKILL.md": _skill("alpha", "custom", 2, "customized body\n")},
            "write_skill: alpha — customize",
            pathspec="alpha",
        )
    await store.initialize(tenant)  # second start reuses the clone
    text = store.read_bytes(tenant, "alpha/SKILL.md", confine="alpha").decode()
    assert "customized body" in text
    seed_commits = [e for e in await store.log(tenant, "alpha", 50) if e["message"] == "seed: initial skills"]
    assert len(seed_commits) == 1


async def test_seed_never_overwrites_nonempty_repo(
    settings, make_bare, make_tenant, seed_skill, external_commit
):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    # Remote already has content (beta); seed offers alpha. Seeding must be skipped.
    external_commit(
        bare, "preexisting", {"beta/SKILL.md": _skill("beta", "b", 1, "beta body\n")}, "human: beta"
    )
    seed_skill("kagent-maker", "alpha")
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    entries = store.root_entries(tenant)
    assert "beta" in entries
    assert "alpha" not in entries


async def test_write_commit_push_returns_sha(settings, make_bare, make_tenant):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        sha = await store.commit_changes(
            tenant,
            {"demo/SKILL.md": _skill("demo", "d", 1, "body\n")},
            "write_skill: demo — create",
            pathspec="demo",
        )
    assert sha == await store.head_sha(tenant)
    assert len(sha) == 40
    # Pushed to the remote.
    subprocess.run(
        ["git", "clone", bare.as_uri(), str(bare.parent / "verify")], check=True, capture_output=True
    )
    assert (bare.parent / "verify" / "demo" / "SKILL.md").exists()


async def test_read_sync_picks_up_external_commit(settings, make_bare, make_tenant, external_commit):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        await store.commit_changes(
            tenant,
            {"demo/SKILL.md": _skill("demo", "d", 1, "v1\n")},
            "write_skill: demo — v1",
            pathspec="demo",
        )
    external_commit(bare, "human", {"demo/SKILL.md": _skill("demo", "d", 2, "v2-external\n")}, "human: v2")
    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        text = store.read_bytes(tenant, "demo/SKILL.md", confine="demo").decode()
    assert "v2-external" in text


async def test_sync_debounce_skips_recent(settings, make_bare, make_tenant):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    calls = {"fetch": 0}
    orig = store._git

    async def counting(t, *args, **kwargs):
        if args and args[0] == "fetch":
            calls["fetch"] += 1
        return await orig(t, *args, **kwargs)

    store._git = counting
    await store.sync(tenant, force=True)
    before = calls["fetch"]
    await store.sync(tenant, force=False)  # within debounce window -> skipped
    assert calls["fetch"] == before
    await store.sync(tenant, force=True)  # forced -> runs
    assert calls["fetch"] == before + 1


def _inject_before_push(store, external_fn):
    orig = store._push_with_retry
    state = {"done": False}

    async def wrapped(tenant):
        if not state["done"]:
            state["done"] = True
            external_fn()
        return await orig(tenant)

    store._push_with_retry = wrapped


async def test_push_rejection_rebase_retry(settings, make_bare, make_tenant, external_commit):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        await store.commit_changes(
            tenant,
            {"demo/SKILL.md": _skill("demo", "d", 1, "base\n")},
            "write_skill: demo — base",
            pathspec="demo",
        )

    # A non-conflicting human edit lands between our sync and our push.
    _inject_before_push(
        store, lambda: external_commit(bare, "human", {"demo/notes.md": "external note\n"}, "human: note")
    )
    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        sha = await store.commit_changes(
            tenant,
            {"demo/SKILL.md": _skill("demo", "d", 2, "ours\n")},
            "write_skill: demo — ours",
            pathspec="demo",
        )
    messages = [e["message"] for e in await store.log(tenant, "demo", 20)]
    assert "human: note" in messages
    assert "write_skill: demo — ours" in messages
    assert sha == await store.head_sha(tenant)
    assert (store.repo_dir(tenant) / "demo" / "notes.md").exists()


async def test_push_rejection_rebase_conflict(settings, make_bare, make_tenant, external_commit):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        await store.commit_changes(
            tenant,
            {"demo/SKILL.md": _skill("demo", "d", 1, "base\n")},
            "write_skill: demo — base",
            pathspec="demo",
        )

    _inject_before_push(
        store,
        lambda: external_commit(
            bare, "human", {"demo/SKILL.md": _skill("demo", "d", 1, "EXTERNAL\n")}, "human: conflicting"
        ),
    )
    with pytest.raises(GitStoreError) as exc:
        async with store.lock(tenant):
            await store.sync(tenant, force=True)
            await store.commit_changes(
                tenant,
                {"demo/SKILL.md": _skill("demo", "d", 2, "OURS\n")},
                "write_skill: demo — ours",
                pathspec="demo",
            )
    assert "conflict" in str(exc.value).lower()
    assert not (store.repo_dir(tenant) / ".git" / "rebase-merge").exists()
    assert not (store.repo_dir(tenant) / ".git" / "rebase-apply").exists()


async def test_per_tenant_isolation(settings, make_bare, make_tenant):
    bare_a = make_bare("a")
    bare_b = make_bare("b")
    ta = make_tenant("agent-a", bare_a)
    tb = make_tenant("agent-b", bare_b)
    store = GitStore(settings, [ta, tb])
    await store.initialize_all()

    assert store.lock(ta) is not store.lock(tb)
    assert store.repo_dir(ta) != store.repo_dir(tb)

    async with store.lock(ta):
        await store.sync(ta, force=True)
        await store.commit_changes(
            ta,
            {"only-a/SKILL.md": _skill("only-a", "a", 1, "a\n")},
            "write_skill: only-a — create",
            pathspec="only-a",
        )
    assert store.root_entries(ta) == ["only-a"]
    assert store.root_entries(tb) == []

    async with store.lock(tb):
        await store.sync(tb, force=True)
        await store.commit_changes(
            tb,
            {"only-b/SKILL.md": _skill("only-b", "b", 1, "b\n")},
            "write_skill: only-b — create",
            pathspec="only-b",
        )
    assert store.root_entries(tb) == ["only-b"]
    assert store.root_entries(ta) == ["only-a"]


async def test_credential_helper_reads_token_fresh(settings, make_bare, make_tenant):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    helper = credential_helper(tenant.token_file)
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "HOME": "/tmp",
    }

    def fill() -> str:
        result = subprocess.run(
            ["git", "-c", f"credential.helper={helper}", "credential", "fill"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        return next(line for line in result.stdout.splitlines() if line.startswith("password="))

    assert fill() == "password=token-kagent-maker"
    # Rotate the token file; the next invocation must pick up the new value.
    with open(tenant.token_file, "w", encoding="utf-8") as fh:
        fh.write("rotated-token")
    assert fill() == "password=rotated-token"
    # Every git invocation carries the helper (token never in argv/URL/config).
    assert f"credential.helper={helper}" in GitStore(settings, [tenant])._base_args(tenant)


async def test_noop_commit_returns_head(settings, make_bare, make_tenant):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    content = _skill("demo", "d", 1, "body\n")
    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        first = await store.commit_changes(
            tenant, {"demo/SKILL.md": content}, "write_skill: demo — create", pathspec="demo"
        )
        again = await store.commit_changes(
            tenant, {"demo/SKILL.md": content}, "write_skill: demo — again", pathspec="demo"
        )
    assert first == again
    assert len(await store.log(tenant, "demo", 20)) == 1


async def test_history_show_ls_tree_diff(settings, make_bare, make_tenant):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        v1 = await store.commit_changes(
            tenant,
            {"demo/SKILL.md": _skill("demo", "d", 1, "v1\n"), "demo/res.md": "resource v1\n"},
            "write_skill: demo — v1",
            pathspec="demo",
        )
        v2 = await store.commit_changes(
            tenant,
            {"demo/SKILL.md": _skill("demo", "d", 2, "v2\n"), "demo/res.md": "resource v2\n"},
            "write_skill: demo — v2",
            pathspec="demo",
        )
    # Short SHA resolution.
    assert await store.resolve_commit(tenant, v1[:8]) == v1
    assert await store.resolve_commit(tenant, "HEAD") == v2
    with pytest.raises(GitStoreError):
        await store.resolve_commit(tenant, "deadbeefdeadbeef")
    # Historical content and resource list.
    assert "v1" in await store.show_file(tenant, v1, "demo/SKILL.md")
    assert sorted(await store.ls_tree(tenant, v1, "demo")) == ["demo/SKILL.md", "demo/res.md"]
    diff = await store.diff(tenant, v1, v2, "demo")
    assert "v1" in diff and "v2" in diff


async def test_symlink_escape_rejected(settings, make_bare, make_tenant):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        await store.commit_changes(
            tenant,
            {"demo/SKILL.md": _skill("demo", "d", 1, "body\n")},
            "write_skill: demo — create",
            pathspec="demo",
        )
    repo = store.repo_dir(tenant)
    outside = repo.parent / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (repo / "demo" / "link.md").symlink_to(outside)
    with pytest.raises(GitStoreError):
        store.read_bytes(tenant, "demo/link.md", confine="demo")
    # Listing skips symlinks.
    assert "link.md" not in store.list_files(tenant, "demo")
