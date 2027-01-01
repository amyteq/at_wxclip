"""Offline checks for the PyPI description, package metadata and release workflow."""

import os
import re
import subprocess
import sys
import tomllib
from html.parser import HTMLParser
from pathlib import Path
from textwrap import dedent
from urllib.parse import unquote, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
SDIST = (ROOT / "PKG-INFO").is_file() and not (ROOT / ".git").exists()
CONFIG = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
INCLUDES = CONFIG["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
README = (ROOT / "README.md").read_text("utf-8")
REPO = "https://github.com/amyteq/at_wxclip"
BLOB = REPO + "/blob/main/"
RAW = "https://raw.githubusercontent.com/amyteq/at_wxclip/main/"


def test_package_metadata():
    project = CONFIG["project"]
    assert project["readme"] == "README.md"
    assert project["dynamic"] == ["version"] and "version" not in project
    source = CONFIG["tool"]["hatch"]["version"]["path"]
    assert source == "wx_dlh/__init__.py" and (ROOT / source).is_file()
    assert project["urls"] == {
        "Homepage": REPO,
        "Issues": REPO + "/issues",
        "Funding": "https://github.com/sponsors/amyteq",
        "Changelog": BLOB + "CHANGELOG.md",
    }
    assert "Operating System :: MacOS :: MacOS X" in project["classifiers"]
    assert {
        c for c in project["classifiers"] if c.startswith("Programming Language :: Python")
    } == {
        "Programming Language :: Python :: 3 :: Only",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
    }
    assert "/CHANGELOG.md" in INCLUDES and (ROOT / "CHANGELOG.md").is_file()


class HtmlLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name in {"href", "src"}:
                self.links.append((value, name == "src"))
            elif name == "srcset":
                for candidate in value.split(","):
                    self.links.append((candidate.strip().split()[0], True))


def readme_links(text):
    html = HtmlLinks()
    html.feed(text)
    # Match each closing bracket so a badge's outer link is a separate match.
    for match in re.finditer(r"(!\[[^]\n]*)?\]\(\s*<?([^>\s)]*)", text):
        yield match[2], bool(match[1])
    for url in re.findall(r"^ {0,3}\[[^]]+\]:\s*<?([^>\s]+)", text, re.M):
        yield url, False
    yield from html.links


def check_addresses(text):
    for url, image in readme_links(text):
        parsed = urlsplit(url)
        assert parsed.scheme == "https" and parsed.netloc, url
        if image:
            assert not url.startswith(REPO + "/"), f"Use {RAW} for repository images: {url}"


def test_pypi_description_links_are_absolute():
    check_addresses(README)


@pytest.mark.parametrize(
    "markup",
    [
        "[guide](docs/usage.md)",
        "[![badge](https://example.org/badge)](LICENSE)",
        "![image](./image.png)",
        "[guide]: <docs/usage.md>",
        '<a href="/guide">guide</a>',
        '<img src="image.png">',
        '<source srcset="https://example.org/a 1x, ./b 2x">',
    ],
)
def test_reject_relative_addresses(markup):
    with pytest.raises(AssertionError):
        check_addresses(markup)


def repository_targets():
    for url, _ in readme_links(README):
        for prefix in (BLOB, RAW):
            if url.startswith(prefix):
                parsed = urlsplit(url.removeprefix(prefix))
                yield unquote(parsed.path), unquote(parsed.fragment)


def test_readme_section_links():
    assert {
        ("docs/usage.md", "安装向导"),
        ("docs/usage.md", "从-wxclip-升级"),
        ("docs/post-processing.md", "可配置的后处理流水线"),
        ("docs/post-processing.md", "将摘要写入-obsidian把视频复制到-ds8t"),
    } <= set(repository_targets())


def source_file(path):
    """In an unpacked sdist, still require every input that the package promises."""
    target = ROOT / path
    if (
        SDIST
        and not target.exists()
        and path != "pyproject.toml"
        and not any(Path("/" + path).is_relative_to(p) for p in INCLUDES)
    ):
        pytest.skip(f"The source distribution omits {path}")
    assert target.is_file() and target.resolve().is_relative_to(ROOT)
    return target


@pytest.mark.parametrize(("path", "fragment"), sorted(set(repository_targets())))
def test_readme_target_exists(path, fragment):
    target = source_file(path)
    if fragment:
        titles = re.findall(r"^#+ (.+)$", target.read_text("utf-8"), re.M)
        assert fragment in {re.sub(r"[^\w -]", "", t.lower()).replace(" ", "-") for t in titles}


@pytest.fixture(scope="module")
def workflow():
    return source_file(".github/workflows/release.yml").read_text("utf-8")


def run_step(workflow, name, cwd, **env):
    """Run the named Python block verbatim, without expanding Actions expressions."""
    step = workflow.split(f"      - name: {name}\n", 1)[1].split("\n      - ", 1)[0]
    header, code = step.split("        run: |\n")
    assert "        shell: python\n" in header
    assert "${{" not in code
    return subprocess.run(
        [sys.executable, "-I", "-c", dedent(code)],
        cwd=cwd,
        env=os.environ | env,
        capture_output=True,
        text=True,
    )


RELEASE = "release"
MANUAL = "workflow_dispatch"
TAG = "refs/tags/v1.0.0"
MAIN = "refs/heads/main"
SOURCE = '__version__ = "1.0.0"'


@pytest.fixture
def check_version(tmp_path, workflow):
    package = tmp_path / "wx_dlh"
    package.mkdir()

    def check(event, target, ref, tag="", source=SOURCE):
        # Executing or importing even a well-formed version file must fail the positive cases.
        (package / "__init__.py").write_text("raise RuntimeError\n" + source, "utf-8")
        return run_step(
            workflow,
            "Check release version",
            tmp_path,
            EVENT_NAME=event,
            TARGET=target,
            REF=ref,
            RELEASE_TAG=tag,
        )

    return check


@pytest.mark.parametrize(
    ("event", "target", "ref", "tag"),
    [
        (RELEASE, "", TAG, "v1.0.0"),
        (MANUAL, "pypi", TAG, ""),
        (MANUAL, "testpypi", MAIN, ""),
        (MANUAL, "testpypi", "refs/heads/topic/test", ""),
        (MANUAL, "testpypi", TAG, ""),
    ],
)
def test_allowed_release_routes(check_version, event, target, ref, tag):
    result = check_version(event, target, ref, tag)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("event", "target", "ref", "tag"),
    [
        (RELEASE, "", MAIN, "v1.0.0"),
        (RELEASE, "", "refs/heads/v1.0.0", "v1.0.0"),
        (RELEASE, "", TAG, ""),
        (RELEASE, "", TAG, "v1.0.1"),
        (RELEASE, "testpypi", TAG, "v1.0.0"),
        (MANUAL, "pypi", MAIN, ""),
        (MANUAL, "pypi", "refs/heads/v1.0.0", ""),
        (MANUAL, "testpypi", "", ""),
        (MANUAL, "testpypi", "refs/heads/", ""),
        (MANUAL, "testpypi", "refs/pull/1/head", ""),
        (MANUAL, "testpypi", MAIN, "v1.0.0"),
        (MANUAL, "", TAG, ""),
        (MANUAL, "prod", TAG, ""),
        (MANUAL, "PyPI", TAG, ""),
        (MANUAL, "TestPyPI", MAIN, ""),
        ("push", "", TAG, "v1.0.0"),
    ],
)
def test_reject_unexpected_event_data(check_version, event, target, ref, tag):
    assert check_version(event, target, ref, tag).returncode != 0


