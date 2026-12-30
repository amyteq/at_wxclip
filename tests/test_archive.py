"""Synthetic videos and offline archive tools only."""

import hashlib
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

import pytest

from tests import test_redroid as device
from tests import test_server as panel
from tests import test_workflow as flow
from tests.test_redroid import replay as replay
from tests.test_redroid import tablet as tablet
from tests.test_server import dashboard as dashboard
from tests.test_workflow import config as config
from tests.test_workflow import fake_tools as fake_tools
from tests.test_workflow import wakes as wakes
from wx_dlh import ds8t, obsidian, redroid, server, summary_cli, workflow
from wx_dlh.__main__ import main
from wx_dlh.capture import Media
from wx_dlh.config import Settings

VAULT = "WX_DLH_OBSIDIAN_VAULT"
SUBDIR = "WX_DLH_OBSIDIAN_SUBDIR"
HOST = "WX_DLH_DS8T_HOST"
REMOTE = "WX_DLH_DS8T_DIR"
KEYS = ["title", "author", "date", "source", "sha256", "video", "date_basis"]
HAND = b"\r\nmy notes\r\n\nno final newline"


def digest(video):
    return hashlib.sha256(video.read_bytes()).hexdigest()


def direct(name, video, root="out"):
    return main([name, str(video), "--out", str(root)])


def summary(video, text="中文 summary\n\n生成信息\n"):
    path = Path("out") / video.stem / "summary.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def vault(config, monkeypatch):
    folder = Path.cwd() / "知识 库" / "视频" / "归档 1"
    folder.mkdir(parents=True)
    monkeypatch.setenv(VAULT, str(folder.parents[1]))
    monkeypatch.setenv(SUBDIR, "视频/归档 1")
    for key in ("TITLE", "AUTHOR", "SOURCE", "CARD_DATE", "DS8T_HOST", "DS8T_DIR"):
        monkeypatch.delenv("WX_DLH_" + key, raising=False)
    return folder


def properties(note):
    raw = note.read_bytes()
    assert raw.startswith(f"---\n# wx-dlh:begin v1 {note.stem}\n".encode())
    assert raw.count(b"wx-dlh:begin") == raw.count(b"wx-dlh:end") == 1
    area, end = raw[4:].split(b"<!-- wx-dlh:end ")
    assert end.splitlines()[0] == f"v1 {note.stem} {hashlib.sha256(area).hexdigest()} -->".encode()
    lines = area.decode().splitlines()
    assert lines[8] == "---"
    pairs = [line.split(": ", 1) for line in lines[1:8]]
    assert sorted(key for key, _ in pairs) == sorted(KEYS)
    assert all(value.startswith('"') and isinstance(json.loads(value), str) for _, value in pairs)
    return {key: json.loads(value) for key, value in pairs}


@pytest.fixture
def inline(monkeypatch, fake_tools):
    calls = []
    monkeypatch.setattr(flow.shutil, "which", lambda name, **kwargs: name)

    def step(argv, cwd, env, timeout, started, **kwargs):
        if argv[1] == "count":
            calls.append(("count", argv[2]))
            return 0
        assert argv[:3] == [sys.executable, "-m", "wx_dlh"]
        assert cwd == flow.ROOT and argv[5] == "--out"
        calls.append(argv[3])
        with monkeypatch.context() as patch:
            for key, value in env.items():
                patch.setenv(key, value)
            return main(argv[3:])

    monkeypatch.setattr(summary_cli, "run_step", step)
    return calls


@pytest.mark.parametrize(
    "entry", ["capture", "download", "record", "dashboard", "redroid-save", "redroid-run", "manual"]
)
def test_note_inputs(config, video, vault, wakes, inline, monkeypatch, request, entry):
    config.write_text(flow.builtin("summarize", "obsidian", auto=True))
    title, author = flow.TITLE, "中文"
    source, basis, day = "capture", "file_mtime_utc", None
    if entry == "capture":
        runner = flow.capture.CaptureRunner(Path("downloads"), download=flow.transfer)
        runner._fetch(Media(**flow.MEDIA))
        runner.close()
    elif entry == "dashboard":
        dash = server.Dashboard(Settings.from_env(), download=flow.transfer)
        assert flow.post(dash, flow.HERE)[0] == 202
        dash.close()
    elif entry in ("record", "download"):
        if entry == "download":
            title, author, source = "", "", "download"
            assert main(["download", flow.URL, "--key", "123"]) == 0
        else:
            assert main(["download", "--from-capture"]) == 0
    elif entry == "redroid-save":
        source, basis, day = "Redroid", "card_day", "2024-02-29"
        title, author = "卡片", ""
        saved = dict(status="saved", kind="video", path=str(video))
        monkeypatch.setattr(redroid, "_save", lambda *a: saved)
        assert main([entry, "--card-date", day, "--title", title]) == 0
    elif entry == "redroid-run":
        source, basis, day = "Redroid", "card_month", "2024-02"
        run, popen = subprocess.run, subprocess.Popen
        ui = request.getfixturevalue("replay")
        ui.t.add()
        assert main(device.RUN) == 0
        [record] = device.logs()
        title, author = record["title"], record["author"]
        monkeypatch.setattr(subprocess, "run", run)
        monkeypatch.setattr(subprocess, "Popen", popen)
    else:
        title, author, source = "", "", "local"
    for key in ("TITLE", "AUTHOR", "CARD_DATE", "SOURCE"):
        monkeypatch.setenv("WX_DLH_" + key, "inherited")
    if entry == "manual":
        assert flow.cli(video) == 0
    else:
        [ticket] = flow.queue(config)
        assert len(wakes) == 1
        video = Path(flow.read(ticket)["video"])
        assert workflow.drain() == 0
    assert inline == ["summarize", "obsidian"]
    note = vault / f"{digest(video)}.md"
    expected = dict(
        title=title,
        author=author,
        source=source,
        date=day or datetime.fromtimestamp(video.stat().st_mtime, UTC).date().isoformat(),
        date_basis=basis,
        sha256=digest(video),
        video=video.resolve().as_uri(),
    )
    assert properties(note) == expected
    bundle = Path(flow.pipeline(config)["output_dir"])
    assert (bundle / "summary.md").read_bytes() in note.read_bytes()
    assert flow.cli(video, "--force") == 0
    assert properties(note) == expected


def test_note_refresh(config, video, vault, wakes, inline, monkeypatch):
    config.write_text(flow.builtin("summarize", "obsidian", auto=True))
    note = vault / f"{digest(video)}.md"
    for title, author in [("first", "one"), ("second", "one"), ("second", "two")]:
        workflow.notify_saved(video, title, author)
        assert workflow.drain() == 0
        assert properties(note)["title"] == title and properties(note)["author"] == author
        assert flow.cli(video) == 0
    assert inline == ["summarize"] + ["obsidian"] * 3
    path = Path(flow.pipeline(config)["output_dir"]) / "summary.md"
    stamp = path.stat().st_mtime_ns
    path.write_bytes(path.read_bytes().replace(b"synthetic", b"refreshed"))
    os.utime(path, ns=(stamp, stamp))
    assert flow.cli(video) == 0 and b"refreshed" in note.read_bytes()
    note.rename(vault / "moved")
    assert flow.cli(video) == 0 and note.exists()
    for variable in (SUBDIR, VAULT):
        monkeypatch.setenv(variable, os.environ[variable] + "-new")
        folder = Path(os.environ[VAULT]) / os.environ[SUBDIR]
        folder.mkdir(parents=True)
        assert flow.cli(video) == 0
        note = folder / note.name
        assert properties(note)["author"] == "two"
    assert inline == ["summarize"] + ["obsidian"] * 7
    assert str(folder) not in flow.snapshots(config)[0].read_text()
    moved = note.rename(folder / "moved")
    note.symlink_to(moved)
    assert flow.cli(video) == 1 and note.is_symlink()
    assert flow.pipeline(config)["steps"][1]["reason"] == "note write failed"
    note.unlink()
    note.write_bytes(b"private")
    assert flow.cli(video) == 1
    assert flow.pipeline(config)["steps"][1]["reason"] == "note markers invalid"
    assert note.read_bytes() == b"private"


