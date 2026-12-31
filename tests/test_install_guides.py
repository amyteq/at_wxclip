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
