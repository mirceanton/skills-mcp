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

Validation: `name` matches `^[a-z0-9][a-z0-9-]{0,63}$`; resource paths are relative, confined to the skill dir, no `..`, no absolute paths, no escaping symlinks. Size caps: `SKILL.md` ≤ 64 KiB, a resource ≤ 256 KiB, `description` ≤ 1024 chars, diff output ≤ 64 KiB (truncated with a marker).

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

Tenant registry (a non-empty list; unique `client_id`, `https` `repo_url`, absolute `token_file`, `ref` defaults to `main`):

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

## Git behaviour

- **Startup:** clone every tenant. If the remote is empty and `seed/{client_id}/` exists, copy the seed in and make one initial commit (`seed: initial skills`). Seeding is idempotent — only when the repo has zero commits; existing content is never overwritten.
- **Reads:** sync first (`fetch` + hard reset to `origin/<ref>`), debounced per tenant (skip if the last sync was < 5 s ago). The working clone is a cache.
- **Writes:** per-tenant `asyncio.Lock`; sync → apply → add → commit → push. A rejected push is retried with `pull --rebase` (up to 3 attempts); a rebase conflict is aborted and reported as a human-edit conflict. Commit identity is `{client_id} via skills-mcp <{client_id}@skills-mcp.local>`.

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
