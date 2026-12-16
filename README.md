# skills-mcp

A Git-backed, multi-tenant **skills** MCP server for [kagent](https://github.com/kagent-dev/kagent) agents. Each agent (tenant) owns a private GitHub content repository of skills (`SKILL.md` + resource files). This service is the sole manager of each repo: it clones on start, pulls before reads, and atomically commits + pushes on writes. Git provides versioning/history; GitHub is the human review UI. One shared deployment serves all tenants.

The tenant is resolved from the caller's Keycloak JWT `azp` claim. AgentGateway validates the JWT, authorizes the tool call on realm roles, and **forwards** the caller's `Authorization` header (`backend.auth.passthrough`); this server re-verifies the token on every tool call.

## Tools

All tools resolve the tenant from the forwarded Bearer token and return structured output. Reads are annotated `readOnlyHint`; writes carry appropriate `destructiveHint`/`idempotentHint`. User-facing failures are `ToolError`s.

- `list_skills()` — every skill's `{name, description, version}` plus the repo commit.
- `get_skill(name)` — full `SKILL.md` text, front matter, resource paths and commit.
- `read_skill_resource(name, path)` — a text resource's content (binary rejected).
- `write_skill(name, description, content, rationale?)` — create/update. `content` is the markdown **body**; the server owns the front matter and auto-increments `version`. Returns `{name, version, commit}`.
- `write_skill_resource(name, path, content, rationale?)` — create/update a resource in an existing skill.
- `delete_skill(name, rationale?)` — remove the whole skill directory.
- `list_skill_versions(name, limit?)` — commit history `{commit, date, author, message}`.
- `get_skill_version(name, version)` — content + resources at a commit (full or short SHA).
- `diff_skill(name, from_version, to_version="HEAD")` — capped unified diff restricted to the skill dir.

The full commit SHA is the version id. Commit messages are `<tool>: <skill> — <rationale or summary>`.

## Skill format

One directory per skill at the repo root: `<name>/SKILL.md` plus optional resource files (nested relative paths allowed). `SKILL.md` is YAML front matter (`name`, `description`, integer `version`) followed by a markdown body. The **server** writes/updates the front matter; `write_skill` takes only the body.

Validation: `name` matches `^[a-z0-9][a-z0-9-]{0,63}$` (fullmatch); resource paths are relative, confined to the skill dir, no `..`, no absolute paths, no NULs, no escaping symlinks. Writes apply the same text/binary rules as reads, and rendered front matter must round-trip exactly. Size caps: `SKILL.md` ≤ 64 KiB, a resource ≤ 256 KiB, `description` ≤ 1024 chars, diff output ≤ 64 KiB **including** the truncation marker. Version parameters are hex commit SHAs (4–40 chars); only `diff_skill`'s `to_version` may be `HEAD`.

## Configuration

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `SKILLS_TENANTS_FILE` | — | Path to a JSON tenant registry (wins over inline). |
| `SKILLS_TENANTS_JSON` | — | Inline JSON tenant registry. |
| `SKILLS_WORKDIR` | `/data/skills` | Per-tenant working clones at `{workdir}/{client_id}/repo`. |
| `SKILLS_OIDC_ISSUER` | `https://auth.home.mirceanton.com/realms/Homelab` | Keycloak issuer (JWKS + `iss` check). |
| `SKILLS_OIDC_AUDIENCE` | `agentgateway` | Expected JWT `aud`. |
| `SKILLS_SEED_DIR` | `<repo>/seed` (dev) / `/app/seed` (image) | Seed content copied into empty repos. |
| `HOST` | `0.0.0.0` | Bind address. |
| `PORT` | `8080` | HTTP port. |
| `LOG_LEVEL` | `INFO` | Logging verbosity. |

Tenant registry (a non-empty list; `client_id` matches `^[a-z0-9][a-z0-9-]{0,63}$` so it is a safe single path component; `https` `repo_url` without embedded credentials, unique per canonical repo identity — host case, trailing `/` and `.git` are normalized; absolute `token_file`; `ref` defaults to `main`):

```json
[
  {
    "client_id": "kagent-maker",
    "repo_url": "https://github.com/mirceanton/maker-skills.git",
    "token_file": "/var/run/secrets/skills/kagent-maker/token",
    "ref": "main"
  }
]
```

The `token_file` is read **fresh on every git invocation** via a shell credential helper, so ESO-rotated short-lived tokens work automatically. The token never appears in argv, the remote URL, or `.git/config`.

## Authentication

Every tool call re-verifies the forwarded Bearer token: RS256 only, against the realm JWKS, checking `iss`, `aud`, and requiring `exp` and `azp`. The JWK set is cached for a bounded 300 s TTL (retired keys stop being trusted within that window); JWKS fetches use a 10 s timeout and run in a worker thread under a concurrency bound, so a cold or refreshing cache never blocks the event loop or other tenants. Verification failures return a generic error to the caller; diagnostics are logged server-side. The `azp` claim selects the tenant; unknown callers are refused without enumerating configured tenants.

## Git behaviour

- **Startup:** clone every tenant (an existing clone is reused only if its `origin` URL matches the configured `repo_url`; otherwise it is rebuilt). Emptiness is decided by `git ls-remote`: zero advertised refs → seed from `seed/{client_id}/` with one initial commit (`seed: initial skills`); a rejected seed push adopts the concurrent winner, never overwrites it. A non-empty remote missing the configured `ref` is a startup error, not a fallback to another branch.
- **Reads:** sync first (`fetch --prune` + hard reset to the exact `origin/<ref>` + clean), debounced per tenant (skip if the last sync was < 5 s ago). The working clone is a cache.
- **Writes:** per-tenant `asyncio.Lock`; sync → apply → scoped add → commit → push, verifying the committed tree matches the intended change set. A non-fast-forward push is retried (up to 3 attempts) **only** when the remote change is disjoint from the written skill; a concurrent change to the same skill is reported as a conflict, never auto-merged. Auth/policy rejections are never retried. On any failure (including cancellation/timeout) the clone is restored to verified remote state before the lock is released, and the sync-fresh mark is set only after a successful publish. Git runs in its own process group so timeouts/cancellation kill transport children too. Commit identity is `{client_id} via skills-mcp <{client_id}@skills-mcp.local>`.
- **History:** `get_skill_version`/`diff_skill` only serve commits that are ancestors of the published remote tip; historical resource listings filter symlink entries.

## Run

With [uv](https://docs.astral.sh/uv/):

```sh
uv sync
SKILLS_TENANTS_JSON='[{"client_id":"kagent-maker","repo_url":"https://github.com/mirceanton/maker-skills.git","token_file":"/path/to/token"}]' \
  uv run skills-mcp
```

With Docker:

```sh
docker build -t skills-mcp .
docker run --rm -p 8080:8080 \
  -e SKILLS_TENANTS_FILE=/etc/skills/tenants.json \
  -v /etc/skills:/etc/skills:ro -v skills-data:/data/skills \
  ghcr.io/mirceanton/skills-mcp
```

Health check: `GET /healthz`. MCP endpoint: `POST /mcp` (stateless streamable-HTTP).

## Development

```sh
uv sync
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
mise exec -- actionlint
```

Tests run fully offline against local bare repositories and a locally generated RSA key.