def test_note_resume_after_config_error(config, video, vault, wakes, inline, monkeypatch):
    config.write_text(flow.builtin("summarize", "obsidian", auto=True))
    with monkeypatch.context() as patch:
        patch.delenv(VAULT)
        workflow.notify_saved(video, "title", "author", source="Redroid", card_date="2024-02-29")
        [ticket] = flow.queue(config)
        assert workflow.drain() == 0 and not flow.queue(config) and not inline
        batch = flow.read(config.with_suffix("") / "batches" / (ticket.stem + ".log"))
        assert (
            batch["reason"] == f"local: configuration error: {VAULT}: invalid or unsafe directory"
        )
    [state] = flow.snapshots(config)
    pipe = workflow._state(state)["pipelines"]["local"]
    assert pipe["status"] == "failed"
    for step in pipe["steps"]:
        assert step["status"] == "pending" and step["started_at"] is step["exit_code"] is None
        assert not (state.parent / step["log"]).exists()
    assert workflow.drain() == 0 and not inline
    assert flow.cli(video) == 0
    fields = properties(next(vault.iterdir()))
    assert (fields["title"], fields["author"]) == ("title", "author")
    assert (fields["source"], fields["date"]) == ("Redroid", "2024-02-29")
    saved = state.read_bytes()
    assert workflow.drain() == 0 and state.read_bytes() == saved
    monkeypatch.delenv(VAULT)
    workflow.notify_saved(video, "new", "metadata")
    assert workflow.drain() == 0 and state.read_bytes() == saved
    assert inline == ["summarize", "obsidian"]


def test_config_error_with_run(config, video, wakes, inline, monkeypatch):
    copy = flow.builtin("ds8t", auto=True)
    config.write_text(
        copy + flow.command(sys.executable, "count", "{video}") + copy.replace("local", "only")
    )
    monkeypatch.delenv(HOST, raising=False)
    workflow.notify_saved(video, "needed", "writer")
    assert workflow.drain() == 0 and not inline
    [state] = flow.snapshots(config)
    pipes = workflow._state(state)["pipelines"]
    assert set(pipes) == {"local"} and "source" not in pipes["local"]
    assert (pipes["local"]["title"], pipes["local"]["author"]) == ("needed", "writer")


def test_automatic_metadata(config, video, wakes, inline):
    config.write_text(
        flow.builtin("shots", auto=True)
        + (flow.AUTO + flow.command(sys.executable, "count", "{video}")).replace(
            "pipelines.local", "pipelines.other"
        )
    )
    workflow.notify_saved(video, "shared", "author")
    assert workflow.drain() == 0
    [state] = flow.snapshots(config)
    pipelines = flow.read(state)["pipelines"]
    assert set(pipelines) == {"local", "other"}
    for pipe in pipelines.values():
        assert pipe["status"] == "success"
        assert (pipe["title"], pipe["author"]) == ("shared", "author")


def test_stale_note_reuses_later_steps(config, video, vault, inline, capsys):
    config.write_text(
        flow.builtin("summarize", "obsidian")
        + flow.command(sys.executable, "count", "{video}", name="count")
    )
    other = video.with_name("z.mp4")
    other.write_bytes(video.read_bytes())
    note = vault / f"{digest(video)}.md"
    for _ in range(3):
        assert flow.cli(video.parent) == 0
        assert properties(note)["video"] == other.as_uri()
    assert (
        inline
        == [
            "summarize",
            "obsidian",
            ("count", str(video)),
            "summarize",
            "obsidian",
            ("count", str(other)),
        ]
        + ["obsidian"] * 4
    )
    state = next(p for p in flow.snapshots(config) if flow.read(p)["video"] == str(video))
    pipe = flow.read(state)["pipelines"]["local"]
    steps = pipe["steps"]
    saved = note.read_bytes()
    note.write_bytes(saved.replace(b"synthetic", b"edited"))
    for result in (1, 0):
        capsys.readouterr()
        inline.clear()
        assert flow.cli(video, "--dry-run") == 0 and not inline
        assert capsys.readouterr().out == f"{video}: obsidian\n"
        assert flow.cli(video) == result and inline == ["obsidian"]
        current = flow.read(state)["pipelines"]["local"]["steps"]
        assert current[0] == steps[0] and current[2] == steps[2]
        assert current[2]["status"] == "success"
        if result:
            assert current[1]["reason"] == "note markers invalid"
            note.write_bytes(saved)
    assert properties(note)["video"] == video.as_uri()
    (Path(pipe["output_dir"]) / "summary.md").unlink()
    inline.clear()
    assert flow.cli(video) == 0 and inline == ["summarize", "obsidian", ("count", str(video))]


def test_note_changed_inputs_repeat_later_steps(config, video, vault, wakes, inline, monkeypatch):
    config.write_text(
        flow.builtin("summarize", "obsidian", auto=True)
        + flow.command(sys.executable, "count", "{video}")
    )
    data = dict(title="one", author="two", source="capture", card_date="")
    for change in (
        {},
        {"title": "new"},
        {"author": "writer"},
        {"source": "Redroid"},
        {"card_date": "2024-02"},
        {"card_date": "2024-02-29"},
    ):
        data.update(change)
        workflow.notify_saved(video, **data)
        assert workflow.drain() == 0
        assert inline == ([] if change else ["summarize"]) + ["obsidian", ("count", str(video))]
        inline.clear()
    monkeypatch.setenv(SUBDIR, "视频")
    assert flow.cli(video) == 0 and inline == ["obsidian", ("count", str(video))]
    inline.clear()
    config.write_text(config.read_text().replace('uses="obsidian"', 'uses="obsidian"\ntimeout=10'))
    assert flow.cli(video) == 0 and inline == ["obsidian", ("count", str(video))]


def test_note_records(config, video, vault, wakes, inline):
    config.write_text(flow.builtin("summarize", "obsidian", auto=True))
    workflow.notify_saved(video, "one", "two")
    [ticket] = flow.queue(config)
    job = flow.read(ticket)
    for key, bad in [("source", "bad"), ("card_date", "2025-02-29"), ("card_date", "2024-13")]:
        ticket.write_text(json.dumps({**job, key: bad}))
        with pytest.raises(workflow.Damaged):
            workflow._ticket(ticket)
    job.pop("source")
    job.pop("card_date", None)
    ticket.write_text(json.dumps(job))
    assert workflow.drain() == 0
    [state] = flow.snapshots(config)
    old = flow.read(state)
    pipe = old["pipelines"]["local"]
    pipe.pop("source", None)
    pipe.pop("card_date", None)
    state.write_text(json.dumps(old))
    assert flow.cli(video) == 0
    assert properties(next(vault.glob("*.md")))["source"] == "local"
    for key, bad in [("source", None), ("card_date", "2024-1"), ("card_date", "2024-00-20")]:
        pipe[key] = bad
        state.write_text(json.dumps(old))
        assert flow.cli(video) == 1
        del pipe[key]


