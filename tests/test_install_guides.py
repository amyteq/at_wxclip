"""An install guide and its English translation must not drift apart: a reader who follows
stale steps ends up with a half-trusted CA or a WeChat pointed at a dead proxy."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
if not (ROOT / "docs/install").exists() and (ROOT / "PKG-INFO").is_file():
    pytest.skip("The source distribution omits docs/install", allow_module_level=True)

GUIDES = sorted(p for p in (ROOT / "docs/install").glob("*.md") if not p.name.endswith(".en.md"))


def shape(path: Path) -> tuple[list[str], list[str], int]:
    """The heading levels, the commands without their comments and prompts, and the table rows."""
    text = path.read_text(encoding="utf-8")
    blocks = re.findall(r"^ *```\w+\n(.*?)^ *```$", text, re.S | re.M)
    commands = [
        re.sub(r"'[^']*[^\x00-\x7f][^']*'|'[A-Z][^']* '", "PROMPT", line.split(" #")[0]).strip()
        for block in blocks
        for line in block.splitlines()
    ]
    prose = re.sub(r"^ *```\w+\n.*?^ *```$", "", text, flags=re.S | re.M)
    levels = re.findall(r"^#+(?= )", prose, re.M)
    return levels, commands, len(re.findall(r"^\|", prose, re.M))


@pytest.mark.parametrize("guide", GUIDES, ids=lambda p: p.stem)
def test_translation_has_the_same_steps(guide):
    assert shape(guide) == shape(guide.with_suffix(".en.md"))


def test_readme_translation_lists_the_same_guides():
    def guides(path):
        return re.findall(r"\| \[[^]]+\]\((?:\.\./)?docs/install/([\w-]+)", path.read_text("utf-8"))

    assert guides(ROOT / "README.md") == guides(ROOT / "i18n/README.en.md")
    assert set(guides(ROOT / "README.md")) == {guide.stem for guide in GUIDES}


@pytest.mark.parametrize(("english", "readme"), [(False, "README.md"), (True, "i18n/README.en.md")])
def test_wizard_rows_and_quick_start(english, readme):
    from wx_dlh import setup

    text = (ROOT / readme).read_text("utf-8")
    rows = []
    for line in text.splitlines():
        if not line.startswith("| [") or "docs/install/" not in line:
            continue
        name, _, _, record, _ = [cell.strip() for cell in line.strip("|").split("|")]
        match = re.fullmatch(r"\[([^]]+)\]\((?:\.\./)?docs/install/([\w-]+)(\.en)?\.md\)", name)
        assert match and bool(match[3]) == english
        rows.append((len(rows) + 1, match[2], match[1], record))
    assert len(rows) == 6
    assert list(setup.plan_rows(setup.EN if english else setup.ZH)) == rows
    quick = re.split(r"^## (?:快速开始|Quick start)$", text, flags=re.M)[1].split("\n## ")[0]
    for item in (
        "scripts/install.sh",
        "scripts/install.ps1",
        "wx-dlh setup\n",
        "wx-dlh setup --check",
        "uv tool install --python 3.12",
        "wx-dlh ca --install",
        "wx-dlh capture",
    ):
        assert item in quick


@pytest.mark.parametrize("guide", GUIDES, ids=lambda p: p.stem)
def test_optional_entry(guide):
    for path in (guide, guide.with_suffix(".en.md")):
        text = path.read_text("utf-8")
        assert "wx-dlh setup --check" in text
        if guide.stem == "linux":
            assert ".venv/bin/python -m wx_dlh setup" in text
