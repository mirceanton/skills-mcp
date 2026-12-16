"""MCP server exposing Git-backed, multi-tenant skill management tools."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Annotated

import starlette.requests
import starlette.responses
import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from .auth import TokenVerifier, Verifier, resolve_tenant
from .config import Settings, Tenant, load_settings, load_tenants
from .gitstore import GitStore, GitStoreError
from .skills import (
    SkillError,
    cap_diff,
    check_resource_size,
    check_skill_md_size,
    check_text,
    decode_text,
    parse_skill_md,
    render_skill_md,
    validate_description,
    validate_name,
    validate_resource_path,
    validate_round_trip,
)

logger = logging.getLogger(__name__)

INSTRUCTIONS = (
    "Manage the caller's private skills repository. Each skill is a directory with a "
    "server-managed SKILL.md (YAML front matter + markdown body) and optional text resources. "
    "write_skill takes the markdown body only; the server owns name/description/version and "
    "auto-increments version on change. Every write is committed and pushed; use "
    "list_skill_versions / get_skill_version / diff_skill to inspect history. The tenant is "
    "resolved from the forwarded Bearer token's azp claim."
)

READ = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
WRITE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
DELETE = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False
)


def create_server(
    settings: Settings,
    tenants: list[Tenant],
    verifier: Verifier | None = None,
    store: GitStore | None = None,
) -> MCPServer:
    """Create the configured server. verifier and store are injectable for tests."""
    tenants_by_id = {t.client_id: t for t in tenants}
    verifier = verifier if verifier is not None else TokenVerifier(settings.issuer, settings.audience)
    store = store if store is not None else GitStore(settings, tenants)
    server = MCPServer(name="skills", instructions=INSTRUCTIONS)

    async def tenant_of(ctx: Context) -> Tenant:
        return await resolve_tenant(ctx.headers, verifier, tenants_by_id)

    @server.tool(
        name="list_skills",
        description="List all skills in the caller's repository with name, description and version.",
        annotations=READ,
        structured_output=True,
    )
    async def list_skills(ctx: Context) -> dict[str, object]:
        """Return every skill's front matter summary plus the current repo commit."""
        tenant = await tenant_of(ctx)
        try:
            async with store.lock(tenant):
                await store.sync(tenant)
                skills: list[dict[str, object]] = []
                for entry in store.root_entries(tenant):
                    skill_md = f"{entry}/SKILL.md"
                    if not store.exists(tenant, skill_md):
                        continue
                    text = decode_text(store.read_bytes(tenant, skill_md, confine=entry), skill_md)
                    meta, _ = parse_skill_md(text, skill=entry)
                    skills.append(
                        {"name": meta["name"], "description": meta["description"], "version": meta["version"]}
                    )
                commit = await store.head_sha(tenant)
                return {"skills": skills, "commit": commit or ""}
        except (SkillError, GitStoreError) as exc:
            raise ToolError(str(exc)) from None

    @server.tool(
        name="get_skill",
        description="Get a skill's full SKILL.md text, front matter, resource paths and current commit.",
        annotations=READ,
        structured_output=True,
    )
    async def get_skill(name: str, ctx: Context) -> dict[str, object]:
        """Return the skill's metadata, full content, resource list and commit."""
        tenant = await tenant_of(ctx)
        try:
            validate_name(name)
            async with store.lock(tenant):
                await store.sync(tenant)
                skill_md = f"{name}/SKILL.md"
                if not store.exists(tenant, skill_md):
                    raise SkillError(f"Skill {name!r} not found.")
                text = decode_text(store.read_bytes(tenant, skill_md, confine=name), skill_md)
                meta, _ = parse_skill_md(text, skill=name)
                resources = [p for p in store.list_files(tenant, name) if p != "SKILL.md"]
                commit = await store.head_sha(tenant)
                return {
                    "name": meta["name"],
                    "description": meta["description"],
                    "version": meta["version"],
                    "content": text,
                    "resources": resources,
                    "commit": commit or "",
                }
        except (SkillError, GitStoreError) as exc:
            raise ToolError(str(exc)) from None

    @server.tool(
        name="read_skill_resource",
        description="Read a text resource file from a skill. Binary files are rejected.",
        annotations=READ,
        structured_output=True,
    )
    async def read_skill_resource(name: str, path: str, ctx: Context) -> dict[str, object]:
        """Return the resource's text content and the current commit."""
        tenant = await tenant_of(ctx)
        try:
            validate_name(name)
            rel = validate_resource_path(path)
            async with store.lock(tenant):
                await store.sync(tenant)
                if not store.exists(tenant, f"{name}/SKILL.md"):
                    raise SkillError(f"Skill {name!r} not found.")
                relpath = f"{name}/{rel}"
                content = decode_text(store.read_bytes(tenant, relpath, confine=name), relpath)
                commit = await store.head_sha(tenant)
                return {"name": name, "path": rel, "content": content, "commit": commit or ""}
        except (SkillError, GitStoreError) as exc:
            raise ToolError(str(exc)) from None

    @server.tool(
        name="write_skill",
        description=(
            "Create or update a skill. content is the markdown BODY only; the server writes the "
            "YAML front matter (name/description) and auto-increments version. Commits and pushes."
        ),
        annotations=WRITE,
        structured_output=True,
    )
    async def write_skill(
        name: str,
        description: str,
        content: Annotated[
            str, Field(description="Markdown body of SKILL.md (front matter is server-managed).")
        ],
        ctx: Context,
        rationale: str = "",
    ) -> dict[str, object]:
        """Return the skill name, new version and the pushed commit SHA."""
        tenant = await tenant_of(ctx)
        try:
            validate_name(name)
            validate_description(description)
            check_text(content, "content")
            async with store.lock(tenant):
                await store.sync(tenant, force=True)
                skill_md = f"{name}/SKILL.md"
                existing: tuple[str, str, str] | None = None
                version = 0
                if store.exists(tenant, skill_md):
                    text = decode_text(store.read_bytes(tenant, skill_md, confine=name), skill_md)
                    meta, body = parse_skill_md(text, skill=name)
                    existing = (meta["name"], meta["description"], body)
                    version = meta["version"]
                if existing == (name, description, content):
                    commit = await store.head_sha(tenant)
                    return {"name": name, "version": version, "commit": commit or ""}
                version += 1
                new_text = render_skill_md(name, description, version, content)
                check_skill_md_size(new_text)
                validate_round_trip(name, description, version, content, new_text)
                summary = rationale.strip() or ("create skill" if existing is None else "update skill")
                message = f"write_skill: {name} — {summary}"
                commit = await store.commit_changes(tenant, {skill_md: new_text}, message, pathspec=name)
                return {"name": name, "version": version, "commit": commit}
        except (SkillError, GitStoreError) as exc:
            raise ToolError(str(exc)) from None

    @server.tool(
        name="write_skill_resource",
        description="Create or update a text resource file in an existing skill. Commits and pushes.",
        annotations=WRITE,
        structured_output=True,
    )
    async def write_skill_resource(
        name: str,
        path: str,
        content: str,
        ctx: Context,
        rationale: str = "",
    ) -> dict[str, object]:
        """Return the skill name, resource path and the pushed commit SHA."""
        tenant = await tenant_of(ctx)
        try:
            validate_name(name)
            rel = validate_resource_path(path)
            check_text(content, f"resource {rel}")
            check_resource_size(content)
            async with store.lock(tenant):
                await store.sync(tenant, force=True)
                if not store.exists(tenant, f"{name}/SKILL.md"):
                    raise SkillError(f"Skill {name!r} must exist before writing resources.")
                relpath = f"{name}/{rel}"
                summary = rationale.strip() or f"update resource {rel}"
                message = f"write_skill_resource: {name} — {summary}"
                commit = await store.commit_changes(tenant, {relpath: content}, message, pathspec=name)
                return {"name": name, "path": rel, "commit": commit}
        except (SkillError, GitStoreError) as exc:
            raise ToolError(str(exc)) from None

    @server.tool(
        name="delete_skill",
        description="Delete a skill and all of its files. Commits and pushes.",
        annotations=DELETE,
        structured_output=True,
    )
    async def delete_skill(name: str, ctx: Context, rationale: str = "") -> dict[str, object]:
        """Return the skill name and the pushed commit SHA."""
        tenant = await tenant_of(ctx)
        try:
            validate_name(name)
            async with store.lock(tenant):
                await store.sync(tenant, force=True)
                if not store.exists(tenant, f"{name}/SKILL.md"):
                    raise SkillError(f"Skill {name!r} not found.")
                store.remove_dir(tenant, name)
                summary = rationale.strip() or "delete skill"
                message = f"delete_skill: {name} — {summary}"
                commit = await store.commit_changes(tenant, {}, message, pathspec=name)
                return {"name": name, "commit": commit}
        except (SkillError, GitStoreError) as exc:
            raise ToolError(str(exc)) from None

    @server.tool(
        name="list_skill_versions",
        description="List a skill's commit history (newest first): commit, date, author, message.",
        annotations=READ,
        structured_output=True,
    )
    async def list_skill_versions(name: str, ctx: Context, limit: int = 20) -> dict[str, object]:
        """Return up to limit history entries for the skill directory."""
        tenant = await tenant_of(ctx)
        try:
            validate_name(name)
            if not 1 <= limit <= 1000:
                raise SkillError("limit must be between 1 and 1000.")
            async with store.lock(tenant):
                await store.sync(tenant)
                versions = await store.log(tenant, name, limit)
                return {"name": name, "versions": versions}
        except (SkillError, GitStoreError) as exc:
            raise ToolError(str(exc)) from None

    @server.tool(
        name="get_skill_version",
        description=(
            "Get a skill's SKILL.md content and resource list at a specific commit (full or short SHA)."
        ),
        annotations=READ,
        structured_output=True,
    )
    async def get_skill_version(name: str, version: str, ctx: Context) -> dict[str, object]:
        """Return the skill content and resources as of the given commit."""
        tenant = await tenant_of(ctx)
        try:
            validate_name(name)
            async with store.lock(tenant):
                await store.sync(tenant)
                sha = await store.resolve_commit(tenant, version)
                skill_md = f"{name}/SKILL.md"
                content = await store.show_file(tenant, sha, skill_md)
                parse_skill_md(content, skill=name)
                paths = await store.ls_tree(tenant, sha, name)
                prefix = f"{name}/"
                resources = [p[len(prefix) :] for p in paths if p.startswith(prefix) and p != skill_md]
                return {"name": name, "commit": sha, "content": content, "resources": resources}
        except (SkillError, GitStoreError) as exc:
            raise ToolError(str(exc)) from None

    @server.tool(
        name="diff_skill",
        description=(
            "Unified diff of a skill directory between two commits (defaults to HEAD). Output is capped."
        ),
        annotations=READ,
        structured_output=True,
    )
    async def diff_skill(
        name: str, from_version: str, ctx: Context, to_version: str = "HEAD"
    ) -> dict[str, object]:
        """Return the capped unified diff restricted to the skill directory."""
        tenant = await tenant_of(ctx)
        try:
            validate_name(name)
            async with store.lock(tenant):
                await store.sync(tenant)
                from_sha = await store.resolve_commit(tenant, from_version)
                if to_version == "HEAD":
                    head = await store.head_sha(tenant)
                    if head is None:
                        raise SkillError("repository has no commits")
                    to_sha = head
                else:
                    to_sha = await store.resolve_commit(tenant, to_version)
                raw = await store.diff(tenant, from_sha, to_sha, name)
                return {"name": name, "from": from_sha, "to": to_sha, "diff": cap_diff(raw)}
        except (SkillError, GitStoreError) as exc:
            raise ToolError(str(exc)) from None

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(request: starlette.requests.Request) -> starlette.responses.Response:
        """Return a JSON health check payload."""
        return starlette.responses.JSONResponse({"status": "ok"})

    return server


def create_app(
    settings: Settings,
    tenants: list[Tenant],
    verifier: Verifier | None = None,
    store: GitStore | None = None,
):
    """Build the stateless streamable-HTTP Starlette app."""
    return create_server(settings, tenants, verifier, store).streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True, host=settings.host
    )


def main() -> None:
    """Load config, clone/seed every tenant, then start the HTTP server."""
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    settings = load_settings()
    tenants = load_tenants()
    store = GitStore(settings, tenants)
    asyncio.run(store.initialize_all())
    uvicorn.run(create_app(settings, tenants, store=store), host=settings.host, port=settings.port)