def test_vault_boundary(config, video, vault, monkeypatch, capsys):
    config.write_text(flow.builtin("obsidian"))
    summary(video)
    outside = Path.cwd() / "outside"
    subdir = os.environ[SUBDIR]
    (outside / subdir).mkdir(parents=True)
    (Path("relative") / subdir).mkdir(parents=True)
    assert direct("obsidian", video) == 0
    note = vault / f"{digest(video)}.md"
    sentinel = note.rename(outside / note.name)
    original = sentinel.read_bytes()
    summary(video, "updated")
    base = vault.parents[1]
    (base / "linked").symlink_to(outside)
    (base / "broken").symlink_to("absent")
    (base / "file").touch()
    invalid = [" ", "　", "x\\y", "C:abc", "a\n"]
    for part in invalid:
        (base / part / subdir).mkdir(parents=True)
    before = set(Path.cwd().rglob("*"))
    monkeypatch.setattr(subprocess, "Popen", flow.forbid)
    parts = [*invalid, ".", "视频/..", "linked", "broken", "file", "missing"]
    for key, values in [
        (
            VAULT,
            [
                "relative",
                f"{base}/",
                f"{base.parent}//{base.name}",
                *(f"{base}/{part}" for part in parts),
            ],
        ),
        (
            SUBDIR,
            [
                *parts,
                "/",
                f"/{subdir}",
                str(outside),
                "../outside",
                "视频/",
                "视频//归档 1",
                "视频/.",
            ],
        ),
    ]:
        for value in [None, "", " ", *values]:
            with monkeypatch.context() as patch:
                if value is None:
                    patch.delenv(key)
                else:
                    patch.setenv(key, value)
                assert direct("obsidian", video) == 2
                assert flow.cli(video) == 2
                err = capsys.readouterr().err
                assert key in err and str(base) not in err and str(outside) not in err
                assert not config.with_suffix("").exists()
    assert set(Path.cwd().rglob("*")) == before
    for target in (sentinel, outside / "missing"):
        note.symlink_to(target)
        assert direct("obsidian", video) == 33 and note.is_symlink()
        note.unlink()
    note.hardlink_to(sentinel)
    assert direct("obsidian", video) == 33 and note.samefile(sentinel)
    note.unlink()
    note.mkdir()
    assert direct("obsidian", video) == 33 and note.is_dir()
    note.rmdir()
    os.mkfifo(note)
    assert direct("obsidian", video) == 33 and note.is_fifo()
    note.unlink()
    assert sentinel.read_bytes() == original and set(Path.cwd().rglob("*")) == before


def test_note_update(video, vault, monkeypatch):
    path = summary(video)
    assert direct("obsidian", video) == 0
    note = vault / f"{digest(video)}.md"
    assert properties(note)["title"] == ""
    assert note.stat().st_mode & 0o777 == 0o600
    note.chmod(0o644)
    old = note.read_bytes()
    note.write_bytes(old + HAND)
    path.write_text("new")
    assert direct("obsidian", video) == 0
    good = note.read_bytes()
    assert note.stat().st_mode & 0o777 == 0o600
    assert good.endswith(HAND) and b"new" in good and old != good
    other = video.with_name("other.mp4")
    other.write_bytes(video.read_bytes() + b"more")
    summary(other)
    assert direct("obsidian", other) == 0 and len(list(vault.iterdir())) == 2
    other.write_bytes(video.read_bytes())
    assert direct("obsidian", other) == 0 and properties(note)["video"] == other.as_uri()
    begin, body = good.split(b"\n", 2)[1:]
    area, end = body.split(b"<!--")
    end = b"<!--" + end.split(b"\n")[0]
    bad_notes = [
        b"",
        HAND,
        b"before\n" + good,
        good.replace(begin, b""),
        good.replace(end, b""),
        good.replace(begin, begin + b"\n" + begin),
        good + b"\n" + end,
        good.replace(begin, end).replace(end + b"\n" + HAND, begin + b"\n" + HAND),
        good.replace(begin, b"\n" + begin),
        good.replace(end, b"private\n" + end),
        good.replace(b"new", b"edit"),
        good.replace(end, b"x" + end),
        good.replace(note.stem.encode(), b"0" * 64),
        good.replace(area, b""),
    ]
    for broken in bad_notes:
        note.write_bytes(broken)
        assert direct("obsidian", video) == 30 and note.read_bytes() == broken
    note.write_bytes(good)
    path.unlink()
    for invalid in (None, b" \n", b"\xff"):
        if invalid is not None:
            path.write_bytes(invalid)
        assert direct("obsidian", video) == 32 and note.read_bytes() == good
    path.unlink()
    path.symlink_to(video)
    assert direct("obsidian", video) == 32
    path.unlink()
    path.mkdir()
    assert direct("obsidian", video) == 32
    path.rmdir()
    summary(video)

    def fail(*a, **kw):
        raise OSError

    for operation in ("fsync", "replace"):
        with monkeypatch.context() as patch:
            patch.setattr(os, operation, fail)
            assert direct("obsidian", video) == 33
        assert note.read_bytes() == good and len(list(vault.iterdir())) == 2


@pytest.mark.parametrize(
    "edit", ["write", "replace", "delete", "create", "parent", "temporary", "unchanged"]
)
def test_note_overlap(video, vault, monkeypatch, edit):
    path = summary(video)
    note = vault / f"{digest(video)}.md"
    if edit != "create":
        assert direct("obsidian", video) == 0
    before = note.read_bytes() if note.exists() else None
    path.write_text("changed")
    ready, release = Event(), Event()
    sync = os.fsync

    def pause(fd):
        sync(fd)
        ready.set()
        assert release.wait(5)

    monkeypatch.setattr(os, "fsync", pause)
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(direct, "obsidian", video)
        try:
            assert ready.wait(5)
            assert (note.read_bytes() if note.exists() else None) == before
            if edit == "delete":
                note.unlink()
            elif edit == "replace":
                Path("replacement").write_bytes(before)
                Path("replacement").replace(note)
            elif edit == "parent":
                vault.rename(vault.with_name("old"))
                vault.mkdir()
            elif edit == "temporary":
                [tmp] = vault.glob("*.tmp")
                tmp.unlink()
                tmp.symlink_to(video)
            elif edit != "unchanged":
                note.write_bytes(HAND)
        finally:
            release.set()
        if edit == "unchanged":
            assert result.result() == 0
            assert properties(note)["sha256"] == digest(video) and b"changed" in note.read_bytes()
            return
        assert result.result() == 31
    if edit in ("delete", "parent"):
        assert not note.exists()
    else:
        assert note.read_bytes() == (before if edit in ("replace", "temporary") else HAND)


def test_note_exclusive_create(video, vault, monkeypatch):
    summary(video)
    note = vault / f"{digest(video)}.md"
    snapshot = obsidian._snapshot
    checks = 0

    def create_after_check(fd, name):
        nonlocal checks
        result = snapshot(fd, name)
        if name == note.name:
            checks += 1
            if checks == 2:
                note.write_bytes(HAND)
        return result

    monkeypatch.setattr(obsidian, "_snapshot", create_after_check)
    assert direct("obsidian", video) == 31
    assert note.read_bytes() == HAND and list(vault.iterdir()) == [note]