@pytest.mark.parametrize("event,target", [(RELEASE, ""), (MANUAL, "pypi"), (MANUAL, "testpypi")])
@pytest.mark.parametrize("tag", ["v1.0.1", "1.0.0", "v1.0.0-rc1", "v1.0.0'", 'v1.0.0"$(exit)'])
def test_reject_wrong_tag(check_version, event, target, tag):
    event_tag = tag if event == RELEASE else ""
    assert check_version(event, target, "refs/tags/" + tag, event_tag).returncode != 0


def test_version_comes_from_source(check_version):
    source = '__version__ = "1.0.1"'
    result = check_version(RELEASE, "", "refs/tags/v1.0.1", "v1.0.1", source)
    assert result.returncode == 0, result.stderr
    assert check_version(RELEASE, "", TAG, "v1.0.0", source).returncode != 0


@pytest.mark.parametrize(
    "source",
    [
        "",
        SOURCE + "\n" + SOURCE,
        SOURCE + "\n__version__ += '1'",
        "if True:\n    " + SOURCE,
        '__version__ = "1.0." + "0"',
        "__version__ = 1",
        '__version__ = "1.0"',
        '__version__ = "1.0.0rc1"',
        '__version__ = "1.0.0\\n"',
    ],
)
def test_invalid_source_blocks_even_testpypi_branches(check_version, source):
    assert check_version(MANUAL, "testpypi", MAIN, source=source).returncode != 0


