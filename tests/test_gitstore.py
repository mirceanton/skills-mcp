"""Git engine behaviour against local bare repos: seed, sync, write, retry, isolation."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess

import pytest

import skills_mcp.gitstore as gitstore_module
from skills_mcp.config import Settings, Tenant
from skills_mcp.gitstore import GitResult, GitStore, GitStoreError, credential_helper
from skills_mcp.skills import MAX_DIFF_BYTES, MAX_RESOURCE_BYTES, render_skill_md


def _skill(name: str, description: str, version: int, body: str) -> str:
    return render_skill_md(name, description, version, body)


def _human_git(cwd, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _human_clone(bare, dest):
    subprocess.run(["git", "clone", bare.as_uri(), str(dest)], check=True, capture_output=True)
    return dest


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _port_closed(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) != 0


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

    async def wrapped(tenant, *args, **kwargs):
        if not state["done"]:
            state["done"] = True
            external_fn()
        return await orig(tenant, *args, **kwargs)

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

    # A non-conflicting human edit to a DIFFERENT skill lands between our sync and push.
    _inject_before_push(
        store,
        lambda: external_commit(bare, "human", {"other-skill/notes.md": "external note\n"}, "human: note"),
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
    assert "write_skill: demo — ours" in messages
    assert sha == await store.head_sha(tenant)
    assert (store.repo_dir(tenant) / "other-skill" / "notes.md").exists()
    all_messages = [e["message"] for e in await store.log(tenant, ".", 20)]
    assert "human: note" in all_messages


async def test_push_rejection_same_skill_conflict(settings, make_bare, make_tenant, external_commit):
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

    # A human edit to the SAME skill lands between our sync and our push: conflict,
    # never an auto-merge (two writers from version 1 must not both publish version 2).
    _inject_before_push(
        store,
        lambda: external_commit(
            bare, "human", {"demo/SKILL.md": _skill("demo", "d", 2, "EXTERNAL\n")}, "human: conflicting"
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
    assert "same skill" in str(exc.value).lower()
    assert not (store.repo_dir(tenant) / ".git" / "rebase-merge").exists()
    assert not (store.repo_dir(tenant) / ".git" / "rebase-apply").exists()
    # The clone was restored to the verified remote state: the human edit, not ours.
    text = store.read_bytes(tenant, "demo/SKILL.md", confine="demo").decode()
    assert "EXTERNAL" in text and "OURS" not in text
    messages = [e["message"] for e in await store.log(tenant, "demo", 20)]
    assert "human: conflicting" in messages
    assert "write_skill: demo — ours" not in messages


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
    # Short SHA resolution; HEAD is resolved via head_sha, not resolve_commit.
    assert await store.resolve_commit(tenant, v1[:8]) == v1
    assert await store.head_sha(tenant) == v2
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


async def _base_commit(store, tenant, body="base\n"):
    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        return await store.commit_changes(
            tenant,
            {"demo/SKILL.md": _skill("demo", "d", 1, body)},
            "write_skill: demo — base",
            pathspec="demo",
        )


async def test_staging_failure_restores_remote_state(settings, make_bare, make_tenant):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    await _base_commit(store, tenant)
    remote_before = [e["message"] for e in await store.log(tenant, ".", 20)]

    orig = store._git

    async def failing_add(t, *args, **kwargs):
        if args and args[0] == "add":
            raise GitStoreError("simulated staging failure")
        return await orig(t, *args, **kwargs)

    store._git = failing_add
    with pytest.raises(GitStoreError):
        async with store.lock(tenant):
            await store.sync(tenant, force=True)
            await store.commit_changes(
                tenant,
                {"demo/SKILL.md": _skill("demo", "d", 2, "leak\n")},
                "write_skill: demo — leak",
                pathspec="demo",
            )
    store._git = orig

    # Worktree restored to verified remote state; nothing staged; remote unchanged.
    status = await store._git(tenant, "status", "--porcelain")
    assert status.stdout.strip() == ""
    text = store.read_bytes(tenant, "demo/SKILL.md", confine="demo").decode()
    assert "base" in text and "leak" not in text
    assert [e["message"] for e in await store.log(tenant, ".", 20)] == remote_before
    assert not store.lock(tenant).locked()

    # Immediate read (inside the debounce window) sees remote state; second write succeeds.
    async with store.lock(tenant):
        await store.sync(tenant)  # not forced
        text = store.read_bytes(tenant, "demo/SKILL.md", confine="demo").decode()
        assert "base" in text
        sha = await store.commit_changes(
            tenant,
            {"demo/SKILL.md": _skill("demo", "d", 2, "second\n")},
            "write_skill: demo — second",
            pathspec="demo",
        )
    assert sha == await store.head_sha(tenant)


async def test_cancellation_restores_remote_state(settings, make_bare, make_tenant):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    await _base_commit(store, tenant)
    remote_before = [e["message"] for e in await store.log(tenant, ".", 20)]

    orig = store._git

    async def slow_push(t, *args, **kwargs):
        if args and args[0] == "push":
            await asyncio.sleep(30)
        return await orig(t, *args, **kwargs)

    store._git = slow_push

    async def write():
        async with store.lock(tenant):
            await store.sync(tenant, force=True)
            return await store.commit_changes(
                tenant,
                {"demo/SKILL.md": _skill("demo", "d", 2, "ours\n")},
                "write_skill: demo — ours",
                pathspec="demo",
            )

    task = asyncio.create_task(write())
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    store._git = orig

    status = await store._git(tenant, "status", "--porcelain")
    assert status.stdout.strip() == ""
    text = store.read_bytes(tenant, "demo/SKILL.md", confine="demo").decode()
    assert "base" in text and "ours" not in text
    assert [e["message"] for e in await store.log(tenant, ".", 20)] == remote_before
    assert not store.lock(tenant).locked()

    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        sha = await store.commit_changes(
            tenant,
            {"demo/SKILL.md": _skill("demo", "d", 2, "after-cancel\n")},
            "write_skill: demo — after-cancel",
            pathspec="demo",
        )
    assert sha == await store.head_sha(tenant)


async def test_timeout_kills_git_process_group(settings, make_bare, make_tenant, tmp_path, monkeypatch):
    tenant = make_tenant("kagent-maker", make_bare())
    store = GitStore(settings, [tenant])
    monkeypatch.setattr(gitstore_module, "GIT_TIMEOUT_SECONDS", 1.5)
    port = _free_port()
    args = [
        "git",
        "daemon",
        "--export-all",
        f"--base-path={tmp_path}",
        "--listen=127.0.0.1",
        f"--port={port}",
    ]
    with pytest.raises(GitStoreError) as exc:
        await store._run(args, tmp_path)
    assert "timed out" in str(exc.value)
    await asyncio.sleep(0.2)
    assert _port_closed(port)


async def test_cancellation_kills_git_process_group(settings, make_bare, make_tenant, tmp_path):
    tenant = make_tenant("kagent-maker", make_bare())
    store = GitStore(settings, [tenant])
    port = _free_port()
    args = [
        "git",
        "daemon",
        "--export-all",
        f"--base-path={tmp_path}",
        "--listen=127.0.0.1",
        f"--port={port}",
    ]
    task = asyncio.create_task(store._run(args, tmp_path))
    # Wait until the daemon is actually listening, then cancel mid-flight.
    for _ in range(100):
        if not _port_closed(port):
            break
        await asyncio.sleep(0.05)
    assert not _port_closed(port)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.2)
    assert _port_closed(port)


async def test_auth_rejection_never_rebases(settings, make_bare, make_tenant):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    await _base_commit(store, tenant)

    orig = store._git
    calls = {"rebase": 0}

    async def fake(t, *args, **kwargs):
        if args and args[0] == "push":
            return GitResult(
                1, "", "remote: HTTP Basic: Access denied\nfatal: Authentication failed for 'https://x/'"
            )
        if args and args[0] == "rebase":
            calls["rebase"] += 1
        return await orig(t, *args, **kwargs)

    store._git = fake
    with pytest.raises(GitStoreError) as exc:
        async with store.lock(tenant):
            await store.sync(tenant, force=True)
            await store.commit_changes(
                tenant,
                {"demo/SKILL.md": _skill("demo", "d", 2, "ours\n")},
                "write_skill: demo — ours",
                pathspec="demo",
            )
    assert "authentication or policy" in str(exc.value)
    assert calls["rebase"] == 0


async def test_initialize_missing_ref_on_nonempty_remote(settings, make_bare, make_tenant, tmp_path):
    bare = make_bare()
    clone = _human_clone(bare, tmp_path / "human")
    (clone / "f.txt").write_text("x", encoding="utf-8")
    _human_git(clone, "add", "-A")
    _human_git(clone, "-c", "user.name=h", "-c", "user.email=h@h", "commit", "-m", "human: other branch")
    _human_git(clone, "push", "origin", "HEAD:refs/heads/other")

    tenant = make_tenant("kagent-maker", bare)  # ref defaults to main
    store = GitStore(settings, [tenant])
    with pytest.raises(GitStoreError) as exc:
        await store.initialize(tenant)
    assert "main" in str(exc.value)


async def test_sync_missing_ref_after_deletion(settings, make_bare, make_tenant, tmp_path):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    await _base_commit(store, tenant)

    clone = _human_clone(bare, tmp_path / "human")
    _human_git(clone, "push", "origin", "HEAD:refs/heads/other")
    _human_git(bare, "symbolic-ref", "HEAD", "refs/heads/other")
    _human_git(clone, "push", "origin", ":main")

    with pytest.raises(GitStoreError) as exc:
        async with store.lock(tenant):
            await store.sync(tenant, force=True)
    assert "main" in str(exc.value)


async def test_concurrent_seed_adopts_winner(
    settings, make_bare, make_tenant, seed_skill, tmp_path, monkeypatch
):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    seed_skill("kagent-maker", "alpha", body="winner seed\n")
    winner = GitStore(settings, [tenant])

    # A second server with its own (different) seed content and workdir.
    loser_seed = tmp_path / "seed2" / "kagent-maker" / "alpha"
    loser_seed.mkdir(parents=True)
    (loser_seed / "SKILL.md").write_text(_skill("alpha", "loser", 1, "loser seed\n"), encoding="utf-8")
    settings2 = Settings(workdir=str(tmp_path / "work2"), seed_dir=str(tmp_path / "seed2"))
    loser = GitStore(settings2, [tenant])

    async def stale_ls_remote(t):
        # The winner lands after our clone but before our (stale) emptiness check.
        await winner.initialize(t)
        return []

    monkeypatch.setattr(loser, "_ls_remote", stale_ls_remote)
    await loser.initialize(tenant)  # seed push rejected -> adopt the winner, never overwrite

    text = loser.read_bytes(tenant, "alpha/SKILL.md", confine="alpha").decode()
    assert "winner seed" in text and "loser seed" not in text
    seed_commits = [e for e in await winner.log(tenant, ".", 50) if e["message"] == "seed: initial skills"]
    assert len(seed_commits) == 1


async def test_tracked_symlinks_root_and_nested(settings, make_bare, make_tenant, tmp_path):
    bare = make_bare()
    tenant = make_tenant("kagent-maker", bare)
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    await _base_commit(store, tenant)

    clone = _human_clone(bare, tmp_path / "human")
    os.symlink("/etc/passwd", clone / "rootlink")
    os.symlink("demo", clone / "linkskill")
    os.symlink("../outside.txt", clone / "demo" / "notes-link.md")
    _human_git(clone, "add", "-A")
    _human_git(clone, "-c", "user.name=h", "-c", "user.email=h@h", "commit", "-m", "human: symlinks")
    _human_git(clone, "push")

    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        entries = store.root_entries(tenant)
        assert "demo" in entries
        assert "rootlink" not in entries and "linkskill" not in entries
        assert "notes-link.md" not in store.list_files(tenant, "demo")
        with pytest.raises(GitStoreError):
            store.read_bytes(tenant, "demo/notes-link.md", confine="demo")
        with pytest.raises(GitStoreError):
            store.read_bytes(tenant, "linkskill/SKILL.md", confine="linkskill")
        with pytest.raises(GitStoreError):
            store.remove_dir(tenant, "linkskill")
        with pytest.raises(GitStoreError):
            store.remove_dir(tenant, ".git")
        with pytest.raises(GitStoreError):
            await store.commit_changes(
                tenant,
                {"linkskill/SKILL.md": _skill("linkskill", "x", 1, "x\n")},
                "write_skill: linkskill — x",
                pathspec="linkskill",
            )
        head = await store.head_sha(tenant)
        paths = await store.ls_tree(tenant, head, ".")
        assert "demo/SKILL.md" in paths
        assert "rootlink" not in paths and "linkskill" not in paths and "demo/notes-link.md" not in paths


async def test_log_unborn_returns_empty(settings, make_bare, make_tenant):
    tenant = make_tenant("kagent-maker", make_bare())
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)  # no seed dir -> empty unborn clone
    assert await store.log(tenant, "demo", 10) == []


async def test_read_bytes_rejects_oversized(settings, make_bare, make_tenant):
    tenant = make_tenant("kagent-maker", make_bare())
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    (store.repo_dir(tenant) / "big.md").write_text("x" * (MAX_RESOURCE_BYTES + 1), encoding="utf-8")
    with pytest.raises(GitStoreError):
        store.read_bytes(tenant, "big.md")


async def test_diff_truncated_within_cap(settings, make_bare, make_tenant):
    tenant = make_tenant("kagent-maker", make_bare())
    store = GitStore(settings, [tenant])
    await store.initialize(tenant)
    async with store.lock(tenant):
        await store.sync(tenant, force=True)
        v1 = await store.commit_changes(
            tenant,
            {"demo/SKILL.md": _skill("demo", "d", 1, "v1\n"), "demo/big.md": "a" * 100_000},
            "write_skill: demo — v1",
            pathspec="demo",
        )
        v2 = await store.commit_changes(
            tenant,
            {"demo/SKILL.md": _skill("demo", "d", 2, "v2\n"), "demo/big.md": "b" * 100_000},
            "write_skill: demo — v2",
            pathspec="demo",
        )
    diff = await store.diff(tenant, v1, v2, "demo")
    assert len(diff.encode("utf-8")) <= MAX_DIFF_BYTES
    assert "truncated" in diff


async def test_origin_mismatch_rebuilds_clone(settings, make_bare, make_tenant, external_commit):
    bare1 = make_bare("one")
    bare2 = make_bare("two")
    tenant1 = make_tenant("kagent-maker", bare1)
    store = GitStore(settings, [tenant1])
    await store.initialize(tenant1)
    await _base_commit(store, tenant1, "from-one\n")

    external_commit(bare2, "pre", {"other/SKILL.md": _skill("other", "o", 1, "from-two\n")}, "human: two")
    tenant2 = Tenant("kagent-maker", bare2.as_uri(), tenant1.token_file)
    store2 = GitStore(settings, [tenant2])
    await store2.initialize(tenant2)

    entries = store2.root_entries(tenant2)
    assert "other" in entries and "demo" not in entries
    origin = await store2._git(tenant2, "remote", "get-url", "origin")
    assert origin.stdout.strip() == bare2.as_uri()