def test_note_leftover(video, vault):
    path = summary(video)
    assert direct("obsidian", video) == 0
    [note] = vault.iterdir()
    leftover = vault / ".wx-dlh-leftover.tmp"
    leftover.hardlink_to(note)
    path.write_text("updated")
    assert direct("obsidian", video) == 33 and properties(note)["sha256"] == digest(video)
    leftover.unlink()
    assert direct("obsidian", video) == 0 and b"updated" in note.read_bytes()


def test_note_literals(video, vault, monkeypatch):
    note = vault / f"{digest(video)}.md"
    monkeypatch.setenv("WX_DLH_TITLE", " \n")
    monkeypatch.setenv("WX_DLH_AUTHOR", "\t")
    summary(video)
    assert direct("obsidian", video) == 0
    assert properties(note)["title"] == properties(note)["author"] == ""
    cases = ["'", '"', ":", "\n", "\r\n", "\n---\n", "\x85\u2028\u2029"]
    cases.extend("\n" + char + " text" for char in "-?:#!&*[]{}|>%@`~")
    special = ["`= query`", "`$= script`", "<% x %>", "<%* x %>"]
    special += [f"# wx-dlh:begin v1 {note.stem}", f"<!-- wx-dlh:end v1 {note.stem} {note.stem} -->"]
    for fence in ("```", "````", "~~~", "~~~~"):
        special.extend(f"  {fence}{lang}\nbody\n{fence}" for lang in ("", "dataview", "dataviewjs"))
    for item in cases + special:
        text = f"中文 hello\n{item}\nworld"
        monkeypatch.setenv("WX_DLH_TITLE", text)
        monkeypatch.setenv("WX_DLH_AUTHOR", text)
        summary(video, text)
        assert direct("obsidian", video) == 0
        fields = properties(note)
        body = note.read_text().split("\n---\n", 1)[1].split("<!-- wx-dlh:end")[0]
        for value in (fields["title"], fields["author"], body):
            assert "中文 hello" in value and "world" in value
            if item in special:
                assert item not in value
                assert all(s not in value for s in ("`", "~~~", "<%", "wx-dlh:"))


# Execute the remote shell fragments against an isolated directory with only these
# stand-ins on PATH. There is no fallback to installed SSH or rsync binaries.
TOOLS = r"""
import hashlib, json, os, re, shlex, subprocess, sys, time
from pathlib import Path

home = Path(os.environ["HOME"])
tool = Path(sys.argv[0]).name
args = sys.argv[1:]
mode = os.getenv("FAULT", "")
def record(label, data):
    with (home / label).open("a") as f:
        print(json.dumps(data), file=f)

def fail(message, code=255):
    print(message, "private detail", file=sys.stderr)
    sys.exit(code)

if tool in ("ssh", "rsync"):
    assert not sys.stdin.buffer.read()
    record(tool + ".log", args)

if tool == "ssh":
    if mode == "sleep":
        (home / "child").write_text(str(os.getpid()))
        time.sleep(20)
    if mode.startswith("ssh:"):
        fail(mode[4:])
    assert args[-2] in ("fake-1", "fake.2")
    command = args[-1].replace("/archive", "./archive")
    if mode == "closed-part" and (home / "bytes").exists() and ".part" in command:
        fail("Connection to fake-1 closed by remote host.")
    if mode == "closed-final" and (home / "published").exists() and ".mp4" in command:
        fail("Connection to fake-1 closed by remote host.")
    if mode == "after" and any((home / "archive").glob("*/*.mp4")):
        fail("Broken pipe")
    os.chdir(home)
    if mode == "occupied" and "set -C" in command:
        [name] = shlex.split(command.split(": > ", 1)[1].split(" &&", 1)[0])
        Path(name).write_bytes(b"owner")
    if mode == "reserved" and "set -C" in command:
        subprocess.run(["/bin/sh", "-c", command], check=True)
        fail("Broken pipe")
    os.execv("/bin/sh", ["sh", "-c", command])

elif tool == "stat":
    assert args[:-1] == ["-c", "%s %h %d:%i"]
    st = Path(args[-1]).stat()
    device = st.st_dev + (mode == "reboot")
    print(st.st_size, st.st_nlink, f"{device}:{st.st_ino}")

elif tool == "sha256sum":
    h = hashlib.sha256(sys.stdin.buffer.read()).hexdigest()
    print(h, " -")
    if mode == "malformed":
        print(h, " -")

elif tool == "rsync":
    src = Path(args[-2])
    host, remote = args[-1].split(":")
    if os.getenv("IMPLEMENTATION") == "openrsync":
        [remote] = shlex.split(remote)
    assert host in ("fake-1", "fake.2") and src.is_absolute()
    assert re.fullmatch(r"/archive/[\w.-]+/\.wx-dlh-[a-f0-9]{64}-[a-f0-9]{32}\.part", remote)
    dest = home / remote[1:]
    data = src.read_bytes()
    offset = dest.stat().st_size if "--append" in args else 0
    chunk = data[offset:11] if mode == "interrupt" else data[offset:]
    if mode.startswith("rsync:"):
        _, code, message = mode.split(":", 2)
        fail(message, int(code))
    if mode == "replaced":
        dest.rename(dest.with_suffix(".old"))
    with dest.open("ab" if "--append" in args else "wb") as f:
        f.write(b"damaged" if mode == "corrupt" else chunk)
    record("bytes", [dest.name, offset, len(chunk)])
    if mode == "interrupt":
        fail("Connection reset by peer", 12)

elif tool == "ln":
    assert args[0] == "-T" and len(args) == 3
    src, final = map(Path, args[1:])
    if mode == "unsupported":
        fail("unknown option", 1)
    if mode == "race":
        (home / (src.name + ".ready")).touch()
        limit = time.monotonic() + 10
        while len(list(home.glob("*.ready"))) < 2:
            assert time.monotonic() < limit
            time.sleep(0.02)
    if mode in ("same", "other"):
        final.write_bytes(src.read_bytes() if mode == "same" else b"owner")
    try:
        os.link(src, final)
    except FileExistsError:
        fail("File exists", 1)
    record("published", src.name)
    if mode == "changed":
        final.write_bytes(b"changed")

elif tool == "rm":
    [path] = args
    assert path.endswith(".part")
    Path(path).unlink()
else:
    raise AssertionError(tool)
"""
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=yes"]


@pytest.fixture
def remote(config, monkeypatch):
    tools = Path.cwd() / "bin"
    tools.mkdir()
    for name in ("ssh", "rsync", "stat", "sha256sum", "ln", "rm"):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        with os.fdopen(os.open(tools / name, flags, 0o700), "w") as f:
            f.write(f"#!{sys.executable} -S\n" + TOOLS)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setenv(HOST, "fake-1")
    monkeypatch.setenv(REMOTE, "/archive/_clips-1")
    monkeypatch.delenv("FAULT", raising=False)
    folder = Path.cwd() / "archive" / "_clips-1"
    folder.mkdir(parents=True)
    return folder


def trace(name):
    return [json.loads(line) for line in Path(name).read_text().splitlines()]


def archive_pipeline(config, *, fail_once=False):
    script = """
import sys
from pathlib import Path
summary = Path(sys.argv[1], "summary.md")
first = not summary.exists()
summary.write_text("first summary" if first else "updated summary")
"""
    if fail_once:
        script += "sys.exit(first)\n"
    step = flow.command(sys.executable, "-c", script, "{out}", continue_on_error=fail_once)
    pipeline = flow.builtin("obsidian", "ds8t", auto=True)
    config.write_text(pipeline.replace(flow.AUTO, flow.AUTO + step))