@pytest.mark.parametrize(
    ("files", "allowed"),
    [
        (["a.whl", "a.tar.gz"], True),
        ([], False),
        (["a.whl"], False),
        (["a.whl", "b.whl"], False),
        (["a.tar.gz", "b.tar.gz"], False),
        (["a.whl", ".hidden.tar.gz"], False),
        (["a.whl", "a.tar.gz", "extra"], False),
    ],
)
def test_only_wheel_and_sdist_can_be_saved(workflow, tmp_path, files, allowed):
    dist = tmp_path / "dist"
    dist.mkdir()
    for name in files:
        (dist / name).touch()
    result = run_step(workflow, "Check distributions", tmp_path)
    assert (result.returncode == 0) == allowed, result.stderr


def test_workflow_triggers_and_permissions(workflow):
    header, jobs = workflow.split("\njobs:\n")
    assert [line for line in header.splitlines() if line and "description:" not in line] == [
        "name: release",
        "on:",
        "  release:",
        "    types: [published]",
        "  workflow_dispatch:",
        "    inputs:",
        "      target:",
        "        type: choice",
        "        required: true",
        "        default: testpypi",
        "        options: [testpypi, pypi]",
        "permissions: {}",
    ]
    assert re.findall(r"^  (\S+):", jobs, re.M) == ["build", "publish"]
    build, publish = jobs.split("  publish:\n")
    assert re.findall(r"^    runs-on: (.+)", jobs, re.M) == ["ubuntu-latest"] * 2
    assert re.findall(r"^    permissions:\n((?:      .+\n)+)", jobs, re.M) == [
        "      contents: read\n",
        "      id-token: write\n",
    ]
    # Keep the default success conditions on both jobs and every step.
    assert "    needs: build\n" in publish
    assert not re.search(r"^\s*(?:- )?(?:if|continue-on-error):|always\(|secrets\.", jobs, re.M)
    assert "          ref: ${{ github.sha }}\n" in build
    assert "          persist-credentials: false\n" in build
    assert '          python-version: "3.11"\n' in build
    for name, expression in {
        "EVENT_NAME": "github.event_name",
        "REF": "github.ref",
        "RELEASE_TAG": "github.event.release.tag_name",
        "TARGET": "inputs.target",
    }.items():
        assert f"          {name}: " + "${{ " + expression + " }}\n" in build


def test_checked_artifact_is_the_only_publish_input(workflow):
    build, publish = workflow.split("  publish:\n")
    uses = re.findall(r"^      - uses: (\S+)", workflow, re.M)
    assert uses == [
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
        "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
        "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
        "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333",
        "pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086",
    ]
    assert re.findall(r"^      - (.+?)(?: +#.*)?$", build, re.M) == [
        "uses: " + uses[0],
        "uses: " + uses[1],
        "name: Check release version",
        "run: python -m pip install -e '.[dev]' build twine",
        "run: ruff check .",
        "run: ruff format --check .",
        "run: python -m pytest -ra",
        "run: mkdir dist",
        "run: python -m build",
        "run: python -m twine check dist/*",
        "name: Check distributions",
        "uses: " + uses[2],
    ]
    assert re.findall(r"^          (\S+: .+)", build.split(uses[2])[1], re.M) == [
        "name: dist",
        "path: dist/",
        "if-no-files-found: error",
    ]
    condition = "${{ (github.event_name == 'release' || inputs.target == 'pypi') && "
    assert "    environment: " + condition + "'pypi' || 'testpypi' }}\n" in publish
    steps = publish.split("    steps:\n")[1]
    assert [line.strip().split(" #")[0].strip() for line in steps.splitlines() if line] == [
        "- uses: " + uses[3],
        "with:",
        "name: dist",
        "path: dist/",
        "- uses: " + uses[4],
        "with:",
        "packages-dir: dist/",
        "repository-url: "
        + condition
        + "'https://upload.pypi.org/legacy/' || 'https://test.pypi.org/legacy/' }}",
    ]
