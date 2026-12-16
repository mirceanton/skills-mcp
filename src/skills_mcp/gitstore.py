"""Async git engine: per-tenant working clones, sync, atomic commit+push, history.

The working clone is a cache. Reads fetch --prune + hard-reset to the EXACT configured
remote ref (debounced); writes run under a per-tenant lock: sync -> apply -> add ->
commit -> push. A rejected push is retried only when the remote change is disjoint
from the written skill; a same-skill race is a conflict, never an auto-merge. On ANY
write failure the clone is restored to verified remote state BEFORE the lock is
released, and the sync-fresh mark is set only after a successful publish. Credentials
are supplied per invocation via a shell credential helper that ``cat``s the token
file, so rotated short-lived tokens are picked up automatically and the token never
lands in argv, the URL or .git/config.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import shutil
import signal
import stat
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .config import Settings, Tenant
from .skills import (
    DIFF_TRUNCATION_MARKER,
    MAX_DIFF_BYTES,
    MAX_RESOURCE_BYTES,
    MAX_SKILL_MD_BYTES,
    validate_version,
)

GIT_TIMEOUT_SECONDS = 60.0
SYNC_DEBOUNCE_SECONDS = 5.0
PUSH_ATTEMPTS = 3
STDERR_CAP_BYTES = 64 * 1024
LOG_CAP_BYTES = 1024 * 1024
TREE_CAP_BYTES = 4 * 1024 * 1024
# Push rejections that must NEVER trigger a rebase retry (auth, policy, network).
_NON_RETRYABLE_MARKERS = (
    "authentication failed",
    "could not read username",
    "permission denied",
    "access denied",
    "401",
    "403",
    "protected branch",
    "pre-receive hook declined",
    "remote rejected",
    "unable to access",
    "could not resolve host",
    "connection refused",
    "connection timed out",
)
_NON_FF_MARKERS = ("non-fast-forward", "fetch first", "failed to push some refs")


class GitStoreError(RuntimeError):
    """A git operation failed in a way the caller should surface to the user."""


@dataclass(frozen=True)
class GitResult:
    returncode: int
    stdout: str
    stderr: str
    truncated: bool = False


def credential_helper(token_file: str) -> str:
    """Build the ``credential.helper`` value that reads the token file at invocation time."""
    quoted = shlex.quote(token_file)
    return f'!f() {{ echo username=x-access-token; echo "password=$(cat {quoted})"; }}; f'


class GitStore:
    """Manages one working clone and one asyncio.Lock per tenant."""

    def __init__(self, settings: Settings, tenants: list[Tenant]):
        self._workdir = Path(settings.workdir)
        self._seed_dir = Path(settings.seed_dir)
        workdir_resolved = self._workdir.resolve()
        seen_paths: dict[Path, str] = {}
        for tenant in tenants:
            repo = (self._workdir / tenant.client_id / "repo").resolve()
            if not repo.is_relative_to(workdir_resolved):
                raise ValueError(f"Tenant {tenant.client_id!r} clone path escapes SKILLS_WORKDIR.")
            if repo in seen_paths:
                raise ValueError(
                    f"Tenants {seen_paths[repo]!r} and {tenant.client_id!r} resolve to the same clone path."
                )
            seen_paths[repo] = tenant.client_id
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

    async def _run(self, args: list[str], cwd: Path, stdout_limit: int | None = None) -> GitResult:
        # start_new_session: git runs in its own process group so timeout/cancellation
        # can kill git AND its transport/helper children, not just the parent.
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(cwd),
            env=self._env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            if stdout_limit is None:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=GIT_TIMEOUT_SECONDS)
                truncated = False
            else:
                stdout_b, stderr_b, truncated = await asyncio.wait_for(
                    self._communicate_limited(proc, stdout_limit), timeout=GIT_TIMEOUT_SECONDS
                )
        except TimeoutError:
            await self._kill_group(proc)
            raise GitStoreError(
                f"git timed out after {GIT_TIMEOUT_SECONDS:.0f}s: {' '.join(args[:3])}"
            ) from None
        except asyncio.CancelledError:
            await self._kill_group(proc)
            raise
        return GitResult(
            proc.returncode or 0,
            stdout_b.decode("utf-8", "replace"),
            stderr_b.decode("utf-8", "replace"),
            truncated,
        )

    @staticmethod
    async def _communicate_limited(proc, limit: int) -> tuple[bytes, bytes, bool]:
        """Drain both pipes to EOF but keep at most `limit` stdout bytes in memory."""

        async def drain(stream, cap: int) -> tuple[bytes, bool]:
            buf = bytearray()
            overflow = False
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                room = cap - len(buf)
                if room > 0:
                    take = min(len(chunk), room)
                    buf.extend(chunk[:take])
                    overflow = overflow or take < len(chunk)
                else:
                    overflow = True
            return bytes(buf), overflow

        (stdout_b, truncated), (stderr_b, _) = await asyncio.gather(
            drain(proc.stdout, limit), drain(proc.stderr, STDERR_CAP_BYTES)
        )
        await proc.wait()
        return stdout_b, stderr_b, truncated

    @staticmethod
    async def _kill_group(proc) -> None:
        """SIGTERM the whole process group, escalate to SIGKILL, and reap."""
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
            return
        except TimeoutError:
            pass
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()

    async def _git(
        self,
        tenant: Tenant,
        *args: str,
        check: bool = True,
        cwd: Path | None = None,
        stdout_limit: int | None = None,
    ) -> GitResult:
        workdir = cwd if cwd is not None else self.repo_dir(tenant)
        result = await self._run(self._base_args(tenant) + list(args), workdir, stdout_limit=stdout_limit)
        if check and result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip()
            raise GitStoreError(f"git {' '.join(args)} failed: {detail}")
        return result

    @staticmethod
    def _split_z(text: str) -> list[str]:
        return [part for part in text.split("\0") if part]

    # -- startup / sync -----------------------------------------------------

    async def initialize(self, tenant: Tenant) -> None:
        """Clone (or verify and reuse) the tenant repo; seed it once iff the remote is empty."""
        repo = self.repo_dir(tenant)
        if (repo / ".git").exists():
            origin = await self._git(tenant, "remote", "get-url", "origin", check=False)
            if origin.returncode != 0 or origin.stdout.strip() != tenant.repo_url:
                # Existing clone points somewhere else (or is corrupt): rebuild it.
                shutil.rmtree(repo, ignore_errors=True)
        await self._ensure_clone(tenant)
        advertised = await self._ls_remote(tenant)
        if not advertised:
            # Zero advertised refs = truly empty remote (an interrupted local seed is
            # re-pushed here; a concurrent winner is adopted, never overwritten).
            await self._seed_empty(tenant)
        else:
            if f"refs/heads/{tenant.ref}" not in {name for _, name in advertised}:
                raise GitStoreError(
                    f"Remote for tenant {tenant.client_id!r} has commits but no branch {tenant.ref!r}; "
                    "refusing to serve a different branch. Fix the tenant ref."
                )
            await self.sync(tenant, force=True)
        self._last_sync[tenant.client_id] = time.monotonic()

    async def initialize_all(self) -> None:
        for tenant in self._tenants.values():
            await self.initialize(tenant)

    async def _ensure_clone(self, tenant: Tenant) -> None:
        repo = self.repo_dir(tenant)
        if (repo / ".git").exists():
            return
        repo.parent.mkdir(parents=True, exist_ok=True)
        await self._git(tenant, "clone", tenant.repo_url, str(repo), cwd=repo.parent)

    async def _ls_remote(self, tenant: Tenant) -> list[tuple[str, str]]:
        result = await self._git(tenant, "ls-remote", "origin")
        refs: list[tuple[str, str]] = []
        for line in result.stdout.splitlines():
            sha, _, name = line.partition("\t")
            if sha and name:
                refs.append((sha, name))
        return refs

    async def _seed_empty(self, tenant: Tenant) -> None:
        """Seed a truly empty remote; if a concurrent seed/human won, adopt theirs."""
        repo = self.repo_dir(tenant)
        await self._git(tenant, "symbolic-ref", "HEAD", f"refs/heads/{tenant.ref}")
        seed = self._seed_dir / tenant.client_id
        if seed.is_dir():
            shutil.copytree(seed, repo, dirs_exist_ok=True)
            await self._git(tenant, "add", "-A")
            staged = await self._git(tenant, "diff", "--cached", "--name-only")
            if staged.stdout.strip():
                await self._git(tenant, "commit", "-m", "seed: initial skills")
        if await self.head_sha(tenant) is None:
            return
        push = await self._git(tenant, "push", "-u", "origin", tenant.ref, check=False)
        if push.returncode != 0:
            await self._git(tenant, "fetch", "--prune", "origin")
            remote = await self._git(tenant, "rev-parse", "--verify", f"origin/{tenant.ref}", check=False)
            if remote.returncode != 0:
                detail = push.stderr.strip() or push.stdout.strip()
                raise GitStoreError(f"Seed push rejected and origin/{tenant.ref} is missing: {detail}")
            await self._git(tenant, "reset", "--hard", f"origin/{tenant.ref}")
            await self._git(tenant, "clean", "-fd")

    async def sync(self, tenant: Tenant, force: bool = False) -> None:
        """Fetch --prune and hard-reset the clone to origin/<ref>, debounced for reads."""
        now = time.monotonic()
        last = self._last_sync.get(tenant.client_id)
        if not force and last is not None and now - last < SYNC_DEBOUNCE_SECONDS:
            return
        await self._ensure_clone(tenant)
        await self._abort_rebase(tenant)
        await self._git(tenant, "fetch", "--prune", "origin")
        remote = await self._git(tenant, "rev-parse", "--verify", f"origin/{tenant.ref}", check=False)
        if remote.returncode == 0:
            # Point HEAD at the EXACT configured branch, hard-reset it and the worktree
            # to the remote tip, and drop untracked leftovers. No merge semantics.
            await self._git(tenant, "symbolic-ref", "HEAD", f"refs/heads/{tenant.ref}")
            await self._git(tenant, "reset", "--hard", f"origin/{tenant.ref}")
            await self._git(tenant, "clean", "-fd")
        else:
            advertised = await self._ls_remote(tenant)
            if advertised:
                raise GitStoreError(
                    f"Remote for tenant {tenant.client_id!r} has no branch {tenant.ref!r}; "
                    "refusing to serve a different branch."
                )
            # Truly empty remote: drop stale local state, leave an unborn configured branch.
            await self._git(tenant, "update-ref", "-d", "HEAD", check=False)
            await self._git(tenant, "read-tree", "--empty", check=False)
            await self._git(tenant, "clean", "-fd")
            await self._git(tenant, "symbolic-ref", "HEAD", f"refs/heads/{tenant.ref}")
        self._last_sync[tenant.client_id] = time.monotonic()

    # -- filesystem helpers (working clone) ---------------------------------

    def _safe_target(self, tenant: Tenant, relpath: str, confine: str | None = None) -> Path:
        """Resolve a repo-relative path, lstat-checking EVERY component for symlinks first."""
        repo = self.repo_dir(tenant)
        current = self._workdir
        for part in (tenant.client_id, "repo"):
            current = current / part
            if current.is_symlink():
                raise GitStoreError(f"refusing to traverse symlink component {part!r} in the clone path")
        parts: list[str] = []
        if confine:
            parts.extend(PurePosixPath(confine).parts)
        parts.extend(PurePosixPath(relpath).parts)
        current = repo
        for part in parts:
            if part == "..":
                raise GitStoreError(f"path {relpath!r} escapes its allowed directory")
            if part == ".git":
                raise GitStoreError("refusing to traverse the .git directory")
            if part in (".", ""):
                continue
            current = current / part
            try:
                mode = current.lstat().st_mode
            except FileNotFoundError:
                break  # does not exist yet (writes create it); nothing deeper can exist
            except OSError as exc:
                raise GitStoreError(f"cannot inspect {relpath!r}: {exc}") from None
            if stat.S_ISLNK(mode):
                raise GitStoreError(f"refusing to traverse symlink component {part!r} in {relpath!r}")
        resolved_repo = repo.resolve()
        base = (repo / confine).resolve() if confine else resolved_repo
        if not base.is_relative_to(resolved_repo):
            raise GitStoreError(f"directory {confine!r} escapes the repository")
        resolved = (repo / relpath).resolve()
        if not resolved.is_relative_to(base):
            raise GitStoreError(f"path {relpath!r} escapes its allowed directory")
        return resolved

    def exists(self, tenant: Tenant, relpath: str) -> bool:
        try:
            target = self._safe_target(tenant, relpath)
        except GitStoreError:
            return False
        return target.is_file()

    def read_bytes(self, tenant: Tenant, relpath: str, confine: str | None = None) -> bytes:
        target = self._safe_target(tenant, relpath, confine)
        try:
            info = target.lstat()
        except OSError:
            raise GitStoreError(f"{relpath} not found") from None
        if not stat.S_ISREG(info.st_mode):
            raise GitStoreError(f"{relpath} not found")
        if info.st_size > MAX_RESOURCE_BYTES:
            raise GitStoreError(f"{relpath} exceeds {MAX_RESOURCE_BYTES} bytes.")
        try:
            return target.read_bytes()
        except OSError as exc:
            raise GitStoreError(f"cannot read {relpath}: {exc}") from None

    def root_entries(self, tenant: Tenant) -> list[str]:
        repo = self.repo_dir(tenant)
        if not repo.is_dir():
            return []
        return sorted(
            p.name for p in repo.iterdir() if p.name != ".git" and p.is_dir() and not p.is_symlink()
        )

    def remove_dir(self, tenant: Tenant, reldir: str) -> None:
        """Remove a skill directory: must be a strict, non-symlink child of the repo root."""
        repo = self.repo_dir(tenant).resolve()
        target = self._safe_target(tenant, reldir)
        if target == repo or target.parent != repo:
            raise GitStoreError(f"refusing to remove {reldir!r}: not a direct skill directory")
        if target.is_symlink():
            raise GitStoreError(f"refusing to remove symlinked directory {reldir!r}")
        if target.is_dir():
            try:
                shutil.rmtree(target)
            except OSError as exc:
                raise GitStoreError(f"cannot remove {reldir!r}: {exc}") from None

    def list_files(self, tenant: Tenant, reldir: str) -> list[str]:
        """Regular files under reldir (relative to it), skipping symlinks and .git."""
        base = self._safe_target(tenant, reldir)
        if not base.is_dir():
            return []
        found: list[str] = []
        for root, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = [d for d in dirs if d != ".git" and not (Path(root) / d).is_symlink()]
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

        Returns the full commit SHA actually pushed. A no-op change set returns the
        current HEAD without creating a commit. On ANY failure (including cancellation)
        the clone is restored to verified remote state before the exception propagates;
        the sync-fresh mark is set only after a successful publish.
        """
        repo = self.repo_dir(tenant)
        self._last_sync.pop(tenant.client_id, None)
        try:
            base = await self.head_sha(tenant)
            try:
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
            except (OSError, UnicodeError) as exc:
                raise GitStoreError(f"cannot apply changes to {pathspec!r}: {exc}") from None
            await self._git(tenant, "add", "-A", "--", pathspec)
            staged = self._split_z((await self._git(tenant, "diff", "--cached", "--name-only", "-z")).stdout)
            if not staged:
                if base is None:
                    raise GitStoreError("repository has no commits")
                return base
            for path in staged:
                if path != pathspec and not path.startswith(pathspec + "/"):
                    raise GitStoreError(f"staged path {path!r} is outside skill directory {pathspec!r}")
            await self._git(tenant, "commit", "-m", message)
            head = await self.head_sha(tenant)
            if head is None:
                raise GitStoreError("repository has no commits after commit")
            if base is None:
                committed = self._split_z(
                    (await self._git(tenant, "ls-tree", "-r", "--name-only", "-z", "HEAD")).stdout
                )
            else:
                committed = self._split_z(
                    (await self._git(tenant, "diff", "--name-only", "--no-renames", "-z", base, head)).stdout
                )
            if set(committed) != set(staged):
                raise GitStoreError("committed tree does not match the intended change set")
            status = await self._git(tenant, "status", "--porcelain")
            if status.stdout.strip():
                raise GitStoreError("worktree is not clean after commit")
            await self._push_with_retry(tenant, base, pathspec)
            head = await self.head_sha(tenant)  # a rebase retry may have rewritten the SHA
            if head is None:
                raise GitStoreError("repository has no commits after push")
            tip = await self._git(tenant, "rev-parse", "--verify", f"origin/{tenant.ref}")
            if tip.stdout.strip() != head:
                raise GitStoreError("published remote tip does not match the committed HEAD")
            self._last_sync[tenant.client_id] = time.monotonic()
            return head
        except BaseException:
            await self._restore_verified_state(tenant)
            raise

    @staticmethod
    def _prune_empty_dirs(start: Path, stop: Path) -> None:
        current = start
        while current != stop and current.is_dir() and not any(current.iterdir()):
            current.rmdir()
            current = current.parent

    async def _push_with_retry(self, tenant: Tenant, base: str | None, pathspec: str) -> None:
        """Push; retry a non-fast-forward ONLY when the remote change is disjoint.

        A change to the SAME skill on the new remote tip is a conflict (two writers
        from one version must never auto-merge into duplicate version integers).
        Auth/policy/network rejections never trigger a rebase.
        """
        for attempt in range(PUSH_ATTEMPTS):
            push = await self._git(tenant, "push", "origin", f"HEAD:{tenant.ref}", check=False)
            if push.returncode == 0:
                return
            detail = push.stderr.strip() or push.stdout.strip()
            low = detail.lower()
            if any(marker in low for marker in _NON_RETRYABLE_MARKERS):
                raise GitStoreError(f"Push rejected by the remote (authentication or policy): {detail}")
            if not any(marker in low for marker in _NON_FF_MARKERS):
                raise GitStoreError(f"Push failed: {detail}")
            if attempt == PUSH_ATTEMPTS - 1:
                break
            await self._git(tenant, "fetch", "--prune", "origin")
            remote = await self._git(tenant, "rev-parse", "--verify", f"origin/{tenant.ref}", check=False)
            if remote.returncode != 0:
                raise GitStoreError(f"Push rejected and origin/{tenant.ref} is missing; cannot retry.")
            tip = remote.stdout.strip()
            if base is None:
                changed = self._split_z(
                    (await self._git(tenant, "ls-tree", "-r", "--name-only", "-z", tip)).stdout
                )
            else:
                changed = self._split_z(
                    (await self._git(tenant, "diff", "--name-only", "--no-renames", "-z", base, tip)).stdout
                )
            if any(path == pathspec or path.startswith(pathspec + "/") for path in changed):
                raise GitStoreError(
                    "A concurrent change to the same skill landed on the remote; the write was "
                    "rolled back. Re-read the skill and retry."
                )
            rebase = await self._git(tenant, "rebase", tip, check=False)
            if rebase.returncode != 0:
                await self._abort_rebase(tenant)
                raise GitStoreError(
                    "A concurrent human edit conflicted with the change; the write was rolled back. "
                    "Re-read the skill and retry."
                )
        raise GitStoreError(f"Could not push to origin/{tenant.ref} after {PUSH_ATTEMPTS} attempts.")

    async def _abort_rebase(self, tenant: Tenant) -> None:
        repo = self.repo_dir(tenant)
        if (repo / ".git" / "rebase-merge").exists() or (repo / ".git" / "rebase-apply").exists():
            await self._git(tenant, "rebase", "--abort", check=False)

    async def _restore_verified_state(self, tenant: Tenant) -> None:
        """Return the clone to verified remote state after a failed write.

        If the remote cannot be reached/verified, invalidate the clone entirely so the
        next use rebuilds it; a dirty or failed state is never left behind.
        """
        self._last_sync.pop(tenant.client_id, None)
        repo = self.repo_dir(tenant)
        try:
            await self._abort_rebase(tenant)
            await self._git(tenant, "fetch", "--prune", "origin")
            remote = await self._git(tenant, "rev-parse", "--verify", f"origin/{tenant.ref}", check=False)
            if remote.returncode == 0:
                await self._git(tenant, "symbolic-ref", "HEAD", f"refs/heads/{tenant.ref}")
                await self._git(tenant, "reset", "--hard", f"origin/{tenant.ref}")
                await self._git(tenant, "clean", "-fd")
            else:
                await self._git(tenant, "update-ref", "-d", "HEAD", check=False)
                await self._git(tenant, "read-tree", "--empty", check=False)
                await self._git(tenant, "clean", "-fd")
                await self._git(tenant, "symbolic-ref", "HEAD", f"refs/heads/{tenant.ref}")
        except (GitStoreError, OSError):
            shutil.rmtree(repo, ignore_errors=True)

    # -- reads / history ----------------------------------------------------

    async def head_sha(self, tenant: Tenant) -> str | None:
        result = await self._git(tenant, "rev-parse", "HEAD", check=False)
        return result.stdout.strip() if result.returncode == 0 else None

    async def resolve_commit(self, tenant: Tenant, rev: str) -> str:
        """Resolve a hex SHA to a full commit that is an ancestor of the published tip."""
        validate_version(rev)
        result = await self._git(tenant, "rev-parse", "--verify", f"{rev}^{{commit}}", check=False)
        if result.returncode != 0:
            raise GitStoreError(f"Unknown version {rev!r} for this repository.")
        sha = result.stdout.strip()
        ancestor = await self._git(
            tenant, "merge-base", "--is-ancestor", sha, f"origin/{tenant.ref}", check=False
        )
        if ancestor.returncode != 0:
            raise GitStoreError(f"Version {rev!r} is not part of the published remote history.")
        return sha

    async def log(self, tenant: Tenant, path: str, limit: int) -> list[dict[str, str]]:
        result = await self._git(
            tenant,
            "log",
            "--format=%H%x00%aI%x00%an%x00%s",
            f"--max-count={limit}",
            "--",
            path,
            check=False,
            stdout_limit=LOG_CAP_BYTES,
        )
        if result.returncode != 0:
            if await self.head_sha(tenant) is None:
                return []  # unborn branch: no history yet, not an error
            raise GitStoreError(f"git log failed: {result.stderr.strip()}")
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
        result = await self._git(
            tenant, "show", f"{sha}:{relpath}", check=False, stdout_limit=MAX_SKILL_MD_BYTES
        )
        if result.returncode != 0:
            raise GitStoreError(f"{relpath} not found at commit {sha[:12]}")
        if result.truncated:
            raise GitStoreError(f"{relpath} at commit {sha[:12]} exceeds {MAX_SKILL_MD_BYTES} bytes.")
        return result.stdout

    async def ls_tree(self, tenant: Tenant, sha: str, reldir: str) -> list[str]:
        """Regular-file paths under reldir at sha; symlink (120000) entries are filtered."""
        result = await self._git(
            tenant, "ls-tree", "-r", "-z", sha, "--", reldir, stdout_limit=TREE_CAP_BYTES
        )
        paths: list[str] = []
        for entry in result.stdout.split("\0"):
            if not entry:
                continue
            meta, _, path = entry.partition("\t")
            mode = meta.split(" ", 1)[0]
            if mode not in ("100644", "100755"):
                continue
            paths.append(path)
        return paths

    async def diff(self, tenant: Tenant, from_sha: str, to_sha: str, reldir: str) -> str:
        limit = MAX_DIFF_BYTES - len(DIFF_TRUNCATION_MARKER.encode("utf-8"))
        result = await self._git(tenant, "diff", from_sha, to_sha, "--", reldir, stdout_limit=limit)
        return result.stdout + DIFF_TRUNCATION_MARKER if result.truncated else result.stdout