def test_note_after_retry(config, video, vault, remote):
    archive_pipeline(config, fail_once=True)
    assert flow.cli(video) == 1
    note = vault / f"{digest(video)}.md"
    assert b"first summary" in note.read_bytes()
    note.write_bytes(note.read_bytes() + HAND)
    probes = trace("ssh.log")
    copy = flow.pipeline(config)["steps"][-1]
    assert flow.cli(video) == 0
    updated = note.read_bytes()
    assert b"updated summary" in updated and updated.endswith(HAND)
    steps = flow.pipeline(config)["steps"]
    assert steps[-1] == copy and trace("ssh.log") == probes
    assert flow.cli(video) == 0 and flow.pipeline(config)["steps"] == steps


@pytest.fixture
def settings(config):
    return Settings(download_dir=Path.cwd() / "downloads", process_dir=Path.cwd() / "results")


def test_panel_archive(config, dashboard, vault, remote):
    archive_pipeline(config)
    [video] = panel.clips(dashboard, "clip.mp4")
    [key] = panel.ids(dashboard)
    assert panel.submit(dashboard, [key])[0] == 202
    assert panel.finished(dashboard, key)["status"] == "success"
    note = vault / f"{digest(video)}.md"
    assert properties(note)["source"] == "local" and b"first summary" in note.read_bytes()
    assert (remote / f"{digest(video)}.mp4").read_bytes() == video.read_bytes()
    steps = flow.pipeline(config)["steps"]
    assert flow.cli(video) == 0 and flow.pipeline(config)["steps"] == steps


def test_panel_archive_blocked(config, dashboard, vault, remote, monkeypatch):
    archive_pipeline(config)
    _, prior = panel.clips(dashboard, "a.mp4", "b.mp4")
    state, _ = panel.snapshot(dashboard, prior, "success")
    before = state.read_bytes()
    key, other = panel.ids(dashboard)
    monkeypatch.delenv(SUBDIR)
    assert panel.submit(dashboard, [key, other])[0] == 202
    assert panel.finished(dashboard, key) == dict(status="new", steps=[], manual="blocked")
    assert panel.finished(dashboard, other)["manual"] == "blocked"
    reason = flow.read(config.with_suffix("") / "batches/blocked.log")["reason"]
    assert reason.count(f"configuration error: {SUBDIR}: invalid or unsafe directory") == 2
    assert os.environ[VAULT] not in reason
    assert flow.snapshots(config) == [state] and state.read_bytes() == before
    assert not dashboard.settings.process_dir.exists() and not Path("ssh.log").exists()


def test_panel_archive_force(config, dashboard, vault, remote, wakes):
    archive_pipeline(config)
    [video] = panel.clips(dashboard, "clip.mp4")
    workflow.notify_saved(video, "title", "author", source="Redroid", card_date="2024-02-29")
    assert workflow.drain() == 0
    note = vault / f"{digest(video)}.md"
    expected = properties(note)
    note.write_bytes(HAND)
    assert flow.cli(video) == 1
    previous = flow.pipeline(config)["output_dir"]
    [key] = panel.ids(dashboard)
    assert panel.progress(dashboard, key)["steps"][1]["reason"] == "note markers invalid"
    assert panel.api(dashboard, panel.DETAIL + key)["logs"][1]["exit_code"] == 30
    note.unlink()
    assert panel.submit(dashboard, [key], "force")[0] == 202
    assert panel.finished(dashboard, key)["status"] == "success"
    assert flow.pipeline(config)["output_dir"] != previous and properties(note) == expected


@pytest.mark.parametrize("implementation", ["openrsync", "3.x"])
def test_copy_args(config, video, remote, monkeypatch, capsys, implementation):
    monkeypatch.setenv("IMPLEMENTATION", implementation)
    config.write_text(flow.builtin("ds8t"))
    special = [" ", "\n", "'", '"', ";", "$", "`", "*", "?", "[", "\\", "@", ":", "中"]
    for key, values in [
        (HOST, ["-option", ".prefix", "_foo", "user@host", "a/b", "name "]),
        (REMOTE, ["/", "relative", "/x/", "/-/x", "/x//a", "/./x", "/../x", "/.hidden"]),
    ]:
        base = os.environ[key]
        for value in [None, "", " ", *values, *(base + c for c in special)]:
            with monkeypatch.context() as patch:
                patch.setattr(subprocess, "Popen", flow.forbid)
                if value is None:
                    patch.delenv(key)
                else:
                    patch.setenv(key, value)
                assert direct("ds8t", video) == flow.cli(video) == 2
                err = capsys.readouterr().err
                assert key in err and "fake-1" not in err and "/archive" not in err
                assert not config.with_suffix("").exists() and not Path("out").exists()
    video = video.rename(video.with_name("-a ' $() `; 中文.mp4"))
    assert direct("ds8t", video) == 0
    [args] = trace("rsync.log")
    assert args[-2] == str(video)
    assert re.fullmatch(
        rf"fake-1:/archive/_clips-1/\.wx-dlh-{digest(video)}-[0-9a-f]{{32}}\.part", args[-1]
    )
    assert args[args.index("-e") + 1] == " ".join(SSH)
    assert set(args[:-2]) <= {"--partial", "--timeout=60", "--append", "-e", " ".join(SSH), "--"}
    assert {"--partial", "--timeout=60"} <= set(args)
    for call in trace("ssh.log"):
        assert call[:-1] == [*SSH[1:], "fake-1"]
        assert video.name not in call[-1]
    assert (remote / f"{digest(video)}.mp4").read_bytes() == video.read_bytes()
    assert (remote / f"{digest(video)}.mp4").stat().st_mode & 0o777 == 0o600


def test_copy_resume(video, remote, monkeypatch):
    final = remote / f"{digest(video)}.mp4"
    monkeypatch.setenv("FAULT", "interrupt")
    assert direct("ds8t", video) == 24 and not final.exists()
    [part] = remote.iterdir()
    assert part.read_bytes() == video.read_bytes()[:11]
    monkeypatch.delenv("FAULT")
    for bad in [b"different", video.read_bytes() + b"extra"]:
        part.write_bytes(bad)
        assert direct("ds8t", video) == 27 and part.read_bytes() == bad
    part.write_bytes(video.read_bytes()[:11])
    alias = remote / "alias"
    alias.hardlink_to(part)
    assert direct("ds8t", video) == 27
    alias.unlink()
    assert direct("ds8t", video) == 0
    assert trace("bytes") == [[part.name, 0, 11], [part.name, 11, video.stat().st_size - 11]]
    assert list(remote.iterdir()) == [final] and final.read_bytes() == video.read_bytes()
    probes = len(trace("ssh.log"))
    assert direct("ds8t", video) == 0
    assert len(trace("ssh.log")) == probes + 2
    final.write_bytes(b"owner")
    assert direct("ds8t", video) == 27 and final.read_bytes() == b"owner"
    final.unlink()
    final.symlink_to(video)
    assert direct("ds8t", video) == 27 and final.is_symlink()
    final.unlink()
    final.mkdir()
    assert direct("ds8t", video) == 27 and final.is_dir()
    assert len(trace("bytes")) == 2


