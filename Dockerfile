# syntax=docker/dockerfile:1

FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
WORKDIR /app

COPY pyproject.toml uv.lock ./
COPY README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

FROM python:3.13-slim-bookworm AS runtime

LABEL org.opencontainers.image.title="skills-mcp" \
      org.opencontainers.image.description="Git-backed, multi-tenant skills MCP server for kagent agents" \
      org.opencontainers.image.source="https://github.com/mirceanton/skills-mcp"

# git is required at runtime: the service clones, pulls, commits and pushes tenant repos.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    GIT_CONFIG_NOSYSTEM=1 \
    SKILLS_SEED_DIR=/app/seed
WORKDIR /app

COPY --from=builder --chown=1000:1000 /app/.venv /app/.venv
COPY --chown=1000:1000 seed ./seed
USER 1000:1000

# Verify the runtime interpreter can load the installed application and dependencies.
RUN python -c "import skills_mcp.server"

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\", \"8080\")}/healthz', timeout=2).read()"

ENTRYPOINT ["skills-mcp"]
