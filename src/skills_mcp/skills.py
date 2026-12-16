"""Skill format validation and YAML front matter handling (no git, no I/O)."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

import yaml

# Size caps (bytes unless noted). Diff output is truncated with a marker when over cap.
MAX_SKILL_MD_BYTES = 64 * 1024
MAX_RESOURCE_BYTES = 256 * 1024
MAX_DESCRIPTION_CHARS = 1024
MAX_DIFF_BYTES = 64 * 1024
DIFF_TRUNCATION_MARKER = "\n... [diff truncated: output exceeds 64 KiB] ...\n"

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SKILL_FILE = "SKILL.md"


class SkillError(ValueError):
    """A user-facing validation or skill-format failure."""


def validate_name(name: str) -> str:
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise SkillError(
            f"Invalid skill name {name!r}: use 1-64 chars of [a-z0-9-], starting with a letter or digit."
        )
    return name


def validate_description(description: str) -> str:
    if not isinstance(description, str) or not description.strip():
        raise SkillError("description must be a non-empty string.")
    if len(description) > MAX_DESCRIPTION_CHARS:
        raise SkillError(f"description exceeds {MAX_DESCRIPTION_CHARS} characters.")
    return description


def validate_resource_path(path: str) -> str:
    """Validate a resource path relative to the skill directory; return it normalized."""
    if not isinstance(path, str) or not path:
        raise SkillError("Resource path must be a non-empty relative path.")
    if "\\" in path:
        raise SkillError("Resource path must use forward slashes.")
    if path.startswith("/"):
        raise SkillError("Resource path must be relative, not absolute.")
    parts = PurePosixPath(path).parts
    if not parts or ".." in parts:
        raise SkillError("Resource path must stay inside the skill directory (no '..').")
    normalized = "/".join(part for part in parts if part != ".")
    if not normalized:
        raise SkillError("Resource path must name a file inside the skill directory.")
    if normalized == SKILL_FILE:
        raise SkillError("SKILL.md is managed by write_skill; use a different resource path.")
    return normalized


def check_skill_md_size(text: str) -> None:
    if len(text.encode("utf-8")) > MAX_SKILL_MD_BYTES:
        raise SkillError(f"SKILL.md exceeds {MAX_SKILL_MD_BYTES} bytes.")


def check_resource_size(text: str) -> None:
    if len(text.encode("utf-8")) > MAX_RESOURCE_BYTES:
        raise SkillError(f"Resource exceeds {MAX_RESOURCE_BYTES} bytes.")


def render_skill_md(name: str, description: str, version: int, body: str) -> str:
    """Serialize server-owned front matter plus the markdown body into SKILL.md text."""
    front = yaml.safe_dump(
        {"name": name, "description": description, "version": version},
        sort_keys=False,
        allow_unicode=True,
        width=1_000_000,
    )
    return f"---\n{front}---\n{body}"


def parse_skill_md(text: str, skill: str = "skill") -> tuple[dict, str]:
    """Parse SKILL.md into (front matter mapping, body). Raises SkillError naming the skill."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise SkillError(f"{skill}: SKILL.md is missing YAML front matter.")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise SkillError(f"{skill}: SKILL.md front matter is not terminated by '---'.")
    try:
        meta = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError as exc:
        raise SkillError(f"{skill}: malformed YAML front matter: {exc}") from None
    if not isinstance(meta, dict):
        raise SkillError(f"{skill}: front matter must be a YAML mapping.")
    name = meta.get("name")
    description = meta.get("description")
    version = meta.get("version")
    if not isinstance(name, str) or not name:
        raise SkillError(f"{skill}: front matter 'name' must be a non-empty string.")
    if not isinstance(description, str) or not description:
        raise SkillError(f"{skill}: front matter 'description' must be a non-empty string.")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise SkillError(f"{skill}: front matter 'version' must be a positive integer.")
    return meta, "\n".join(lines[end + 1 :])


def decode_text(data: bytes, label: str) -> str:
    """Decode resource bytes as UTF-8 text, rejecting binary content."""
    if b"\x00" in data:
        raise SkillError(f"{label} is binary; only text resources are supported.")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise SkillError(f"{label} is not valid UTF-8 text; only text resources are supported.") from None


def cap_diff(diff: str) -> str:
    encoded = diff.encode("utf-8")
    if len(encoded) <= MAX_DIFF_BYTES:
        return diff
    return encoded[:MAX_DIFF_BYTES].decode("utf-8", errors="ignore") + DIFF_TRUNCATION_MARKER
