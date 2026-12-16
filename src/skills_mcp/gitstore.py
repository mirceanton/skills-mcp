"""Async git engine: per-tenant working clones, sync, atomic commit+push, history.

The working clone is a cache. Reads fetch+hard-reset to the remote ref (debounced);
writes run under a per-tenant lock: sync -> apply -> add -> commit -> push, retrying
a rejected push with ``pull --rebase``. Credentials are supplied per invocation via a
shell credential helper that ``cat``s the token file, so rotated short-lived tokens
are picked up automatically and the token never lands in argv, the URL or .git/config.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .config import Settings, Tenant

GIT_TIMEOUT_SECONDS = 60.0
SYNC_DEBOUNCE_SECONDS = 5.0
PUSH_ATTEMPTS = 3


class GitStoreError(RuntimeError):
    """A git operation failed in a way the caller should surface to the user."""


@dataclass(frozen=True)
class GitResult:
    returncode: int
    stdout: str
    stderr: str


def credential_helper(token_file: str) -> str:
    """Build the ``credential.helper`` value that reads the token file at invocation time."""
    quoted = shlex.quote(token_file)
    return f'!f() {{ echo username=x-access-token; echo "password=$(cat {quoted})"; }}; f'


class GitStore:
    """Manages one working clone and one asyncio.Lock per tenant."""

    def __init__(self, settings: Settings, tenants: list[Tenant]):
        self._workdir = Path(settings.workdir)
        self._seed_dir = Path(settings.seed_dir)
        self._tenants = {t.client_id: t for t in tenants}
        self._locks: dict[str, asyncio.Lock] = {t.client_id: asyncio.Lock() for t in tenants}
        self._last_sync: dict[str, float] = {}

    # -- infrastructure -----------------------------------------------------

    def tenant(self, client_id: str) -> Tenant:
        return self._tenants[client_id]

    def lock(self, tenant: Tenant) -> asyncio.Lock:
        return self._locks[tenant.client_id]

    def repo_dir(self, tenant: Tenant) -> Path:
        return self._workdir / tenant.client_id / "repo"

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(
            {
                "GIT_TERMINAL_PROMPT": "0",
                "HOME": "/tmp",
                "GIT_CONFIG_NOSYSTEM": "1",
                # Hermetic: ignore any ambient user/system git config (identity, hooks,
                # gpg signing, credential helpers) so behaviour is identical everywhere.
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_MERGE_AUTOEDIT": "no",
                "LC_ALL": "C",
            }
        )
        return env

    def _base_args(self, tenant: Tenant) -> list[str]:
        return [
            "git",
            "-c",
            f"credential.helper={credential_helper(tenant.token_file)}",
            "-c",
            f"user.name={tenant.client_id} via skills-mcp",
            "-c",
            f"user.email={tenant.client_id}@skills-mcp.local",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.quotePath=false",
        ]

    async def _run(self, args: list[str], cwd: Path) -> GitResult:
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(cwd),
            env=self._env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=GIT_TIMEOUT_SECONDS)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise GitStoreError(
                f"git timed out after {GIT_TIMEOUT_SECONDS:.0f}s: {' '.join(args[:3])}"
            ) from None
        return GitResult(
            proc.returncode or 0, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")
        )

    async def _git(
        self, tenant: Tenant, *args: str, check: bool = True, cwd: Path | None = None
    ) -> GitResult:
        workdir = cwd if cwd is not None else self.repo_dir(tenant)
        result = await self._run(self._base_args(tenant) + list(args), workdir)
        if check and result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip()
            raise GitStoreError(f"git {' '.join(args)} failed: {detail}")
        return result

    # -- startup / sync -----------------------------------------------------

    async def initialize(self, tenant: Tenant) -> None:
        """Clone the tenant repo (or reuse an existing clone) and seed it once if empty."""
        repo = self.repo_dir(tenant)
        if (repo / ".git").exists():
            await self.sync(tenant, force=True)
            return
        repo.parent.mkdir(parents=True, exist_ok=True)
        await self._git(tenant, "clone", tenant.repo_url, str(repo), cwd=repo.parent)
        if not await self._has_commits(tenant):
            await self._git(tenant, "symbolic-ref", "HEAD", f"refs/heads/{tenant.ref}")
            seed = self._seed_dir / tenant.client_id
            if seed.is_dir():
                shutil.copytree(seed, repo, dirs_exist_ok=True)
                await self._git(tenant, "add", "-A")
                await self._git(tenant, "commit", "-m", "seed: initial skills")
                await self._git(tenant, "push", "-u", "origin", tenant.ref)
        else:
            await self.sync(tenant, force=True)
        self._last_sync[tenant.client_id] = time.monotonic()

    async def initialize_all(self) -> None:
        for tenant in self._tenants.values():
            await self.initialize(tenant)

    async def _has_commits(self, tenant: Tenant) -> bool:
        result = await self._git(tenant, "rev-parse", "--verify", "HEAD", check=False)
        return result.returncode == 0

    async def sync(self, tenant: Tenant, force: bool = False) -> None:
        """Fetch and hard-reset the working clone to origin/<ref>, debounced for reads."""
        now = time.monotonic()
        last = self._last_sync.get(tenant.client_id)
        if not force and last is not None and now - last < SYNC_DEBOUNCE_SECONDS:
            return
        # Fetch all refs so an empty/unborn remote does not error; reset only if the
        # configured ref exists on the remote.
        await self._git(tenant, "fetch", "origin")
        remote = await self._git(tenant, "rev-parse", "--verify", f"origin/{tenant.ref}", check=False)
        if remote.returncode == 0:
            # checkout -B names the local branch <ref> and hard-resets it to origin/<ref>.
            await self._git(tenant, "checkout", "-B", tenant.ref, f"origin/{tenant.ref}")
        self._last_sync[tenant.client_id] = time.monotonic()

    # -- filesystem helpers (working clone) ---------------------------------

    def _safe_target(self, tenant: Tenant, relpath: str, confine: str | None = None) -> Path:
        repo = self.repo_dir(tenant).resolve()
        base = (repo / confine).resolve() if confine else repo
        if not base.is_relative_to(repo):
            raise GitStoreError(f"directory {confine!r} escapes the repository")
        resolved = (repo / relpath).resolve()
        if not resolved.is_relative_to(base):
            raise GitStoreError(f"path {relpath!r} escapes its allowed directory")
        return resolved

    def exists(self, tenant: Tenant, relpath: str) -> bool:
        return (self.repo_dir(tenant) / relpath).exists()

    def read_bytes(self, tenant: Tenant, relpath: str, confine: str | None = None) -> bytes:
        target = self._safe_target(tenant, relpath, confine)
        if not target.is_file():
            raise GitStoreError(f"{relpath} not found")
        return target.read_bytes()

    def root_entries(self, tenant: Tenant) -> list[str]:
        repo = self.repo_dir(tenant)
        if not repo.is_dir():
            return []
        return sorted(p.name for p in repo.iterdir() if p.name != ".git")

    def remove_dir(self, tenant: Tenant, reldir: str) -> None:
        """Remove a whole directory from the working clone (confined to the repo)."""
        target = self._safe_target(tenant, reldir)
        if target.is_symlink():
            raise GitStoreError(f"refusing to remove symlinked directory {reldir!r}")
        if target.is_dir():
            shutil.rmtree(target)

    def list_files(self, tenant: Tenant, reldir: str) -> list[str]:
        """Regular files under reldir (relative to it), skipping symlinks and .git."""
        base = self.repo_dir(tenant) / reldir
        if not base.is_dir():
            return []
        found: list[str] = []
        for root, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = [d for d in dirs if d != ".git"]
            for name in files:
                full = Path(root) / name
                if full.is_symlink():
                    continue
                found.append(full.relative_to(base).as_posix())
        return sorted(found)

    # -- writes -------------------------------------------------------------

    async def commit_changes(
        self, tenant: Tenant, changes: dict[str, str | None], message: str, pathspec: str
    ) -> str:
        """Apply file changes (None deletes), commit and push. Caller holds the lock.

        Returns the full commit SHA actually pushed (rebase may rewrite it). A no-op
        change set returns the current HEAD without creating a commit.
        """
        repo = self.repo_dir(tenant)
        for relpath, content in changes.items():
            target = self._safe_target(tenant, relpath, confine=pathspec)
            if content is None:
                if target.is_symlink() or target.exists():
                    target.unlink()
                    self._prune_empty_dirs(target.parent, repo)
            else:
                if target.is_symlink():
                    raise GitStoreError(f"refusing to write through symlink {relpath!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
        await self._git(tenant, "add", "-A", "--", pathspec)
        status = await self._git(tenant, "status", "--porcelain")
        if not status.stdout.strip():
            head = await self.head_sha(tenant)
            if head is None:
                raise GitStoreError("repository has no commits")
            return head
        await self._git(tenant, "commit", "-m", message)
        await self._push_with_retry(tenant)
        head = await self.head_sha(tenant)
        if head is None:
            raise GitStoreError("repository has no commits after push")
        return head

    @staticmethod
    def _prune_empty_dirs(start: Path, stop: Path) -> None:
        current = start
        while current != stop and current.is_dir() and not any(current.iterdir()):
            current.rmdir()
            current = current.parent

    async def _push_with_retry(self, tenant: Tenant) -> None:
        repo = self.repo_dir(tenant)
        for _ in range(PUSH_ATTEMPTS):
            push = await self._git(tenant, "push", "origin", f"HEAD:{tenant.ref}", check=False)
            if push.returncode == 0:
                self._last_sync[tenant.client_id] = time.monotonic()
                return
            rebase = await self._git(tenant, "pull", "--rebase", "origin", tenant.ref, check=False)
            if rebase.returncode != 0 and (
                (repo / ".git" / "rebase-merge").exists() or (repo / ".git" / "rebase-apply").exists()
            ):
                await self._git(tenant, "rebase", "--abort", check=False)
                raise GitStoreError(
                    "A concurrent human edit to this skill conflicted with the change; "
                    "the write was rolled back. Re-read the skill and retry."
                )
        raise GitStoreError(f"Could not push to origin/{tenant.ref} after {PUSH_ATTEMPTS} attempts.")

    # -- reads / history ----------------------------------------------------

    async def head_sha(self, tenant: Tenant) -> str | None:
        result = await self._git(tenant, "rev-parse", "HEAD", check=False)
        return result.stdout.strip() if result.returncode == 0 else None

    async def resolve_commit(self, tenant: Tenant, rev: str) -> str:
        result = await self._git(tenant, "rev-parse", "--verify", f"{rev}^{{commit}}", check=False)
        if result.returncode != 0:
            raise GitStoreError(f"Unknown version {rev!r} for this repository.")
        return result.stdout.strip()

    async def log(self, tenant: Tenant, path: str, limit: int) -> list[dict[str, str]]:
        result = await self._git(
            tenant, "log", "--format=%H%x00%aI%x00%an%x00%s", f"--max-count={limit}", "--", path
        )
        entries: list[dict[str, str]] = []
        for line in result.stdout.split("\n"):
            if not line:
                continue
            parts = line.split("\x00")
            if len(parts) != 4:
                continue
            entries.append({"commit": parts[0], "date": parts[1], "author": parts[2], "message": parts[3]})
        return entries

    async def show_file(self, tenant: Tenant, sha: str, relpath: str) -> str:
        result = await self._git(tenant, "show", f"{sha}:{relpath}", check=False)
        if result.returncode != 0:
            raise GitStoreError(f"{relpath} not found at commit {sha[:12]}")
        return result.stdout

    async def ls_tree(self, tenant: Tenant, sha: str, reldir: str) -> list[str]:
        result = await self._git(tenant, "ls-tree", "-r", "--name-only", sha, "--", reldir)
        return [p for p in result.stdout.split("\n") if p]

    async def diff(self, tenant: Tenant, from_sha: str, to_sha: str, reldir: str) -> str:
        result = await self._git(tenant, "diff", from_sha, to_sha, "--", reldir)
        return result.stdout