def test_copy_staging(video, remote, monkeypatch, keep_video):
    monkeypatch.setenv("FAULT", "interrupt")
    assert direct("ds8t", video) == 24
    monkeypatch.delenv("FAULT")
    [record] = (Path("out") / video.stem).iterdir()
    [part] = remote.iterdir()
    receipt = record.read_bytes()
    assert re.fullmatch(rb"[0-9a-f]{32}", receipt) and receipt.decode() in part.name
    for invalid in (b"../../foreign; command", receipt * 2, b"!" * 32):
        record.write_bytes(invalid)
        assert direct("ds8t", video) == 27 and record.read_bytes() == invalid
    assert "foreign" not in Path("ssh.log").read_text()
    record.write_bytes(receipt)
    alias = Path("alias")
    alias.hardlink_to(record)
    assert direct("ds8t", video) == 27 and record.samefile(alias)
    record.unlink()
    record.symlink_to(alias.resolve())
    assert direct("ds8t", video) == 27 and record.is_symlink()
    record.unlink()
    alias.rename(record)
    original = part.rename(remote / "original")
    part.symlink_to(original)
    assert direct("ds8t", video) == 27 and part.is_symlink()
    part.unlink()
    original.rename(part)
    part.write_bytes(video.read_bytes())
    assert direct("ds8t", video) == 0 and len(trace("bytes")) == 1
    assert digest(next(remote.iterdir())) == digest(video)


@pytest.mark.parametrize("fault", ["deleted", "empty", "reboot", "reserved"])
def test_copy_restart(video, remote, monkeypatch, keep_video, fault):
    monkeypatch.setenv("FAULT", "reserved" if fault == "reserved" else "interrupt")
    assert direct("ds8t", video) == 24
    [part] = remote.iterdir()
    [record] = (Path("out") / video.stem).iterdir()
    if fault == "deleted":
        part.unlink()
    elif fault == "empty":
        record.write_bytes(b"")
    monkeypatch.setenv("FAULT", "reboot" if fault == "reboot" else "")
    assert direct("ds8t", video) == 0
    assert (
        not record.exists() and (remote / f"{digest(video)}.mp4").read_bytes() == video.read_bytes()
    )
    name, offset, sent = trace("bytes")[-1]
    assert offset == (11 if fault == "reboot" else 0)
    assert sent == video.stat().st_size - offset
    if fault == "empty":
        assert name != part.name and part.read_bytes() == video.read_bytes()[:11]
    else:
        assert name == part.name and not part.exists()


def test_copy_reserved_by_other(video, remote, monkeypatch, keep_video):
    monkeypatch.setattr(ds8t.secrets, "token_hex", lambda n: "ab" * n)
    occupied = remote / f".wx-dlh-{digest(video)}-{'ab' * 16}.part"
    occupied.write_bytes(video.read_bytes()[:11])
    for _ in range(2):
        assert direct("ds8t", video) == 27
        assert occupied.read_bytes() == video.read_bytes()[:11] and not Path("rsync.log").exists()


def test_copy_reservation_conflict(video, remote, monkeypatch, keep_video):
    monkeypatch.setenv("FAULT", "interrupt")
    assert direct("ds8t", video) == 24
    [part] = remote.iterdir()
    [record] = (Path("out") / video.stem).iterdir()
    token = record.read_bytes()
    part.unlink()
    monkeypatch.setenv("FAULT", "occupied")
    for _ in range(2):
        assert direct("ds8t", video) == 27
        assert part.read_bytes() == b"owner" and record.read_bytes() == token


def test_copy_replaced_during_append(video, remote, monkeypatch, keep_video):
    monkeypatch.setenv("FAULT", "replaced")
    assert direct("ds8t", video) == 27
    [part] = remote.glob("*.part")
    assert part.read_bytes() == video.read_bytes() and not list(remote.glob("*.mp4"))


@pytest.mark.parametrize("content", ["partial", "different", "same"])
def test_copy_existing_with_record(video, remote, monkeypatch, keep_video, content):
    monkeypatch.setenv("FAULT", "interrupt")
    assert direct("ds8t", video) == 24
    monkeypatch.delenv("FAULT")
    [record] = (Path("out") / video.stem).iterdir()
    [part] = remote.iterdir()
    data = video.read_bytes()
    final = remote / f"{digest(video)}.mp4"
    final.write_bytes(data)
    if content != "partial":
        part.write_bytes(data if content == "same" else b"x" * len(data))
    before = part.read_bytes()
    foreign = remote / ".wx-dlh-foreign.part"
    foreign.write_bytes(data)
    assert direct("ds8t", video) == 0 and len(trace("bytes")) == 1
    assert final.read_bytes() == foreign.read_bytes() == data
    if content == "same":
        assert not part.exists() and not record.exists()
    else:
        assert part.read_bytes() == before and record.exists()


@pytest.mark.parametrize(
    "fault", ["damaged", "short", "empty", "hardlink", "record-link", "part-link", "part-dir"]
)
def test_copy_skip_cleanup(video, remote, monkeypatch, keep_video, fault):
    monkeypatch.setenv("FAULT", "interrupt")
    assert direct("ds8t", video) == 24
    monkeypatch.delenv("FAULT")
    [record] = (Path("out") / video.stem).iterdir()
    [part] = remote.iterdir()
    final = remote / f"{digest(video)}.mp4"
    data = video.read_bytes()
    part.write_bytes(data)
    if fault in ("damaged", "short", "empty"):
        record.write_bytes({"damaged": bytes(32), "short": b"bad", "empty": b""}[fault])
        if fault != "empty":
            assert direct("ds8t", video) == 27
    elif fault == "hardlink":
        Path("alias").hardlink_to(record)
    elif fault == "record-link":
        record.symlink_to(record.rename(Path.cwd() / "alias"))
    else:
        part.unlink()
        if fault == "part-link":
            part.symlink_to(final)
        else:
            part.mkdir()
    final.write_bytes(data)
    before = record.read_bytes()
    for _ in range(2):
        assert direct("ds8t", video) == 0
        assert record.read_bytes() == before and final.read_bytes() == data
        assert record.is_symlink() == (fault == "record-link")
        assert record.lstat().st_nlink == (2 if fault == "hardlink" else 1)
        assert part.is_symlink() == (fault == "part-link")
        assert part.is_dir() if fault == "part-dir" else part.read_bytes() == data
        assert len(trace("rsync.log")) == 1


def test_copy_unsafe_target(video, remote, keep_video):
    original = remote.rename(remote.with_name("other"))
    remote.symlink_to(original, target_is_directory=True)
    assert direct("ds8t", video) == 27 and not list(original.iterdir())
    remote.unlink()
    original.rename(remote)
    Path("bin/ssh").unlink()
    assert direct("ds8t", video) == 28 and not Path("rsync.log").exists()


@pytest.mark.parametrize("mode, code", [("race", 0), ("same", 0), ("other", 27), ("after", 24)])
def test_copy_overlap(video, remote, monkeypatch, mode, code):
    final = remote / f"{digest(video)}.mp4"
    monkeypatch.setenv("FAULT", mode)
    if mode == "race":
        with ThreadPoolExecutor(2) as pool:
            attempts = [pool.submit(direct, "ds8t", video, root) for root in ("a", "b")]
            assert [task.result() for task in attempts] == [0, 0]
        assert len({item[0] for item in trace("bytes")}) == 2
        assert len(trace("published")) == 1
        assert list(remote.iterdir()) == [final]
    else:
        assert direct("ds8t", video) == code
        if mode == "after":
            [record] = (Path("out") / video.stem).iterdir()
            [duplicate] = remote.glob("*.part")
            assert duplicate.samefile(final)
            monkeypatch.delenv("FAULT")
            assert direct("ds8t", video) == 0
            assert not duplicate.exists() and not record.exists()
            assert len(trace("bytes")) == 1
    assert final.read_bytes() == (b"owner" if mode == "other" else video.read_bytes())


