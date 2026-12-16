"""Validation rules, front matter round-trip, and shipped-seed integrity."""

from __future__ import annotations

from pathlib import Path

import pytest

from skills_mcp.skills import (
    MAX_DESCRIPTION_CHARS,
    MAX_DIFF_BYTES,
    MAX_RESOURCE_BYTES,
    MAX_SKILL_MD_BYTES,
    SkillError,
    cap_diff,
    check_resource_size,
    check_skill_md_size,
    decode_text,
    parse_skill_md,
    render_skill_md,
    validate_description,
    validate_name,
    validate_resource_path,
)


@pytest.mark.parametrize("name", ["a", "gridfinity", "identification-marks", "abc123", "a" * 64, "0-start"])
def test_valid_names(name):
    assert validate_name(name) == name


@pytest.mark.parametrize(
    "name",
    ["", "-lead", "Upper", "has space", "under_score", "a" * 65, "bad/slash", "dot.dot", "émile", "-"],
)
def test_invalid_names(name):
    with pytest.raises(SkillError):
        validate_name(name)


def test_trailing_dash_is_allowed():
    # The spec regex permits interior and trailing dashes.
    assert validate_name("trail-") == "trail-"


@pytest.mark.parametrize("path", ["notes.md", "sub/dir/file.txt", "a/b/c.md", "file"])
def test_valid_resource_paths(path):
    assert validate_resource_path(path) == path


@pytest.mark.parametrize(
    "path",
    ["", "../escape", "a/../../b", "/abs/path", "a\\b", "..", "SKILL.md", "./SKILL.md", "a/./../../b"],
)
def test_invalid_resource_paths(path):
    with pytest.raises(SkillError):
        validate_resource_path(path)


def test_resource_path_normalizes_dot_segments():
    assert validate_resource_path("a/./b.md") == "a/b.md"


def test_description_valid():
    assert validate_description("a useful skill") == "a useful skill"


@pytest.mark.parametrize("description", ["", "   ", "\n\t", "x" * (MAX_DESCRIPTION_CHARS + 1)])
def test_description_invalid(description):
    with pytest.raises(SkillError):
        validate_description(description)


def test_description_at_cap_ok():
    assert validate_description("x" * MAX_DESCRIPTION_CHARS)


def test_skill_md_size_cap():
    check_skill_md_size("x" * MAX_SKILL_MD_BYTES)
    with pytest.raises(SkillError):
        check_skill_md_size("x" * (MAX_SKILL_MD_BYTES + 1))


def test_resource_size_cap():
    check_resource_size("x" * MAX_RESOURCE_BYTES)
    with pytest.raises(SkillError):
        check_resource_size("x" * (MAX_RESOURCE_BYTES + 1))


def test_front_matter_round_trip():
    body = "# Title\n\nSome **markdown** body.\n- item\n"
    text = render_skill_md("my-skill", "A description: with colon & unicode ☃", 3, body)
    meta, parsed_body = parse_skill_md(text, skill="my-skill")
    assert meta["name"] == "my-skill"
    assert meta["description"] == "A description: with colon & unicode ☃"
    assert meta["version"] == 3
    assert parsed_body == body


def test_front_matter_round_trip_empty_body():
    text = render_skill_md("s", "d", 1, "")
    meta, body = parse_skill_md(text)
    assert meta["version"] == 1
    assert body == ""


def test_missing_front_matter():
    with pytest.raises(SkillError) as exc:
        parse_skill_md("no front matter here", skill="broken")
    assert "broken" in str(exc.value)


def test_unterminated_front_matter():
    with pytest.raises(SkillError) as exc:
        parse_skill_md("---\nname: x\ndescription: d\nversion: 1\n", skill="broken")
    assert "broken" in str(exc.value)


def test_front_matter_not_a_mapping():
    with pytest.raises(SkillError) as exc:
        parse_skill_md("---\njust a scalar\n---\nbody", skill="broken")
    assert "broken" in str(exc.value)


def test_minimal_valid_front_matter():
    meta, body = parse_skill_md("---\nname: x\ndescription: d\nversion: 1\n---\nbody", skill="ok")
    assert meta["name"] == "x"
    assert body == "body"


def test_malformed_yaml():
    text = "---\nname: [unclosed\n---\nbody"
    with pytest.raises(SkillError) as exc:
        parse_skill_md(text, skill="badyaml")
    assert "badyaml" in str(exc.value)


@pytest.mark.parametrize(
    "front",
    [
        "name: x\ndescription: d\nversion: notanint",
        "name: x\ndescription: d\nversion: true",
        "name: x\ndescription: d\nversion: 0",
        "name: x\ndescription: d\nversion: -2",
        "name: x\nversion: 1",  # missing description
        "description: d\nversion: 1",  # missing name
        "name: ''\ndescription: d\nversion: 1",
        "name: x\ndescription: ''\nversion: 1",
    ],
)
def test_front_matter_field_validation(front):
    text = f"---\n{front}\n---\nbody"
    with pytest.raises(SkillError):
        parse_skill_md(text, skill="fields")


def test_decode_text_rejects_binary():
    with pytest.raises(SkillError):
        decode_text(b"abc\x00def", "res")
    with pytest.raises(SkillError):
        decode_text(b"\xff\xfe\xfa", "res")
    assert decode_text("héllo".encode(), "res") == "héllo"


def test_cap_diff_under_cap():
    assert cap_diff("small diff") == "small diff"


def test_cap_diff_truncates():
    big = "x" * (MAX_DIFF_BYTES + 5000)
    capped = cap_diff(big)
    assert len(capped.encode()) <= MAX_DIFF_BYTES + 200
    assert "truncated" in capped


def test_shipped_seed_is_valid():
    seed_root = Path(__file__).resolve().parents[1] / "seed" / "kagent-maker"
    skills = sorted(p for p in seed_root.iterdir() if p.is_dir())
    assert len(skills) == 5
    for directory in skills:
        text = (directory / "SKILL.md").read_text(encoding="utf-8")
        meta, body = parse_skill_md(text, skill=directory.name)
        assert meta["name"] == directory.name
        assert meta["version"] == 1
        assert validate_description(meta["description"])
        assert body.strip()
        check_skill_md_size(text)