CLOSED = "rsync: connection unexpectedly closed"
PIPE = "rsync: [sender] write error: Broken pipe (32)"
FAILURES = [
    ("ssh:Could not resolve hostname", 20, "host unreachable"),
    ('ssh:Could not resolve host "fake-1"', 20, "host unreachable"),
    ("ssh:Could not resolve name fake-1 as address: failure", 20, "host unreachable"),
    ("ssh:connect_to fake-1: unknown host (failure)", 20, "host unreachable"),
    ("ssh:fake-1: unknown host. (failure)", 20, "host unreachable"),
    ("ssh:rsync: unknown host. (failure)", 20, "host unreachable"),
    (f"rsync:255:rsync: unknown host. (failure)\n{CLOSED}", 20, "host unreachable"),
    ("ssh:rsync-nas: unknown host. (failure)", 20, "host unreachable"),
    ("ssh:No route to host", 20, "host unreachable"),
    ("ssh:Connection refused", 20, "host unreachable"),
    ("ssh:Host is down", 20, "host unreachable"),
    ("ssh:Network is down", 20, "host unreachable"),
    (f"rsync:255:ssh: Connection refused\n{CLOSED}", 20, "host unreachable"),
    ("ssh:Permission denied (publickey)", 21, "authentication refused"),
    ("ssh:Too many authentication failures", 21, "authentication refused"),
    ("ssh:Permission denied (password)", 21, "authentication refused"),
    ("ssh:Permission denied (keyboard-interactive)", 21, "authentication refused"),
    (f"rsync:12:Permission denied (publickey)\n{CLOSED}", 21, "authentication refused"),
    *(
        (mode, 21, "authentication refused")
        for login in ("rsync", "rsync-backup", "rsyncuser", "alice")
        for mode in (
            f"ssh:{login}@fake-1: Permission denied (publickey,password).",
            f"rsync:255:{login}@fake-1: Permission denied (publickey,password).\n{CLOSED}",
        )
    ),
    ("missing", 22, "target directory missing"),
    (f"rsync:11:rsync: [receiver] No space left on device (28)\n{PIPE}", 23, "disk full"),
    ("interrupt", 24, "connection lost"),
    ("ssh:Connection to fake-1 closed by remote host.", 24, "connection lost"),
    (f"rsync:255:Connection to fake-1 closed by remote host.\n{CLOSED}", 24, "connection lost"),
    (f"rsync:12:{CLOSED}\nConnection reset by peer", 24, "connection lost"),
    (f"rsync:255:{CLOSED}", 24, "connection lost"),
    ("closed-part", 24, "connection lost"),
    ("closed-final", 24, "connection lost"),
    ("ssh:Received disconnect from fake-1 port 22:11: Bye", 24, "connection lost"),
    ("ssh:Disconnected from fake-1 port 22", 24, "connection lost"),
    ("corrupt", 25, "checksum mismatch"),
    ("changed", 25, "checksum mismatch"),
    ("rsync:30:rsync error: timeout in data send/receive", 26, "timeout"),
    (f"rsync:30:{PIPE}", 26, "timeout"),
    (f"rsync:35:{CLOSED}", 26, "timeout"),
    ("ssh:Connection timed out", 26, "timeout"),
    ("other", 27, "remote conflict"),
    ("ssh:Unknown failure", 28, "transfer failed"),
    ("ssh:Permission denied, please try again.", 28, "transfer failed"),
    (f"ssh:{PIPE}", 28, "transfer failed"),
    (f"rsync:127:rsync: not found\n{CLOSED}", 28, "transfer failed"),
    (f"rsync:126:rsync: Permission denied\n{CLOSED}", 28, "transfer failed"),
    (f"rsync:11:rsync: [receiver] Disk quota exceeded\n{PIPE}", 28, "transfer failed"),
    (f"rsync:11:rsync: [receiver] File too large\n{PIPE}", 28, "transfer failed"),
    (f"rsync:12:rsync: [receiver] Input/output error\n{CLOSED}", 28, "transfer failed"),
    (f"rsync:12:{CLOSED}", 28, "transfer failed"),
    (f"rsync:12:Permission denied, please try again.\n{CLOSED}", 28, "transfer failed"),
    ("rsync:12:rsync: Permission denied (publickey)", 28, "transfer failed"),
    ("rsync:12:rsync error: Connection refused", 28, "transfer failed"),
    ("rsync:12:rsync error: Broken pipe", 28, "transfer failed"),
    ("rsync:12:rsync warning: Broken pipe", 28, "transfer failed"),
    ("rsync:12:rsync(123): error: Broken pipe", 28, "transfer failed"),
    ("rsync:12:rsync[123] (sender) Broken pipe", 28, "transfer failed"),
    ("ssh:Host key verification failed.", 28, "transfer failed"),
    ("ssh:Connection to fake-1 closed.", 28, "transfer failed"),
    ("ssh:Connection corrupted", 28, "transfer failed"),
    ("rsync:23:rsync: open failed: Permission denied (13)", 28, "transfer failed"),
    ("ssh:Bad configuration option: ConnectTimeout", 28, "transfer failed"),
    ("unsupported", 28, "transfer failed"),
    ("malformed", 28, "transfer failed"),
    ("sleep", None, "timeout"),
]


@pytest.fixture
def keep_video(video):
    raw, checksum, identity = video.read_bytes(), digest(video), video.stat().st_ino

    def check():
        assert video.stat().st_ino == identity and not video.is_symlink()
        assert video.read_bytes() == raw and digest(video) == checksum

    yield check
    check()


@pytest.mark.parametrize("mode,code,reason", FAILURES)
def test_copy_failures(config, video, remote, monkeypatch, capsys, keep_video, mode, code, reason):
    config.write_text(flow.builtin("ds8t") + ("timeout=2\n" if mode == "sleep" else ""))
    if mode == "missing":
        remote.rmdir()
    monkeypatch.setenv("FAULT", mode)
    assert flow.cli(video) == 1
    [state] = flow.snapshots(config)
    [step] = flow.pipeline(config)["steps"]
    log = state.parent / step["log"]
    for record in [step, flow.read(log)]:
        assert (record["reason"], record["exit_code"]) == (reason, code)
        assert record["status"] == "failed"
    err = capsys.readouterr().err
    assert f"ds8t: {reason}" in err
    for private in ["private detail", "fake-1", "/archive/", "BatchMode"]:
        assert private not in err + log.read_text() + state.read_text()
    if mode == "sleep":
        flow.until(lambda: not flow._running(int(Path("child").read_text())))
    if mode == "closed-final":
        assert (remote / f"{digest(video)}.mp4").read_bytes() == video.read_bytes()
    elif mode not in ("changed", "other"):
        assert not list(remote.glob("*.mp4"))
    if mode == "closed-part":
        [part] = remote.glob("*.part")
        assert part.read_bytes() == video.read_bytes()


def test_copy_retry(config, video, remote, wakes, monkeypatch, capsys, keep_video):
    config.write_text(
        flow.AUTO
        + flow.recording(Path.cwd(), "before")
        + '[[pipelines.local.steps]]\nname="copy"\nuses="ds8t"\ncontinue_on_error=true\n'
        + flow.recording(Path.cwd(), "after")
    )
    monkeypatch.setenv("FAULT", "interrupt")
    workflow.notify_saved(video)
    [ticket] = flow.queue(config)
    assert workflow.drain() == 0
    batch = config.with_suffix("") / "batches" / (ticket.stem + ".log")
    assert flow.read(batch)["reason"] == "local: copy: connection lost"
    assert "private detail" not in batch.read_text()
    keep_video()
    before = flow.pipeline(config)["steps"]
    monkeypatch.delenv("FAULT")
    workflow.notify_saved(video)
    assert workflow.drain() == 0 and len(trace("bytes")) == 1
    assert flow.cli(video) == 0
    after = flow.pipeline(config)["steps"]
    assert after[0] == before[0] and after[2] == before[2] and after[1]["log"] != before[1]["log"]
    assert Path("calls").read_text().splitlines() == ["before", "after"]
    assert trace("bytes")[1][1] == 11
    probes = trace("ssh.log")
    assert flow.cli(video) == 0 and trace("ssh.log") == probes
    output = capsys.readouterr().out
    assert "skipped=1" in output and "ds8t reused" in output
    for variable, value in [(HOST, "fake.2"), (REMOTE, "/archive/second")]:
        monkeypatch.setenv(variable, value)
        (remote.parent / "second").mkdir(exist_ok=True)
        assert flow.cli(video) == 0 and len(trace("ssh.log")) > len(probes)
        probes = trace("ssh.log")


def test_keep_video(config, video, vault, remote, monkeypatch, keep_video):
    summary(video)
    assert direct("obsidian", video) == 0
    keep_video()
    next(vault.iterdir()).write_bytes(HAND)
    assert direct("obsidian", video) == 30
    keep_video()
    config.write_text(flow.builtin("ds8t"))
    with monkeypatch.context() as patch:
        patch.delenv(HOST)
        assert flow.cli(video) == 2
    keep_video()
    assert flow.cli(video) == 0
    keep_video()
    assert flow.cli(video) == 0
    keep_video()
    (remote / f"{digest(video)}.mp4").write_bytes(b"other")
    assert direct("ds8t", video) == 27


def test_archive_cli(config, video, vault, remote, wakes, monkeypatch, capsys):
    config.write_text(flow.builtin("ds8t", auto=True))
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", flow.forbid)
        assert flow.cli(video, "--dry-run") == 0
        assert "ds8t" in capsys.readouterr().out
        assert not config.with_suffix("").exists()
        assert not list(vault.iterdir()) and not list(remote.iterdir())
        invalid = video.with_name("invalid.mp4")
        invalid.write_bytes(b"bad")
        link = video.with_name("linked.mp4")
        link.symlink_to(video)
        for target in (invalid, link, video.with_suffix(".txt")):
            for cmd in ("obsidian", "ds8t"):
                assert direct(cmd, target) != 0
        workflow.notify_saved(video, "private", "owner")
        [ticket] = flow.queue(config)
        assert all(
            s not in ticket.read_text() for s in ("fake-1", "/archive/", "private", "source")
        )
        patch.delenv(HOST)
        Path(".env").write_text(f"{HOST}=ignored\n")
        assert direct("ds8t", video) == 2
        assert workflow.drain() == 0
        [batch] = config.with_suffix("").glob("batches/*.log")
        assert HOST in flow.read(batch)["reason"] and flow.read(batch)["failed"] == 1
    assert not flow.snapshots(config)
    with monkeypatch.context() as patch:
        patch.delenv(HOST)
        workflow.notify_saved(video)
    assert workflow.drain() == 0
    assert flow.pipeline(config)["status"] == "success"
    assert not Path("out").exists()


def test_note_overlap_runners(config, video, vault, wakes):
    script = Path.cwd() / "summary.py"
    script.write_text(
        """import pathlib, sys, time
home, bundle = map(pathlib.Path, sys.argv[1:])
(home / "ready").touch()
deadline = time.monotonic() + 15
while not (home / "release").exists():
    assert time.monotonic() < deadline
    time.sleep(0.01)
(bundle / "summary.md").write_text("complete")
"""
    )
    config.write_text(
        flow.AUTO
        + flow.command(sys.executable, str(script), str(Path.cwd()), "{out}")
        + '[[pipelines.local.steps]]\nname="note"\nuses="obsidian"\n'
    )
    workflow.notify_saved(video, "queued")
    worker = flow.process("-m", "wx_dlh.workflow")
    try:
        flow.until(Path("ready").exists)
        manual = flow.process(
            "-c",
            """from pathlib import Path
import sys
from wx_dlh import workflow
from wx_dlh.__main__ import main
lock = workflow._lock
def waiting(root):
    Path("waiting").touch()
    return lock(root)
workflow._lock = waiting
raise SystemExit(main(["workflow", "local", sys.argv[1]]))
""",
            video,
        )
        flow.until(Path("waiting").exists)
        assert manual.poll() is None and not list(vault.iterdir())
    finally:
        Path("release").touch()
    flow.finish(worker)
    assert "skipped=1" in flow.finish(manual)
    [note] = vault.iterdir()
    assert properties(note)["title"] == "queued" and b"complete" in note.read_bytes()


def test_archive_destinations_readme():
    text = (flow.ROOT / "README.md").read_text(encoding="utf-8")
    archive = text.split("#### 将摘要写入 Obsidian")[1].split("## 目录")[0]
    vault_row = next(line for line in archive.splitlines() if VAULT in line).replace("`", "")
    assert "末尾不要加 /" in vault_row
    assert "受阻" in archive and "workflows/batches/blocked.log" in archive


def test_archive_readme(config, video, vault, remote, monkeypatch, request, capsys):
    text = (flow.ROOT / "README.md").read_text(encoding="utf-8")
    examples = text.split("### 可配置的后处理流水线")[1].split("## 目录")[0].split("```toml\n")
    assert len(examples) == 3
    archive = examples[2]
    assert "笔记权限为 600" in archive and "远端视频权限为 600" in archive
    assert "note write failed" in archive and ".wx-dlh-*.tmp" in archive
    assert ".wx-dlh-*.part" in archive and ".ds8t-*" in archive
    assert "校验值.mp4" in archive and "删除暂存件无效" in archive
    assert "若内容不同，或是符号链接、目录等非普通文件，请核对后移走该项" in archive
    assert "同内容硬链接无需移走" in archive
    assert "读不出标识" in archive and "只会让复制从头开始" in archive
    config.write_text(examples[2].split("```")[0], encoding="utf-8")
    workflow.notify_saved(video)
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", flow.forbid)
        for name, steps in [("archive", "summarize obsidian ds8t"), ("copy", "ds8t")]:
            assert flow.cli(video, "--dry-run", name=name) == 0
            assert capsys.readouterr().out == f"{video}: {steps}\n"
    assert not config.with_suffix("").exists()
    assert not Path("results").exists() and not Path("ssh.log").exists()
    run, popen = subprocess.run, subprocess.Popen
    calls = request.getfixturevalue("inline")
    step = summary_cli.run_step

    def dispatch(argv, *args, **kwargs):
        with monkeypatch.context() as patch:
            if argv[3] == "ds8t":
                patch.setattr(subprocess, "run", run)
                patch.setattr(subprocess, "Popen", popen)
            return step(argv, *args, **kwargs)

    monkeypatch.setattr(summary_cli, "run_step", dispatch)
    for name in ("archive", "copy"):
        assert flow.cli(video, name=name) == 0
    assert calls == ["summarize", "obsidian", "ds8t", "ds8t"]
    assert len(trace("bytes")) == 1
    assert properties(next(vault.iterdir()))["source"] == "local"
    assert digest(next(remote.iterdir())) == digest(video)
