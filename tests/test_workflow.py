"""Offline workflow contracts. Only synthetic MP4 headers and local stand-ins."""

import errno
import io
import json
import os
import random
import runpy
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from email.message import Message
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from tests import test_redroid as device
from tests.test_redroid import replay as replay
from tests.test_redroid import tablet as tablet
from tests.test_summarize import _FAKE_CLI, _running
from wx_dlh import downloader, redroid, server, summarize, summary_cli, workflow
from wx_dlh import pipeline as capture
from wx_dlh.__main__ import main
from wx_dlh.capture import Media
from wx_dlh.config import Settings

ROOT = Path(__file__).resolve().parents[1]
HEADER = b"0000ftypisom"
LOCAL = '[pipelines.local]\n[[pipelines.local.steps]]\nname="frames"\nuses="shots"\n'


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.setenv("WX_DLH_PROCESS_DIR", str(tmp_path / "results"))
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "wx-dlh/workflows.toml"
    path.parent.mkdir(parents=True)
    return path


def cli(*targets, name="local"):
    return main(["workflow", name, *map(str, targets)])


def command(*argv, name="one", **options):
    step = f'[[pipelines.local.steps]]\nname="{name}"\nrun={json.dumps(argv)}\n'
    return step + "".join(f"{k}={json.dumps(v)}\n" for k, v in options.items())


def forbid(*args, **kwargs):
    pytest.fail("unexpected launch")


def test_config_source(config, video, monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "Popen", forbid)
    Path("downloads").mkdir()
    for folder in [Path.cwd(), Path("downloads")]:
        (folder / "workflows.toml").write_text(LOCAL)
    Path(".env").write_text(f"XDG_CONFIG_HOME={Path.cwd()}\n")
    assert cli(video, "--dry-run") == 2
    assert not config.with_suffix("").exists()
    config.write_text(LOCAL)
    assert cli(video, "--dry-run") == 0
    config.write_text(LOCAL + LOCAL.replace("local", "other"))
    assert cli(video, "--dry-run", name="other") == 0
    config.unlink()
    config.symlink_to(Path.cwd() / "workflows.toml")
    assert cli(video, "--dry-run") == 2
    monkeypatch.setenv("XDG_CONFIG_HOME", "config")
    assert cli(video, "--dry-run") == 2
    assert "XDG_CONFIG_HOME" in capsys.readouterr().err
    monkeypatch.delenv("XDG_CONFIG_HOME")
    default = Path.home() / ".config/wx-dlh/workflows.toml"
    default.parent.mkdir(parents=True)
    default.write_text(LOCAL)
    assert cli(video, "--dry-run") == 0


@pytest.mark.parametrize(
    "bad",
    [
        "!!!",
        'unknown="private"',
        'uses="private"',
        'uses="extract"\nrun=["private"]',
        "",
        "run=[]",
        'run=["private", 4]',
        'uses="shots"\ntimeout=true',
        'uses="shots"\ntimeout=0',
        'uses="shots"\ncontinue_on_error=1',
        'uses="shots"\n[[pipelines.other.steps]]\nname="two"\nuses="shots"',
        'uses="shots"\n[[pipelines.other.steps]]\nname="bad name"\nuses="shots"',
        'uses="shots"\n[pipelines.third]\non=["private"]\nsteps=[]',
    ],
)
def test_config_error(config, video, bad, monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "Popen", forbid)
    config.write_text(LOCAL + '[[pipelines.other.steps]]\nname="two"\n' + bad)
    assert cli(video) == 2
    error = capsys.readouterr().err
    assert "workflows.toml" in error and ("pipelines" in error or "line" in error)
    assert "private" not in error
    assert not config.with_suffix("").exists()


@pytest.mark.parametrize(
    "run",
    [
        '"private"',
        '[""]',
        '["{video}"]',
        '["x{out}"]',
        '["tool","{title}"]',
        '["tool","\\u0000"]',
        '["/bin/sh","-c","private"]',
        '["cmd.exe","/c","private"]',
        '["Powershell","-Command","private"]',
        '["job.BAT"]',
        '["job.cmd"]',
    ],
)
def test_run_rejected(config, run, video, monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "Popen", forbid)
    config.write_text(f'[[pipelines.local.steps]]\nname="x"\nrun={run}')
    assert cli(video) == 2
    assert "private" not in capsys.readouterr().err


def test_targets(config, tmp_path, capsys):
    config.write_text(LOCAL)
    folder = tmp_path / "videos"
    sub = folder / "sub"
    sub.mkdir(parents=True)
    a, b = folder / "a.Mp4", folder / "b.mp4"
    assert cli(folder, "--dry-run") == 2
    assert cli(a, "--dry-run") == 2
    for path in [b, a, sub / "nested.mp4", folder / "part.mp4.part"]:
        path.write_bytes(HEADER)
    (folder / "link.mp4").symlink_to(a)
    assert cli(a, name="unknown") == 2
    for targets, expected in [([b], [b]), ([b, a, folder], [b, a]), ([folder], [a, b])]:
        assert cli(*targets, "--dry-run") == 0
        assert capsys.readouterr().out.splitlines() == [f"{p}: frames" for p in expected]


def test_preview(config, video, monkeypatch, capsys):
    config.write_text(command(sys.executable, "-V") + command(sys.executable, "-V", name="two"))

    def preview(expected, *flags):
        before = {p: p.stat().st_mtime_ns for p in Path.cwd().rglob("*")}
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", forbid)
            assert cli(video, "--dry-run", *flags) == 0
        assert capsys.readouterr().out.strip() == f"{video}: {expected}"
        assert before == {p: p.stat().st_mtime_ns for p in Path.cwd().rglob("*")}

    preview("one two")
    assert cli(video) == 0
    capsys.readouterr()
    preview("skipped")
    preview("one two", "--force")


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs unprivileged POSIX")
def test_preview_unreadable_state(config, video, tmp_path, capsys):
    config.write_text(command(sys.executable, "-V"))
    assert cli(video) == 0
    [state] = snapshots(config)

    def files():
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    before = files()
    state.chmod(0)
    try:
        assert cli(video, "--dry-run") == 2
        assert str(state) in capsys.readouterr().err
    finally:
        state.chmod(0o600)
    after = files()
    assert config.with_suffix("") / "batches/blocked.log" not in after
    assert after == before


@pytest.mark.parametrize("flags", [("--dry-run",), ()], ids=["preview", "manual"])
@pytest.mark.parametrize("existing", [False, True])
def test_closed_output(config, video, flags, existing, monkeypatch, capsys):
    config.write_text(command(sys.executable, "-V"))
    log = config.with_suffix("") / "batches/blocked.log"
    if existing:
        log.parent.mkdir(parents=True)
        log.write_bytes(b"previous")
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "wb") as output:
        result = subprocess.run(
            [sys.executable, "-u", "-m", "wx_dlh", "workflow", "local", video, *flags],
            stdout=output,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
    assert result.returncode == 2
    assert log.read_bytes() == b"previous" if existing else not log.exists()
    assert result.stderr.strip() == f"workflow: {os.strerror(errno.EPIPE)}"

    def disconnected(text):
        raise OSError(errno.EIO, "private detail")

    with monkeypatch.context() as patch:
        patch.setattr(sys.stdout, "write", disconnected)
        assert cli(video, *flags) == 2
    assert capsys.readouterr().err.strip() == f"workflow: {os.strerror(errno.EIO)}"
    assert log.read_bytes() == b"previous" if existing else not log.exists()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def snapshots(config):
    return list(config.with_suffix("").glob("videos/*/state.json"))


def pipeline(config):
    [path] = snapshots(config)
    return read(path)["pipelines"]["local"]


def recording(tmp_path, *labels):
    script = tmp_path / "record.py"
    script.write_text(
        "import sys, pathlib\n"
        "with pathlib.Path(sys.argv[1]).open('a') as log: print(sys.argv[2], file=log)\n"
        "sys.exit(int(pathlib.Path(sys.argv[3]).name.startswith('bad')))\n"
    )
    return "".join(
        command(
            sys.executable, str(script), str(tmp_path / "calls"), label, "{video}", name=label[0]
        )
        for label in labels
    )


def test_resume(config, tmp_path, video, capsys):
    config.write_text(recording(tmp_path, "a", "b", "c"))

    def attempt(want, *flags):
        (tmp_path / "calls").write_text("")
        assert cli(video, *flags) == 0
        assert Path("calls").read_text().splitlines() == want.split()
        return pipeline(config)

    first = attempt("a b c")
    config.write_text(config.read_text() + "# note\n")
    reused = attempt("")
    assert reused == dict(first, manual_ns=reused["manual_ns"])
    config.write_text(recording(tmp_path, "a", "b2", "c"))
    second = attempt("b2 c")
    assert second["steps"][0] == first["steps"][0]
    assert second["steps"][1]["log"] != first["steps"][1]["log"]
    config.write_text(recording(tmp_path, "c", "b2", "a"))
    attempt("c b2 a")
    video.write_bytes(HEADER + b"replacement")
    new = attempt("c b2 a")
    forced = attempt("c b2 a", "--force")
    assert len({p["output_dir"] for p in [first, new, forced]}) == 3
    [path] = snapshots(config)
    path.write_text('{"version":1}')
    assert cli(video) == 1
    assert path.read_text() == '{"version":1}'
    assert "state" in capsys.readouterr().err


@pytest.mark.parametrize("keep", [True, False])
@pytest.mark.parametrize("failure", ["missing", "exit", "timeout"])
def test_failure_policy(config, tmp_path, video, capsys, failure, keep):
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(HEADER)
    good = tmp_path / "good.mp4"
    good.write_bytes(HEADER)
    if failure == "exit":
        step = recording(tmp_path, "a")
    elif failure == "timeout":
        step = command(
            sys.executable,
            "-c",
            "import sys,time;time.sleep(30 if 'bad.mp4' in sys.argv[1] else 0)",
            "{video}",
            name="a",
            timeout=1,
        )
    else:
        step = command("wx-dlh-missing-test-command", name="a")
    config.write_text(step + f"continue_on_error={json.dumps(keep)}\n" + recording(tmp_path, "z"))
    if failure != "missing":
        assert cli(video) == 0
        capsys.readouterr()
        assert cli(bad, good, video) == 1
        assert "success=1 failed=1 skipped=1" in capsys.readouterr().out
    else:
        assert cli(bad) == 1
    state = next(read(p) for p in snapshots(config) if read(p)["video"] == str(bad))
    first, last = state["pipelines"]["local"]["steps"]
    assert first["status"] == "failed" and first["reason"]
    if failure == "timeout":
        assert "timeout" in first["reason"]
    assert last["status"] == ("failed" if keep else "skipped")


def test_run_argv(config, tmp_path, video):
    target = video.rename(tmp_path / "-{out} a b.mp4")
    script = tmp_path / "fake tool.py"
    script.write_text(
        "import sys,json,os,pathlib\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps([sys.argv[2:],os.getcwd(),"
        " os.environ['WX_DLH_TITLE'],os.environ['WX_DLH_AUTHOR']]))\n"
        "print('sensitive output')\n"
    )
    config.write_text(
        command(
            sys.executable,
            str(script),
            str(tmp_path / "args"),
            "private={video}:{out}",
            "{video}",
            "--",
            "",
        )
    )
    assert cli(target) == 0
    output = pipeline(config)["output_dir"]
    argv, cwd, title, author = read(Path("args"))
    assert argv == [f"private={target}:{output}", str(target), "--", ""]
    assert Path(cwd) == ROOT and title == author == ""
    [path] = snapshots(config)
    log = path.parent / pipeline(config)["steps"][0]["log"]
    assert "private=" not in path.read_text() + log.read_text()
    assert "sensitive output" not in log.read_text()


def test_state_snapshot(config, video, tmp_path, monkeypatch):
    config.write_text(recording(tmp_path, "a", "b"))
    assert cli(video) == 0
    [path] = snapshots(config)
    before = path.read_bytes()
    state = read(path)
    assert (state["version"], state["video"], state["size"], state["mtime_ns"]) == (
        1,
        str(video),
        video.stat().st_size,
        video.stat().st_mtime_ns,
    )
    for step in pipeline(config)["steps"]:
        assert step["started_at"] <= step["finished_at"]
        assert step["status"] == "success" and step["exit_code"] == 0
        assert "success" in (path.parent / step["log"]).read_text()
    original = os.replace

    def fail(src, dst):
        if Path(dst) == path:
            raise OSError()
        original(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        assert cli(video, "--force") != 0
    assert path.read_bytes() == before
    other = tmp_path / "elsewhere" / video.name
    other.parent.mkdir()
    other.write_bytes(HEADER)
    assert cli(other) == 0
    assert len({read(p)["pipelines"]["local"]["output_dir"] for p in snapshots(config)}) == 2


def builtin(*names, auto=False):
    body = "[pipelines.local]\n" + ('on=["download"]\n' if auto else "")
    return body + "".join(
        f'[[pipelines.local.steps]]\nname="{name}"\nuses="{name}"\n' for name in names
    )


@pytest.fixture
def fake_tools(config, ffmpeg, monkeypatch):
    ffmpeg.rules.append(("tesseract", "synthetic OCR\n"))
    monkeypatch.setattr(subprocess, "run", ffmpeg)
    monkeypatch.setattr(subprocess, "Popen", forbid)

    def model(text, shots, **kwargs):
        assert text.strip() == "synthetic OCR"
        assert shots.shots and all(shot.path.exists() for shot in shots.shots)
        return summarize.Summary("synthetic summary")

    monkeypatch.setattr(summarize, "summarize", model)
    return ffmpeg


@pytest.mark.parametrize("standalone", [False, True])
def test_builtin_steps(config, video, fake_tools, monkeypatch, standalone):
    names = ["summarize"] if standalone else ["shots", "extract", "summarize"]
    config.write_text(builtin(*names))
    calls = []

    def step(argv, cwd, env, timeout, started, **kwargs):
        assert argv[:3] == [sys.executable, "-m", "wx_dlh"] and timeout == 600
        assert argv[4:6] == [str(video), "--out"]
        calls.append(argv[3])
        return main(argv[3:])

    monkeypatch.setattr(summary_cli, "run_step", step)
    assert cli(video) == 0
    folder = Path(pipeline(config)["output_dir"])
    assert calls == names and folder.name == video.stem
    assert read(folder / "shots.json")["shots"]
    assert (folder / "text.txt").read_text().strip() == "synthetic OCR"
    assert "synthetic summary" in (folder / "summary.md").read_text()
    assert len(fake_tools.calls_matching("-frames:v")) == len(
        fake_tools.calls_matching("tesseract")
    )
    assert len(fake_tools.calls_matching("tesseract")) == len(list(folder.glob("*.jpg")))
    assert cli(video) == 0 and calls == names
    (folder / "text.txt").unlink()
    calls.clear()
    assert cli(video) == 0 and calls == names[-2:]
    assert (folder / "text.txt").exists()
    calls.clear()
    assert cli(video, "--force") == 0 and calls == names
    assert Path(pipeline(config)["output_dir"]) != folder
    assert (folder / "summary.md").exists()
    monkeypatch.setattr(summarize, "summarize", lambda *a, **kw: summarize.Summary(""))
    assert cli(video, "--force") == 1
    assert pipeline(config)["steps"][-1]["exit_code"] == 1


def test_process_compat(config, video, fake_tools, capsys, monkeypatch):
    config.write_text("[broken")
    args = ["process", str(video)]
    folder = Path("results") / video.stem
    assert main(args) == 0
    out, err = capsys.readouterr()
    assert not err and "-> summary.md" in out and (folder / "summary.md").is_file()
    original = (folder / "summary.md").read_bytes()
    grabs = len(fake_tools.calls_matching("-frames:v"))
    monkeypatch.setattr(summarize, "summarize", forbid)
    assert main([*args, "--no-summary"]) == 0
    assert len(fake_tools.calls_matching("-frames:v")) == grabs
    monkeypatch.setattr("wx_dlh.extract.ocr_image", lambda *a, **kw: "")
    assert main([*args, "--no-summary", "--redo"]) == 1
    assert "nothing was read" in capsys.readouterr().out
    assert len(fake_tools.calls_matching("-frames:v")) == 2 * grabs

    def fail(*args, **kwargs):
        raise summarize.SummarizeError("model failed")

    monkeypatch.setattr(summarize, "summarize", fail)
    assert main(args) == 1 and capsys.readouterr().err == "model failed\n"
    assert (folder / "summary.md").read_bytes() == original
    assert not config.with_suffix("").exists()


def until(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.01)


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="POSIX process groups")
@pytest.mark.parametrize("stage", ["external", "shots", "preflight", "summary"])
def test_step_timeout(config, video, tmp_path, monkeypatch, stage):
    # No host binaries on PATH. A subscription CLI has its own session inside summarize.
    from tests.conftest import PROBE_OUTPUT, SCENE_OUTPUT

    def tool(name, code):
        with os.fdopen(
            os.open(tmp_path / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700), "w"
        ) as f:
            f.write(f"#!{sys.executable}\n" + code)

    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("WX_DLH_PROVIDER", "claude-cli")
    monkeypatch.setenv("WX_DLH_CLAUDE_CLI_MODEL", "fake")
    tool("claude", _FAKE_CLI)
    Path("target").write_text(stage)
    tool(
        "ffmpeg",
        f"import sys,pathlib\nif '-frames:v' in sys.argv: "
        "pathlib.Path(sys.argv[-1]).write_bytes(bytes([255,216,255]))\n"
        f"else: print({SCENE_OUTPUT!r})",
    )
    tool("tesseract", "print('synthetic OCR')")
    if stage in ("preflight", "summary"):
        tool("ffprobe", f"print({PROBE_OUTPUT!r})")
        config.write_text(builtin("summarize") + "timeout=2\n")
    else:
        tool(
            "ffprobe", _FAKE_CLI.replace('if stage != (home / "target").read_text():', "if False:")
        )
        config.write_text(
            builtin("shots") + "timeout=1\n"
            if stage == "shots"
            else command("ffprobe", "x", "y", timeout=1)
        )
    assert cli(video) == 1
    step = pipeline(config)["steps"][0]
    assert step["reason"] == "timeout" and step["status"] == "failed"
    parent, grandchild, _ = read(tmp_path / "info")
    pid = int(Path("pid").read_text())
    until(lambda: not _running(pid) and not _running(grandchild))
    with pytest.raises(ChildProcessError):
        os.waitpid(step["pid"], os.WNOHANG)
    if stage in ("preflight", "summary"):
        assert parent == step["pid"]
        assert Path("calls").read_text().splitlines() == (
            ["preflight"] if stage == "preflight" else ["preflight", "summary"]
        )


def test_step_timeout_isolation(config, video, monkeypatch):
    config.write_text(command(sys.executable, "-V"))
    monkeypatch.setattr(subprocess, "Popen", forbid)
    monkeypatch.delattr(os, "killpg", raising=False)
    assert cli(video) == 1
    assert "isolate" in pipeline(config)["steps"][0]["reason"]


AUTO = '[pipelines.local]\non=["download"]\n'
TWO = (
    builtin("shots", auto=True)
    + LOCAL.replace("local", "manual")
    + builtin("extract", auto=True).replace("local", "last")
)
TWO_WITH_COMMAND = TWO.replace('uses="shots"', f"run={json.dumps([sys.executable, '-V'])}", 1)
URL = "https://cdn.invalid/test"
TITLE = """--title "a" '; $(echo unsafe)
{video} {out}"""
MEDIA = dict(url=URL, decode_key="12345", url_token="?secret", description=TITLE, nickname="中文")
HOST = "127.0.0.1:8709"
HERE = "http://" + HOST


def transfer(url, dest, **kwargs):
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(HEADER)
    return downloader.DownloadResult(dest, len(HEADER), 0, len(HEADER), HEADER, 0.1)


def queue(config):
    return sorted(config.with_suffix("").glob("queue/*.json"))


@pytest.fixture
def wakes(config, monkeypatch):
    Path("captures").mkdir()
    Path("captures/captures-test.jsonl").write_text(json.dumps({"media": [MEDIA]}))
    calls = []

    def wake(*args, **kwargs):
        assert queue(config)
        calls.append((args, kwargs))

    monkeypatch.setattr(workflow, "_wake", wake, raising=False)
    monkeypatch.setattr(downloader, "download", transfer)
    return calls


@pytest.mark.parametrize("source", ["capture", "download", "record", "dashboard"])
def test_saved_video(config, wakes, source):
    config.write_text(TWO_WITH_COMMAND)
    if source == "capture":
        runner = capture.CaptureRunner(Path("downloads"), download=transfer)
        runner.on_finished = lambda: wakes.append("finished")
        runner._fetch(Media(**MEDIA))
        runner.close()
        assert wakes.pop() == "finished" and len(runner.results) == 1
    elif source == "dashboard":
        dash = server.Dashboard(Settings.from_env(), download=transfer)
        assert post(dash, HERE)[0] == 202
        dash.close()
    else:
        assert (
            main(
                [
                    "download",
                    *([URL, "--key", "123"] if source == "download" else ["--from-capture"]),
                ]
            )
            == 0
        )
    [path] = queue(config)
    task = read(path)
    assert list(task["pipelines"]) == ["local", "last"] and len(wakes) == 1
    assert task["title"] == ("" if source == "download" else TITLE)
    assert task["author"] == ("" if source == "download" else "中文")
    assert Path(task["video"]).read_bytes() == HEADER
    assert task["output"] == str(Path.cwd() / "results")
    assert "secret" not in path.read_text() and "decode_key" not in task


def test_no_trigger(config, wakes, monkeypatch):
    args = ["download", URL, "--key", "123", "--force", "--out", "clip.mp4"]
    assert main(args) == 0
    for text in [LOCAL, LOCAL.replace("[pipelines.local]", "[pipelines.local]\non=[]")]:
        config.write_text(text)
        assert main(args) == 0
    assert not config.with_suffix("").exists()
    config.write_text(TWO)
    assert main([*args, "--no-decrypt"]) == 0
    assert main([*args[:-1], "clip.mp4.part"]) == 0
    assert main([arg for arg in args if arg != "--force"]) == 1

    def failure(*args, **kw):
        raise OSError()

    monkeypatch.setattr(downloader, "download", failure)
    assert main(args) == 1
    for fail in [False, True]:
        dash = server.Dashboard(Settings.from_env(), download=failure if fail else transfer)
        if not fail:
            dest = dash.destination(dash.find(URL))
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(HEADER)
        status, body = post(dash, HERE, overwrite=fail)
        dash.close()
        assert status == 202
        assert dash._jobs[body["id"]].state == ("failed" if fail else "skipped")
    assert not queue(config) and not wakes


def post(
    dash,
    origin,
    host=HOST,
    url=URL,
    overwrite=False,
    *,
    address=("127.0.0.1", 8709),
    body=None,
    length=None,
    path="/api/download",
    automatic=False,
):
    handler = object.__new__(server.DashboardHandler)
    handler.server = SimpleNamespace(server_address=address, dashboard=dash)
    handler.path = path
    handler.headers = Message()
    for key, values in [("Origin", origin), ("Host", host)]:
        for value in values if isinstance(values, list) else [values]:
            if value is not None:
                handler.headers[key] = value
    handler.headers["Referer"] = HERE
    handler.headers["X-Forwarded-Host"] = HOST
    if body is None:
        body = json.dumps(dict(url=url, overwrite=overwrite, automatic=automatic)).encode()
    handler.headers["Content-Length"] = str(len(body) if length is None else length)
    handler.rfile = io.BytesIO(body)
    reply = []
    handler._send_json = lambda *args: reply.append(args)
    handler.do_POST()
    if reply[0][0] == 403:
        assert handler.close_connection and handler.rfile.tell() == 0
    return reply[0]


PANEL_HOSTS = [
    (HOST, ("127.0.0.1", 8709)),
    ("localhost:8709", ("127.0.0.1", 8709)),
    ("[::1]:8709", ("::1", 8709)),
    ("127.0.0.1", ("127.0.0.1", 80)),
    ("127.0.0.2:65535", ("0.0.0.0", 8080)),
    ("localhost:1", ("127.0.0.1", 8080)),
]
BAD_ORIGINS = [
    (None, HOST),
    ("", HOST),
    (HERE, ""),
    (HERE, None),
    ("null", HOST),
    ([HERE, HERE], HOST),
    ([HERE, "http://other"], HOST),
    (HERE, [HOST, HOST]),
    (HERE, [HOST, "other"]),
    (HERE + "," + HERE, HOST),
    ("https://" + HOST, HOST),
    (HERE + "/", HOST),
    ("http://localhost:8709", HOST),
    ("http://127.0.0.1:8080", HOST),
    ("http://other", HOST),
    *(
        ("http://" + host, host)
        for host in [
            "localhost.evil",
            "elsewhere",
            "0.0.0.0",
            "192.0.2.1",
            "user@localhost",
            "127.1",
            "127.00.0.1",
            "127.0.0.1/",
            "localhost:",
            "localhost:0",
            "localhost:65536",
            "localhost:１２",
            "localhost:+8",
            "localhost: 8",
            "[::2]",
            "::1",
            HOST + "," + HOST,
        ]
    ),
]
BAD_BODIES = [
    (b"bad", None),
    (b"[]", None),
    (b"{}", -1),
    (b"{}", "invalid"),
    (b"{}", 0),
    (b"{}", "+2"),
    (b"{}", 3),
    (b" " * 65536 + b"{}", None),
]


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("host,address", PANEL_HOSTS)
def test_dashboard_trigger(config, wakes, enabled, host, address):
    config.write_text(builtin("shots", auto=enabled))
    release = Event()
    started = Event()
    calls = []

    def wait(*args, **kwargs):
        calls.append(args)
        started.set()
        assert release.wait(5)
        return transfer(*args, **kwargs)

    dash = server.Dashboard(Settings.from_env(), download=wait)
    try:
        assert post(dash, HERE, url="") == (
            400,
            {"error": "which clip? post the url of a captured entry"},
        )
        assert post(dash, HERE, url="missing") == (
            404,
            {"error": "that clip is not in the capture logs"},
        )
        assert post(dash, HERE, path="/api/nope")[0] == 404
        for body, length in BAD_BODIES:
            assert post(dash, HERE, body=body, length=length)[0] == 400
        for origin, bad in BAD_ORIGINS:
            assert post(dash, origin, bad, automatic=True)[0] == 403
            assert post(dash, origin, bad, body=b"bad")[0] == 403
        assert not calls and not dash.jobs() and not queue(config) and not wakes
        status, body = post(dash, "http://" + host, host, address=address)
        assert status == 202 and started.wait(5)
        job = dash._jobs[body["id"]]
        assert body.keys() == job.as_json().keys() and "automatic" not in body
        assert post(dash, "http://other")[0] == 403
        assert post(dash, HERE, automatic=True) == (202, job.as_json())
        assert not queue(config) and not wakes
    finally:
        release.set()
        dash.close()
    assert job.state == "done" and len(calls) == 1
    assert len(queue(config)) == len(wakes) == int(enabled)


@pytest.mark.parametrize("stream", ["normal", "none", "closed", "broken"])
def test_redroid_save_diagnostic(config, video, stream, monkeypatch):
    monkeypatch.delenv("PYTHONUNBUFFERED", raising=False)
    script = """
import sys
from wx_dlh import redroid
from wx_dlh.__main__ import main
mode, path = sys.argv[1:]
redroid._save = lambda *args: dict(status="saved", kind="video", path=path)
if mode == "none":
    sys.stderr = None
elif mode == "closed":
    sys.stderr.close()
raise SystemExit(main(["redroid-save", "--card-date", "2024-01-01", "--title=x", "--author=y"]))
"""

    def run(mode, stderr=subprocess.PIPE):
        return subprocess.run(
            [sys.executable, "-c", script, mode, video],
            stdout=subprocess.PIPE,
            stderr=stderr,
            timeout=10,
        )

    baseline = run("normal")
    assert baseline.returncode == 0 and not baseline.stderr
    assert len(baseline.stdout.splitlines()) == 1
    saved = json.loads(baseline.stdout)
    assert saved["status"] == "saved" and saved["kind"] == "video" and saved["path"] == str(video)
    config.write_text("private = !")
    if stream == "broken":
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as pipe:
            result = run(stream, pipe)
    else:
        result = run(stream)
    assert result.returncode == 0 and result.stdout == baseline.stdout
    assert not queue(config)
    if stream == "normal":
        assert (
            result.stderr.strip()
            == b"workflow: handoff failed; check workflows.toml and run manually"
        )


@pytest.mark.parametrize(
    "status,kind,reason,code",
    [
        ("saved", "video", None, 0),
        ("already_saved", "video", None, 0),
        ("saved", "pictures", None, 0),
        ("error", None, "tool_error", 1),
        ("incomplete", "video", "hole", 3),
        ("ambiguous", "video", "no_match", 4),
        ("nothing_playing", None, "no_active_media", 5),
    ],
)
def test_redroid_save_trigger(
    config, video, wakes, monkeypatch, capsys, status, kind, reason, code
):
    def save(*args):
        if reason:
            raise redroid.Stop(reason, kind)
        return dict(status=status, kind=kind, path=str(video))

    monkeypatch.setattr(redroid, "_save", save)

    def run():
        assert (
            main(["redroid-save", "--card-date", "2024-01-01", "--title=--x", "--author", "甲"])
            == code
        )
        out, err = capsys.readouterr()
        assert len(out.splitlines()) == 1 and json.loads(out)["status"] == status
        assert "private" not in err
        return out

    baseline = run()
    config.write_text(TWO_WITH_COMMAND)
    assert run() == baseline
    eligible = status == "saved" and kind == "video"
    assert len(queue(config)) == len(wakes) == int(eligible)
    if eligible:
        job = read(queue(config)[0])
        assert job["title"] == "--x" and job["author"] == "甲"
        assert list(job["pipelines"]) == ["local", "last"]

    def fail(*args, **kwargs):
        raise RuntimeError("private")

    monkeypatch.setattr(workflow, "_enqueue", fail)
    assert run() == baseline and video.read_bytes().startswith(b"\x00\x00\x00\x20ftyp")
    assert len(wakes) == int(eligible)


@pytest.mark.parametrize("mode", ["off", "on", "error"])
def test_redroid_run_trigger(config, replay, monkeypatch, capsys, mode):
    if mode != "off":
        config.write_text(TWO)
    replay.pages = [device.gallery([(12, 270, 700, 60), (590, 270, 700, 65)])]
    replay.t.add()
    attempts, draws, starts = [], [], []
    save = redroid._save

    def delayed(args, tmp):
        attempts.append(replay.t.now)
        if len(attempts) == 1:
            replay.t.sleep(100)
            raise redroid.Stop("no_match", "video")
        return save(args, tmp)

    def wake():
        starts.append(replay.t.now)
        if mode == "error":
            raise OSError("private")

    monkeypatch.setattr(random, "uniform", lambda a, b: draws.append((a, b)) or 20)
    monkeypatch.setattr(redroid, "_save", delayed)
    monkeypatch.setattr(workflow, "_wake", wake)

    def run():
        assert main(device.RUN) == 0
        out, err = capsys.readouterr()
        assert "private" not in err and len(out.splitlines()) == 1
        return json.loads(out)

    report = run()
    assert report == dict(
        stop="bottom",
        bottom=True,
        seen=2,
        saved=1,
        already_saved=1,
        skipped=0,
        failed=0,
        reasons={"first_already_saved": 1},
        links={"icon": 2},
        items=[dict(card=2, month="2024-02", reason="first_already_saved")],
    )
    assert len(attempts) == 3 and attempts[1] - attempts[0] == 115
    assert draws == [(5, 20)] and attempts[2] - attempts[1] >= 50
    replay.page = device.CHAT
    replay.t.links.clear()
    assert run()["already_saved"] == 2 and len(attempts) == 3
    assert len(queue(config)) == len(starts) == int(mode != "off")
    if starts:
        assert starts[0] < attempts[2]
        [job] = queue(config)
        assert list(read(job)["pipelines"]) == ["local", "last"]
        assert Path(read(job)["video"]).read_bytes() == device.clip()


@pytest.mark.parametrize("case", ["pictures", "count", "until", "failures", "timeout"])
def test_redroid_run_trigger_limits(config, replay, monkeypatch, capsys, case):
    config.write_text(TWO)
    monkeypatch.setattr(workflow, "_wake", forbid)
    t = replay.t

    def save(args, tmp):
        if case in ("failures", "timeout"):
            raise redroid.Stop("no_active_media")
        return dict(status="saved", kind="pictures", path="bundle", sha256="a" * 64)

    monkeypatch.setattr(redroid, "_save", save)
    options = []
    if case == "failures":
        replay.pages = device.six_cards()
    if case == "count":
        options = ["--count", "1"]
    if case == "until":
        replay.epoch = 2_000_000_000
    events = {}
    replay.on_input = lambda action: events.update({action: t.now})
    report = device.batch(replay, capsys, *options, code=int(case == "failures"))
    assert report["stop"] == {"pictures": "bottom", "timeout": "bottom"}.get(case, case)
    if case == "timeout":
        assert report["failed"] == 1 and events[device.BACK] - events["tap 295 552"] == 91
    if case == "failures":
        assert report["failed"] == 5 and replay.inputs.count(device.BACK) == 4
    assert not queue(config)


BLOCK = """
import json, pathlib, sys, time, os
base, video, name = map(pathlib.Path,sys.argv[1:])
def event(when):
    with (base/'events').open('a') as f:
        print(video.name, name, when, file=f)
event('start')
(base/'metadata').write_text(json.dumps([os.environ['WX_DLH_TITLE'],os.environ['WX_DLH_AUTHOR']]))
(base/'ready').touch()
deadline = time.monotonic()+20
while not (base/'release').exists():
    if time.monotonic() > deadline: sys.exit(3)
    time.sleep(0.01)
event('end')
"""


def blocking(config, tmp_path):
    script = tmp_path / "ffmpeg.py"
    script.write_text(BLOCK)
    config.write_text(
        AUTO
        + "".join(
            command(sys.executable, str(script), str(tmp_path), "{video}", n, name=n)
            for n in ["a", "b"]
        )
    )


def process(*args):
    return subprocess.Popen(
        [sys.executable, *map(str, args)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )


def finish(proc, code=0):
    out, err = proc.communicate(timeout=10)
    assert proc.returncode == code, err
    return out


def test_handoff(config, video, tmp_path):
    blocking(config, tmp_path)
    # A short-lived save process exits even though the first step is waiting on a file.
    proc = process(
        "-c",
        "import sys; from wx_dlh.workflow import notify_saved; notify_saved(*sys.argv[1:])",
        video,
        TITLE,
        "中文",
    )
    try:
        finish(proc)
        until(Path("ready").exists)
        assert read(Path("metadata")) == [TITLE, "中文"]
        assert Path("events").read_text().splitlines() == [f"{video.name} a start"]
        [job] = queue(config)
        assert "ffmpeg.py" not in job.read_text()
        first, second = pipeline(config)["steps"]
        assert first["status"] == "running" and first["pid"] > 0 and first["started_at"]
        assert second["status"] == "pending" and second["started_at"] is None
        assert first["finished_at"] is second["finished_at"] is None
        [state] = snapshots(config)
        assert read(state.parent / first["log"])["status"] == "running"
    finally:
        Path("release").touch()
    until(lambda: not queue(config))
    assert pipeline(config)["status"] == "success"
    assert all(step["finished_at"] for step in pipeline(config)["steps"])
    assert read(next(config.with_suffix("").glob("batches/*.log"))) == dict(
        success=1, skipped=0, failed=0, video=str(video), reason=""
    )


@pytest.mark.parametrize("failure", ["config", "publish", "spawn", "step"])
def test_handoff_failure(config, wakes, monkeypatch, capsys, failure):
    config.write_text(
        "broken private"
        if failure == "config"
        else AUTO + command(sys.executable, "-c", "raise SystemExit(1)")
    )

    def fail(*args):
        raise OSError("private")

    if failure == "publish":
        monkeypatch.setattr(workflow, "_write", fail)
    if failure == "spawn":
        monkeypatch.setattr(workflow, "_wake", fail)
    assert main(["download", URL, "--key", "123", "--out", "direct.mp4"]) == 0
    assert Path("direct.mp4").read_bytes() == HEADER
    dash = server.Dashboard(Settings.from_env(), download=transfer)
    status, body = post(dash, HERE)
    dash.close()
    assert status == 202 and dash._jobs[body["id"]].state == "done"
    assert len(queue(config)) == (2 if failure in ("spawn", "step") else 0)
    err = capsys.readouterr().err
    assert "private" not in err
    if failure == "step":
        assert workflow.drain() == 0 and not queue(config)
        assert len(snapshots(config)) == 2
        assert all(read(p)["pipelines"]["local"]["status"] == "failed" for p in snapshots(config))
    else:
        assert "manually" in err


@pytest.mark.parametrize("change", ["disable", "command", "video", "none", "ack", "crash"])
def test_restart(config, video, tmp_path, wakes, change):
    config.write_text(AUTO + recording(tmp_path, "a", "b"))
    workflow.notify_saved(video)
    [queued] = queue(config)
    if change == "disable":
        config.write_text(recording(tmp_path, "a", "b"))
    elif change == "command":
        config.write_text(AUTO + recording(tmp_path, "a", "changed"))
    elif change == "video":
        video.write_bytes(HEADER + b"replaced")
    elif change == "ack":
        finish(
            process(
                "-c",
                """
from wx_dlh import workflow
import os
write=workflow._write
def interrupt(path,data):
    if path.parent.name=='batches': os._exit(42)
    write(path,data)
workflow._write=interrupt
workflow.drain()
""",
            ),
            42,
        )
        assert queued.is_file() and pipeline(config)["status"] == "success"
    elif change == "crash":
        finish(
            process(
                "-c",
                """
from wx_dlh import workflow
import os
invoke=workflow._invoke
def interrupt(job,step,*args):
    code=invoke(job,step,*args)
    if step['name']=='b': os._exit(42)
    return code
workflow._invoke=interrupt
workflow.drain()
""",
            ),
            42,
        )
        assert queued.is_file() and pipeline(config)["steps"][1]["status"] == "running"
    finish(process("-m", "wx_dlh.workflow"))
    assert not queue(config)
    if change in ("command", "disable", "video"):
        assert not Path("calls").exists()
        assert read(next(config.with_suffix("").glob("batches/*.log")))["failed"] == 1
    else:
        assert Path("calls").read_text().splitlines() == ["a", "b"]
        if change == "crash":
            assert pipeline(config)["steps"][1]["status"] == "interrupted"
            assert cli(video) == 0
            assert Path("calls").read_text().splitlines() == ["a", "b", "b"]


def test_process_lock(config, video, tmp_path, wakes):
    blocking(config, tmp_path)
    workflow.notify_saved(video)
    worker = process("-m", "wx_dlh.workflow")
    try:
        until(Path("ready").exists)
        preview = process("-m", "wx_dlh", "workflow", "local", video, "--dry-run")
        assert "a b" in finish(preview)
        manual = process(
            "-c",
            """
from wx_dlh import workflow
from wx_dlh.__main__ import main
import sys,pathlib
lock=workflow._lock
def signal(root):
    pathlib.Path('contender').touch()
    return lock(root)
workflow._lock=signal
raise SystemExit(main(['workflow','local',sys.argv[1]]))
""",
            video,
        )
        until(Path("contender").exists)
        assert manual.poll() is None
    finally:
        Path("release").touch()
    finish(worker)
    assert "skipped=1" in finish(manual)
    assert len(Path("events").read_text().splitlines()) == 4
    assert cli(video) == 0


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="POSIX process groups")
def test_process_lock_live_child(config, video, tmp_path, capsys):
    blocking(config, tmp_path)
    runner = process("-m", "wx_dlh", "workflow", "local", video)
    try:
        until(Path("ready").exists)
        pid = pipeline(config)["steps"][0]["pid"]
        runner.kill()
        runner.wait(timeout=5)
        assert _running(pid) and cli(video, "--force") == 1
        assert "active" in capsys.readouterr().err
        assert len(Path("events").read_text().splitlines()) == 1
    finally:
        Path("release").touch()
    until(lambda: not _running(pid))
    assert cli(video) == 0


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_process_lock_platform(config, monkeypatch, platform):
    calls = []
    busy = False

    def lock(fd, mode, *rest):
        calls.append((mode, rest, os.fstat(fd).st_ino))
        if platform == "win32":
            assert os.lseek(fd, 0, os.SEEK_CUR) == 0 and os.fstat(fd).st_size >= 1
        if busy:
            assert len(calls) == 1
            raise OSError(errno.EACCES if platform == "win32" else errno.EWOULDBLOCK, "busy")
        if platform == "win32" and len(calls) == 1:
            raise PermissionError(errno.EACCES, "busy")

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(flock=lock, LOCK_EX=2, LOCK_NB=4))
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(locking=lock, LK_NBLCK=1))
    root = config.with_suffix("")
    with workflow._lock(root):
        inode = (root / "runner.lock").stat().st_ino
        assert calls == ([(1, (1,), inode)] * 2 if platform == "win32" else [(2, (), inode)])
    runner = calls[-1]
    calls.clear()
    busy = True
    monkeypatch.setattr(workflow, "_next", forbid)
    assert workflow.drain() == 0
    waiter = (root / "waiter.lock").stat().st_ino
    attempt = (1, (1,), waiter) if platform == "win32" else (6, (), waiter)
    assert calls == [attempt] and not (root / "batches/blocked.log").exists()
    busy = False
    monkeypatch.setattr(workflow, "_next", lambda root: None)
    assert workflow.drain() == 0
    assert calls == [attempt, attempt, runner]


@contextmanager
def observed_workers(tmp_path, monkeypatch):
    """Trace real blocking flock calls in each child, excluding startup and waiter.lock."""
    trace = """
import fcntl, os, runpy, sys
from pathlib import Path
root = Path(os.environ["XDG_CONFIG_HOME"]) / "wx-dlh/workflows"
runner = root / "runner.lock"
lock = fcntl.flock
def observe(fd, mode):
    if mode != fcntl.LOCK_EX or not os.path.samefile(fd, runner):
        return lock(fd, mode)
    (root / f"{os.getpid()}.waiting").touch()
    lock(fd, mode)
    (root / f"{os.getpid()}.acquired").touch()
fcntl.flock = observe
sys.argv.pop(0)
runpy.run_module(sys.argv[0], run_name="__main__")
"""
    children = []
    popen = subprocess.Popen

    def launch(argv, **kwargs):
        assert argv[1] == "-m"
        if os.name == "posix":
            argv = [argv[0], "-c", trace, *argv[2:]]
        child = popen(argv, **kwargs)
        children.append(child)
        return child

    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", launch)
            yield children
    finally:
        (tmp_path / "release").touch()
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)


def waiting(root, children):
    return {
        child.pid
        for child in children
        if (root / f"{child.pid}.waiting").exists()
        and not (root / f"{child.pid}.acquired").exists()
        and child.poll() is None
    }


@pytest.mark.skipif(os.name != "posix", reason="trace flock")
@pytest.mark.parametrize("replace", [False, True], ids=["burst", "killed"])
def test_one_automatic_waiter(config, video, tmp_path, monkeypatch, replace):
    blocking(config, tmp_path)
    root = config.with_suffix("")
    videos = [tmp_path / f"{i}.mp4" for i in range(2 if replace else 12)]
    with observed_workers(tmp_path, monkeypatch) as children:
        holder = process("-m", "wx_dlh", "workflow", "local", video)
        until((tmp_path / "ready").exists)
        for index, path in enumerate(videos):
            path.write_bytes(HEADER)
            workflow.notify_saved(path)
            candidates = children[1:]
            assert len(candidates) == index + 1
            child = candidates[-1]
            until(lambda child=child: waiting(root, [child]) or child.poll() is not None)
            assert len(waiting(root, candidates)) == 1
            if replace and index == 0:
                child.kill()
                child.wait(timeout=5)
                assert not waiting(root, candidates)
        tickets = queue(config)
        assert len(tickets) == len(videos) and holder.poll() is None
        assert (root / "waiter.lock").is_file()
        if not replace:
            assert all(c.returncode == 0 for c in candidates[1:])
            assert not any((root / f"{c.pid}.waiting").exists() for c in candidates[1:])
        assert not list(root.glob("batches/*.log"))
        (tmp_path / "release").touch()
        finish(holder)
        waiter = candidates[-1] if replace else candidates[0]
        assert waiter.wait(timeout=10) == 0 and (root / f"{waiter.pid}.acquired").exists()
    assert not queue(config)
    assert len(list(root.glob("batches/*.log"))) == len(videos)
    for ticket, path in zip(tickets, videos, strict=True):
        assert receipt(ticket) == dict(video=str(path), success=1, failed=0, skipped=0, reason="")
    assert (tmp_path / "events").read_text().splitlines() == [
        f"{path.name} {step} {action}"
        for path in [video, *videos]
        for step in ("a", "b")
        for action in ("start", "end")
    ]


@pytest.mark.skipif(os.name != "posix", reason="trace flock")
def test_waiter_after_empty_scan(config, video, tmp_path, monkeypatch):
    config.write_text(AUTO + recording(tmp_path, "a"))
    root = config.with_suffix("")
    root.mkdir()
    original = workflow._next

    def scan(root):
        assert original(root) is None
        workflow.notify_saved(video)
        [candidate] = children
        until(lambda: waiting(root, children) or candidate.poll() is not None)
        assert waiting(root, children) == {candidate.pid}
        assert not Path("calls").exists()
        return None

    monkeypatch.setattr(workflow, "_next", scan)
    with observed_workers(tmp_path, monkeypatch) as children:
        assert workflow.drain() == 0
        assert children[0].wait(timeout=10) == 0
    assert not queue(config) and Path("calls").read_text() == "a\n"
    [log] = root.glob("batches/*.log")
    assert read(log)["success"] == 1


def test_serial_order(config, tmp_path, video, wakes):
    blocking(config, tmp_path)
    workflow.notify_saved(video)
    worker = process("-m", "wx_dlh.workflow")
    try:
        until(Path("ready").exists)
        other = tmp_path / "second.mp4"
        other.write_bytes(HEADER)
        workflow.notify_saved(other)
        assert len(wakes) == len(queue(config)) == 2
        contender = process("-m", "wx_dlh.workflow")
    finally:
        Path("release").touch()
    finish(worker)
    finish(contender)
    lines = Path("events").read_text().splitlines()
    assert lines == [
        f"{p.name} {step} {event}"
        for p in (video, other)
        for step in ("a", "b")
        for event in ("start", "end")
    ]
    assert not queue(config)


def test_handoff_empty_scan(config, tmp_path, video, wakes, monkeypatch):
    config.write_text(AUTO + recording(tmp_path, "a"))
    workflow.notify_saved(video)
    other = tmp_path / "other.mp4"
    other.write_bytes(HEADER)
    from concurrent.futures import ThreadPoolExecutor

    original = workflow._next
    candidates = []

    def scan(root):
        found = original(root)
        if found is None and not candidates:
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(workflow.notify_saved, [video, other]))
            for _ in range(2):
                candidates.append(process("-m", "wx_dlh.workflow"))
        return found

    monkeypatch.setattr(workflow, "_next", scan)
    assert workflow.drain() == 0 and len(wakes) == 3
    for candidate in candidates:
        finish(candidate)
    assert not queue(config)
    assert len(snapshots(config)) == 2 and Path("calls").read_text().splitlines() == ["a", "a"]
    assert len(list(config.with_suffix("").glob("batches/*.log"))) == 3


def test_guide_example(config, video, capsys, monkeypatch):
    guide = (ROOT / "docs/post-processing.md").read_text(encoding="utf-8")
    example = guide.split("## 可配置的后处理流水线")[1]
    source = example.split("```toml\n")[1].split("```")[0]
    config.write_text(source, encoding="utf-8")
    monkeypatch.setattr(subprocess, "Popen", forbid)
    assert cli(video, "--dry-run") == 0
    assert capsys.readouterr().out == f"{video}: frames ocr\n"
    workflow.notify_saved(video)
    assert not config.with_suffix("").exists()


def test_restart_after_failure(config, tmp_path, video, wakes):
    bad = video.rename(tmp_path / "bad.mp4")
    config.write_text(AUTO + recording(tmp_path, "a", "b"))
    workflow.notify_saved(bad)
    finish(
        process(
            "-c",
            """
from wx_dlh import workflow
import os
write=workflow._write
def interrupt(path,data):
    write(path,data)
    if path.name=='state.json' and data['pipelines']['local']['steps'][0]['status']=='failed':
        os._exit(42)
workflow._write=interrupt
workflow.drain()
""",
        ),
        42,
    )
    assert workflow.drain() == 0 and not queue(config)
    assert Path("calls").read_text().splitlines() == ["a"]
    assert pipeline(config)["status"] == "failed"


def test_run_rejected_after_resolution(config, video, monkeypatch):
    config.write_text(command("tool", "private"))
    monkeypatch.setattr(subprocess, "Popen", forbid)
    monkeypatch.setattr("shutil.which", lambda *a, **k: r"C:\bin\tool.CmD")
    assert cli(video) == 2


def tool_paths(tmp_path):
    paths = [tmp_path / name for name in ("saver", "worker")]
    for directory in paths:
        directory.mkdir()
        (directory / "tool").symlink_to(sys.executable)
    return paths


def test_restart_resolved_program(config, wakes, video, monkeypatch, tmp_path):
    config.write_text(AUTO + command("tool", "-V"))
    saver, worker = tool_paths(tmp_path)
    monkeypatch.setenv("PATH", str(saver))
    workflow.notify_saved(video)
    [ticket] = queue(config)
    assert "saver" not in ticket.read_text()
    monkeypatch.setenv("PATH", str(worker))
    calls = []
    monkeypatch.setattr(summary_cli, "run_step", lambda argv, *a, **k: calls.append(argv) or 0)
    assert workflow.drain() == 0 and not queue(config)
    assert calls == [[str(worker / "tool"), "-V"]]
    monkeypatch.setenv("PATH", str(saver))
    assert cli(video) == 0
    assert calls[-1][0] == str(saver / "tool")


def test_resume_after_failure(config, video, tmp_path):
    script = tmp_path / "retry.py"
    script.write_text("import sys,pathlib\nsys.exit(int(not pathlib.Path(sys.argv[1]).exists()))")
    config.write_text(
        recording(tmp_path, "a")
        + command(sys.executable, str(script), str(tmp_path / "ok"), name="retry")
        + recording(tmp_path, "b")
    )
    assert cli(video) == 1 and Path("calls").read_text().splitlines() == ["a"]
    first = pipeline(config)
    Path("ok").touch()
    assert cli(video) == 0 and Path("calls").read_text().splitlines() == ["a", "b"]
    second = pipeline(config)
    assert first["steps"][0] == second["steps"][0]
    assert first["steps"][1]["log"] != second["steps"][1]["log"]
    [path] = snapshots(config)
    assert read(path.parent / first["steps"][1]["log"])["status"] == "failed"


def test_step_timeout_windows(monkeypatch, tmp_path):
    events = []

    class Child:
        pid = 234

        def wait(self, timeout):
            events.append("wait")
            if len(events) == 2:
                raise subprocess.TimeoutExpired("tool", timeout)
            return 1

    def popen(argv, **options):
        assert options["creationflags"] == 512 and options["shell"] is False
        assert options["stdin"] == options["stdout"] == options["stderr"] == subprocess.DEVNULL
        return Child()

    def taskkill(argv, **options):
        assert options["timeout"] > 0 and options["check"]
        events.append(argv)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("shutil.which", lambda name: "/bin/taskkill")
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(subprocess, "run", taskkill)
    with pytest.raises(subprocess.TimeoutExpired):
        summary_cli.run_step(["tool"], tmp_path, {}, 1, events.append)
    assert events == [234, "wait", ["/bin/taskkill", "/PID", "234", "/T", "/F"], "wait"]


def test_step_timeout_cleanup_unknown(config, video, monkeypatch, capsys):
    config.write_text(
        command(sys.executable, "-V", continue_on_error=True)
        + command(sys.executable, "-V", name="two")
    )
    calls = []

    def fail(argv, cwd, env, timeout, started, **kwargs):
        calls.append(argv)
        started(os.getpid())
        raise summary_cli.CleanupError()

    monkeypatch.setattr(summary_cli, "run_step", fail)
    assert cli(video) == 1 and "cleanup" in capsys.readouterr().err
    assert len(calls) == 1
    first, second = pipeline(config)["steps"]
    assert first["reason"] == "cleanup unconfirmed" and second["status"] == "pending"
    assert cli(video, "--force") == 1 and len(calls) == 1


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="POSIX process groups")
@pytest.mark.parametrize("failure", ["kill_denied", "reap_timeout"])
def test_step_timeout_tree_cleanup(config, video, tmp_path, monkeypatch, capsys, failure):
    config.write_text(
        command(sys.executable, "-V", continue_on_error=True)
        + command(sys.executable, "-V", name="two")
    )
    calls, signals = [], []

    class Child:
        pid = 234

        def __init__(self, argv, **kwargs):
            calls.append(self)
            self.waits = []

        def wait(self, timeout):
            self.waits.append(timeout)
            if len(self.waits) == 1 or (timeout == 1 and failure == "reap_timeout"):
                raise subprocess.TimeoutExpired("tool", timeout)
            return 0

        def kill(self):
            raise PermissionError

    def killpg(pid, sig):
        assert pid == Child.pid
        signals.append(sig)
        if sig == signal.SIGKILL and failure == "kill_denied":
            raise PermissionError

    monkeypatch.setattr(subprocess, "Popen", Child)
    monkeypatch.setattr(os, "killpg", killpg)
    with pytest.raises(summary_cli.CleanupError):
        summary_cli.run_step(["tool"], tmp_path, {}, 600, lambda pid: None)
    assert signals == [signal.SIGTERM, signal.SIGKILL] and calls[0].waits[-1] == 1

    calls.clear()
    other = tmp_path / "other.mp4"
    other.write_bytes(HEADER)
    assert cli(video, other) == 1 and "cleanup unconfirmed" in capsys.readouterr().err
    assert len(calls) == 1
    active = config.with_suffix("") / "active.json"
    assert read(active) == {"id": workflow._digest(str(video))}
    first, second = pipeline(config)["steps"]
    assert first["reason"] == "cleanup unconfirmed" and second["status"] == "pending"
    assert cli(other, "--force") == 1 and len(calls) == 1 and active.exists()
    assert "cleanup unconfirmed" in capsys.readouterr().err


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_handoff_isolation(config, video, monkeypatch, platform):
    config.write_text(builtin("shots", auto=True))

    def spawn(argv, **options):
        assert queue(config) and options["shell"] is False
        assert argv == [sys.executable, "-m", "wx_dlh.workflow"]
        assert options["cwd"] == ROOT
        assert options["stdin"] == options["stdout"] == options["stderr"] == subprocess.DEVNULL
        if platform == "win32":
            assert options["creationflags"] == 8
        else:
            assert options["start_new_session"] is True
        launched.append(argv)

    launched = []
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(subprocess, "DETACHED_PROCESS", 8, raising=False)
    monkeypatch.setattr(subprocess, "Popen", spawn)
    workflow.notify_saved(video)
    assert len(launched) == 1


@pytest.mark.parametrize("source", ["media", "linked-directory", "hardlink"])
def test_config_source_media(config, video, tmp_path, monkeypatch, source):
    config.write_text(LOCAL)
    if source == "media":
        monkeypatch.setenv("WX_DLH_DOWNLOAD_DIR", str(config.parent))
    elif source == "linked-directory":
        alias = tmp_path / "alias"
        alias.mkdir()
        (alias / "wx-dlh").symlink_to(config.parent, target_is_directory=True)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(alias))
    else:
        (video.parent / "workflows.toml").hardlink_to(config)
    assert cli(video, "--dry-run") == 2


def test_state_snapshot_inconsistent(config, video):
    config.write_text(command(sys.executable, "-V"))
    assert cli(video) == 0
    [path] = snapshots(config)
    bad = read(path)
    bad["pipelines"]["local"]["steps"][0]["exit_code"] = 1
    path.write_text(json.dumps(bad))
    assert cli(video) == 1 and read(path) == bad


def test_saved_video_local_only(config, video, wakes):
    config.write_text(builtin("shots", auto=True))
    workflow.notify_saved(video, "private-title", "private-author")
    [job] = queue(config)
    assert "private-" not in job.read_text()


def test_saved_video_order(config, video, wakes, tmp_path):
    config.write_text(
        (AUTO + recording(tmp_path, "z")).replace("pipelines.local", "pipelines.zebra")
        + LOCAL.replace("local", "manual")
        + (AUTO + recording(tmp_path, "a")).replace("pipelines.local", "pipelines.alpha")
    )
    workflow.notify_saved(video)
    assert workflow.drain() == 0 and Path("calls").read_text().splitlines() == ["z", "a"]
    [path] = snapshots(config)
    records = read(path)["pipelines"]
    assert list(records) == ["zebra", "alpha"]
    assert len({p["output_dir"] for p in records.values()}) == 2


def test_targets_unsafe_stem(config, tmp_path):
    config.write_text(LOCAL)
    for stem in (".", ".."):
        path = tmp_path / f"{stem}.mp4"
        path.write_bytes(HEADER)
        assert cli(path, "--dry-run") == 2


def receipt(ticket):
    return read(ticket.parents[1] / "batches" / (ticket.stem + ".log"))


def crash_after(function, *manual):
    finish(
        process(
            "-c",
            f"""
import os, sys
from wx_dlh import workflow
from wx_dlh.__main__ import main
original = workflow.{function}
def crash(*args):
    original(*args)
    os._exit(42)
workflow.{function} = crash
workflow.drain() if len(sys.argv) == 1 else main(['workflow','local',sys.argv[1]])
""",
            *manual,
        ),
        42,
    )


@pytest.mark.parametrize("fail", [False, True])
def test_old_ticket_after_manual_retry(config, video, tmp_path, wakes, fail):
    if fail:
        video = video.rename(tmp_path / "bad.mp4")
    config.write_text(AUTO + recording(tmp_path, "a"))
    workflow.notify_saved(video, TITLE, "作者")
    [ticket] = queue(config)
    crash_after("_invoke")
    assert pipeline(config)["steps"][0]["status"] == "running"
    assert cli(video) == int(fail)
    assert workflow.drain() == 0 and not queue(config)
    assert Path("calls").read_text().splitlines() == ["a", "a"]
    assert "already run by hand" in receipt(ticket)["reason"]


@pytest.mark.parametrize(
    "when", ["never-started", "manual-interrupted", "auto-interrupted", "skipped"]
)
def test_old_ticket_per_pipeline(config, video, tmp_path, wakes, when):
    config.write_text(
        AUTO
        + recording(tmp_path, "a", "b")
        + (AUTO + recording(tmp_path, "z")).replace("pipelines.local", "pipelines.next")
    )
    if when == "skipped":
        assert cli(video) == 0
    workflow.notify_saved(video, TITLE)
    [ticket] = queue(config)
    if when.endswith("interrupted"):
        crash_after("_attempt", *([video] if when == "manual-interrupted" else []))
        assert pipeline(config)["status"] == "running"
        assert pipeline(config)["steps"][1]["status"] == "pending"
    else:
        assert cli(video) == 0
    assert workflow.drain() == 0 and not queue(config)
    expected = ["a", "z"] if when == "manual-interrupted" else ["a", "b", "z"]
    assert Path("calls").read_text().splitlines() == expected
    if when != "auto-interrupted":
        assert "already run by hand" in receipt(ticket)["reason"]
    assert receipt(ticket)["success"] == 1


def test_no_automatic_retry_after_failure(config, video, tmp_path, wakes):
    bad = video.rename(tmp_path / "bad.mp4")
    config.write_text(AUTO + recording(tmp_path, "a"))
    workflow.notify_saved(bad)
    workflow.notify_saved(bad)
    assert workflow.drain() == 0
    assert Path("calls").read_text().splitlines() == ["a"]


def test_manual_after_clock_rollback(config, video, tmp_path, wakes, monkeypatch):
    config.write_text(AUTO + recording(tmp_path, "a", "b"))
    workflow.notify_saved(video, TITLE, "作者")
    saved = time.time_ns() + 10**9
    monkeypatch.setattr(time, "time_ns", lambda: saved)
    workflow.notify_saved(video, TITLE, "作者")
    first, ticket = queue(config)
    monkeypatch.setattr(time, "time_ns", lambda: saved - 3600 * 10**9)
    for name in ("notes.json", "9" * 20 + "-not-a-ticket.json"):
        (ticket.parent / name).touch()
    assert cli(video) == 0
    assert workflow.drain() == 0 and not queue(config)
    assert Path("calls").read_text().splitlines() == ["a", "b"]
    assert receipt(first)["skipped"] == receipt(ticket)["skipped"] == 1
    assert pipeline(config)["manual_ns"] == saved


def test_resume_with_metadata(config, video, tmp_path, wakes, capsys):
    script = tmp_path / "record_env.py"
    script.write_text("""
import json, os, pathlib, sys
root, step = pathlib.Path(sys.argv[1]), sys.argv[2]
with (root / 'metadata').open('a') as log:
    print(json.dumps([step,os.environ['WX_DLH_TITLE'],os.environ['WX_DLH_AUTHOR']]), file=log)
sys.exit(int(step=='c' and not (root / 'ok').exists()))
""")
    config.write_text(
        AUTO
        + "".join(
            command(sys.executable, str(script), str(tmp_path), step, name=step) for step in "abc"
        )
    )
    workflow.notify_saved(video, TITLE, "作者")
    assert workflow.drain() == 0 and pipeline(config)["status"] == "failed"
    Path("ok").touch()
    assert cli(video, "--dry-run") == 0
    assert capsys.readouterr().out == f"{video}: c\n"
    assert cli(video) == 0
    assert cli(video, "--force") == 0
    assert [json.loads(line) for line in Path("metadata").read_text().splitlines()] == [
        [step, TITLE, "作者"] for step in "abccabc"
    ]


@pytest.mark.parametrize("field", ["title", "author"])
def test_damaged_metadata(config, video, field):
    config.write_text(command(sys.executable, "-V"))
    assert cli(video) == 0
    [path] = snapshots(config)
    state = read(path)
    state["pipelines"]["local"][field] = 1
    path.write_text(json.dumps(state))
    assert cli(video, "--force") == 1 and read(path) == state


@pytest.mark.parametrize("root", ["relative", "linked-root", "linked-home"])
def test_save_without_config(config, video, wakes, root, tmp_path, monkeypatch, capsys):
    alias = tmp_path / "alias"
    if root == "relative":
        alias = config.parents[1].relative_to(tmp_path)
    elif root == "linked-root":
        alias.symlink_to(config.parents[1], target_is_directory=True)
    else:
        alias.mkdir()
        (alias / "wx-dlh").symlink_to(config.parent, target_is_directory=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(alias))
    args = ["download", URL, "--key", "123", "--out", "saved.mp4", "--force"]
    assert main(args) == 0
    assert "workflow" not in capsys.readouterr().err
    config.write_text(TWO)
    assert main(args) == 0
    assert "handoff failed" in capsys.readouterr().err
    assert cli(video) == 2
    assert not wakes and not config.with_suffix("").exists()


@pytest.mark.parametrize("timeout", [86401, 10**400])
def test_timeout_limit(config, video, timeout, monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "Popen", forbid)
    config.write_text(command(sys.executable, "-V", timeout=86400))
    assert cli(video, "--dry-run") == 0
    config.write_text(command(sys.executable, "-V", timeout=timeout))
    assert cli(video) == 2
    assert "steps[1].timeout" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform != "linux", reason="raw byte filenames")
@pytest.mark.parametrize("where", ["target", "output"])
def test_invalid_utf8_target(config, video, tmp_path, monkeypatch, capsys, where):
    config.write_text(command(sys.executable, "-V"))
    monkeypatch.setattr(subprocess, "Popen", forbid)
    monkeypatch.setattr(workflow, "_lock", forbid)
    bad = tmp_path / os.fsdecode(b"zz\xff.mp4")
    if where == "target":
        bad.write_bytes(HEADER)
    else:
        monkeypatch.setenv("WX_DLH_PROCESS_DIR", str(bad))
    assert cli(video, tmp_path) == 2
    error = capsys.readouterr().err
    assert "UTF-8" in error and ascii(str(bad)) in error
    assert not snapshots(config)


def test_extra_table(config, video, capsys, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", forbid)
    config.write_text(LOCAL + '[private_table]\nkey="private_value"\n')
    assert cli(video) == 2
    message = capsys.readouterr().err
    assert "unknown top-level field" in message and "private" not in message


def test_damaged_queue(config, video, tmp_path, wakes):
    config.write_text(AUTO + recording(tmp_path, "a"))
    videos = [tmp_path / f"{i}.mp4" for i in range(5)]
    for item in videos:
        item.write_bytes(HEADER)
        workflow.notify_saved(item)
    empty, partial, good, broken, last = queue(config)
    empty.write_bytes(b"")
    job = read(partial)
    del job["author"]
    partial.write_text(json.dumps(job))
    original = partial.read_bytes()
    folder = config.with_suffix("") / "videos" / workflow._digest(str(videos[3]))
    folder.mkdir(parents=True)
    state = folder / "state.json"
    state.write_bytes(b"")
    assert workflow.drain() == 0 and not queue(config)
    assert state.read_bytes() == b""
    assert sorted(p.read_bytes() for p in empty.parent.iterdir()) == [b"", original]
    for ticket in (empty, partial):
        assert ticket.name in str(receipt(ticket)) and "invalid" in receipt(ticket)["reason"]
    assert receipt(broken)["video"] == str(videos[3]) and "state" in receipt(broken)["reason"]
    assert receipt(good)["success"] == receipt(last)["success"] == 1
    assert workflow.drain() == 0 and Path("calls").read_text().splitlines() == ["a", "a"]


@pytest.mark.parametrize(
    "data",
    [b"", b'{"video":"private"}', b'{"video":1,"success":1,"failed":0,"skipped":0,"reason":""}'],
)
def test_damaged_batch_log(config, video, tmp_path, wakes, data):
    config.write_text(AUTO + recording(tmp_path, "a"))
    other = tmp_path / "other.mp4"
    other.write_bytes(HEADER)
    workflow.notify_saved(video)
    workflow.notify_saved(other)
    first, second = queue(config)
    original = first.read_bytes()
    log = first.parents[1] / "batches" / (first.stem + ".log")
    log.parent.mkdir()
    log.write_bytes(data)
    assert workflow.drain() == 0 and not queue(config)
    assert log.read_bytes() == data and first.with_suffix(".invalid").read_bytes() == original
    assert receipt(second)["success"] == 1 and Path("calls").read_text() == "a\n"


def test_missing_during_batch(config, tmp_path, capsys):
    first, middle, last = (tmp_path / f"{name}.mp4" for name in "abc")
    for video in first, middle, last:
        video.write_bytes(HEADER)
    remove = "import pathlib,sys; pathlib.Path(sys.argv[1]).unlink(missing_ok=True)"
    config.write_text(
        command(sys.executable, "-c", remove, str(middle)) + recording(tmp_path, "done")
    )
    assert cli(tmp_path) == 1
    out, err = capsys.readouterr()
    assert str(middle) in err and "video missing" in err
    assert "success=2 failed=1 skipped=0" in out and Path("calls").read_text() == "done\ndone\n"


def test_damaged_folder(config, tmp_path, video, capsys):
    config.write_text(recording(tmp_path, "a"))
    assert cli(video) == 0
    [state] = snapshots(config)
    state.write_bytes(b"")
    (tmp_path / "z.mp4").write_bytes(HEADER)
    capsys.readouterr()
    assert cli(tmp_path) == 1 and state.read_bytes() == b""
    out, err = capsys.readouterr()
    assert str(video) in err and "state" in err
    assert "success=1 failed=1 skipped=0" in out and Path("calls").read_text() == "a\na\n"


@pytest.mark.parametrize("active", [False, True])
def test_move_damaged_state(config, video, tmp_path, wakes, capsys, active):
    config.write_text(AUTO + recording(tmp_path, "a", "b"))
    workflow.notify_saved(video, TITLE, "作者")
    assert workflow.drain() == 0 and pipeline(config)["title"] == TITLE
    [path] = snapshots(config)
    marker = config.with_suffix("") / "active.json"
    if active:
        marker.write_text(json.dumps(dict(id=path.parent.name)))
        workflow.notify_saved(video, TITLE, "作者")
    path.write_bytes(b"" if active else b"{}")
    assert cli(video, "--force") == 1
    error = capsys.readouterr().err.lower()
    assert "move state.json" in error and "all steps" in error
    assert "cost" in error and "title" in error and "author" in error and "empty" in error
    if active:
        assert "active.json" in error and "delete" in error
        marker.unlink()
    path.rename(path.with_suffix(".damaged"))
    assert cli(video) == 0 and workflow.drain() == 0
    assert Path("calls").read_text().splitlines() == list("abab")
    assert pipeline(config)["title"] == pipeline(config)["author"] == ""


@pytest.mark.parametrize("damage", ["active", "missing", "state"])
def test_damaged_active_stops_queue(config, video, wakes, damage):
    config.write_text(AUTO + command(sys.executable, "-V"))
    workflow.notify_saved(video)
    [ticket] = queue(config)
    root = config.with_suffix("")
    active = root / "active.json"
    key = workflow._digest(str(video))
    active.write_text("" if damage == "active" else json.dumps(dict(id=key)))
    if damage == "state":
        folder = root / "videos" / key
        folder.mkdir(parents=True)
        (folder / "state.json").touch()
    for _ in range(2):
        finish(process("-m", "wx_dlh.workflow"), 1)
        [log] = (root / "batches").glob("*.log")
        assert ("active.json" if damage == "active" else "state.json") in log.read_text()
        assert ticket.exists() and active.exists()


@pytest.mark.skipif(os.name != "posix", reason="raw byte filenames")
@pytest.mark.parametrize("damage", ["config", "active", "id", "missing", "state", "cleanup"])
def test_blocked_log_byte_path(config, video, monkeypatch, capsys, damage):
    home = config.parents[1].with_name(os.fsdecode(b"config-\xff"))
    try:
        config.parents[1].rename(home)
    except OSError as exc:
        if exc.errno in (errno.EILSEQ, errno.EINVAL):
            pytest.skip("file system rejects non-UTF-8 names")
        raise
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.setattr(workflow, "_wake", lambda: None)
    config = home / "wx-dlh/workflows.toml"
    config.write_text(AUTO + command(sys.executable, "-V"))
    workflow.notify_saved(video)
    [ticket] = queue(config)
    saved = ticket.read_bytes()
    root = config.with_suffix("")
    active = root / "active.json"
    key = workflow._digest(str(video))
    state = root / "videos" / key / "state.json"

    def unconfirmed(*args, **kwargs):
        raise summary_cli.CleanupError

    if damage == "config":
        config.write_text("private = !")
    elif damage == "cleanup":
        monkeypatch.setattr(summary_cli, "run_step", unconfirmed)
    elif damage in ("active", "id"):
        active.write_text("{" if damage == "active" else "{}")
    else:
        active.write_text(json.dumps(dict(id=key)))
        if damage == "state":
            state.parent.mkdir(parents=True)
            state.write_text("{}")
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(ROOT / "wx_dlh/workflow.py"), run_name="__main__")
    assert result.value.code == 1 and ticket.read_bytes() == saved
    reason = read(root / "batches/blocked.log")["reason"]
    if damage == "config":
        assert f"{str(config)!r}: configuration damaged:" in reason and "private" not in reason
        assert "line 1" in reason
    else:
        assert repr(str(active if damage in ("active", "id") else state)) in reason
        assert cli(video) == 1 and reason in capsys.readouterr().err


@pytest.mark.parametrize(
    "name", ["workflows.toml", "ticket", "state.json", "queue", "runner.lock", "waiter.lock"]
)
def test_storage_error_location(config, video, wakes, monkeypatch, capsys, name):
    config.write_text(AUTO + command(sys.executable, "-V"))
    assert cli(video) == 0
    capsys.readouterr()
    workflow.notify_saved(video)
    [ticket] = queue(config)
    saved = ticket.read_bytes()
    root = config.with_suffix("")
    log = root / "batches/blocked.log"
    [state] = snapshots(config)
    target = {"ticket": ticket, "state.json": state}.get(name, root / name)
    if name.endswith(".lock"):
        if sys.platform == "win32":
            import msvcrt as module

            method = "locking"
        else:
            import fcntl as module

            method = "flock"
        code = errno.ENOLCK
    else:
        module, method = Path, "iterdir" if name == "queue" else "read_text"
        if name == "workflows.toml":
            target, module, method = config, workflow.tomllib, "load"
        code = errno.EIO
    original = getattr(module, method)

    def fail(item, *args, **kw):
        if name == "workflows.toml":
            item = Path(item.name)
        if (
            isinstance(item, int) and target.exists() and os.path.samefile(item, target)
        ) or item == target:
            raise OSError(code, "private detail")
        return original(item, *args, **kw)

    def check(message):
        assert repr(str(target)) in message and os.strerror(code) in message
        assert "private" not in message

    monkeypatch.setattr(module, method, fail)
    with pytest.raises(OSError) as error:
        workflow.drain()
    assert error.value.errno == code
    check(read(log)["reason"])
    log.unlink()
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(ROOT / "wx_dlh/workflow.py"), run_name="__main__")
    assert result.value.code == 1
    check(capsys.readouterr().err)
    check(read(log)["reason"])
    log.unlink()
    if name == "workflows.toml":
        assert cli(video) == 2
        check(capsys.readouterr().err)
    elif name in ("state.json", "queue", "runner.lock"):
        assert cli(video, "--dry-run") == (2 if name == "state.json" else 0)
        assert not log.exists()
        capsys.readouterr()
        assert cli(video) == 2
        check(capsys.readouterr().err)
        check(read(log)["reason"])
    assert ticket.read_bytes() == saved


def test_storage_waiter_close(config, video, wakes, monkeypatch):
    config.write_text(AUTO + command(sys.executable, "-V"))
    workflow.notify_saved(video)
    [ticket] = queue(config)
    root = config.with_suffix("")
    waiter = root / "waiter.lock"
    original = Path.open

    def open_lock(path, *args, **kwargs):
        stream = original(path, *args, **kwargs)
        if path == waiter:
            close = stream.close

            def fail():
                close()
                raise OSError(errno.EIO, "private detail")

            stream.close = fail
        return stream

    monkeypatch.setattr(Path, "open", open_lock)
    with pytest.raises(OSError):
        workflow.drain()
    assert ticket.exists()
    reason = read(root / "batches/blocked.log")["reason"]
    assert reason == f"{str(waiter)!r}: {os.strerror(errno.EIO)}"


@pytest.mark.parametrize("mode", ["background", "manual", "preview"])
def test_storage_shots_manifest(config, video, wakes, fake_tools, monkeypatch, capsys, mode):
    config.write_text(builtin("shots", auto=True))

    def step(argv, cwd, env, timeout, started, **kwargs):
        started(os.getpid())
        return main(argv[3:])

    monkeypatch.setattr(summary_cli, "run_step", step)
    if mode == "preview":
        assert cli(video) == 0
        monkeypatch.setattr(summary_cli, "run_step", forbid)
    original = Path.read_text

    def fail(path, *args, **kwargs):
        if path.name == "shots.json":
            raise OSError(errno.EIO, "private detail")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail)
    if mode == "background":
        workflow.notify_saved(video)
        [ticket] = queue(config)
        saved = ticket.read_bytes()
        with pytest.raises(SystemExit) as result:
            runpy.run_path(str(ROOT / "wx_dlh/workflow.py"), run_name="__main__")
        assert result.value.code == 1 and ticket.read_bytes() == saved
    else:
        assert (cli(video, "--dry-run") if mode == "preview" else cli(video)) == 2
    manifest = Path(pipeline(config)["output_dir"]) / "shots.json"
    reason = f"{str(manifest)!r}: {os.strerror(errno.EIO)}"
    assert capsys.readouterr().err.strip() == f"workflow: {reason}"
    log = config.with_suffix("") / "batches/blocked.log"
    assert not log.exists() if mode == "preview" else read(log)["reason"] == reason


@pytest.mark.parametrize(
    "name", ["workflows.toml", "ticket", "state.json", "waiter.lock", "runner.lock"]
)
def test_storage_failure_keeps_ticket(config, video, wakes, monkeypatch, name):
    config.write_text(AUTO + command(sys.executable, "-V"))
    assert cli(video) == 0
    workflow.notify_saved(video)
    [ticket] = queue(config)
    read_file = Path.open

    def deny(path, *args, **kwargs):
        if path.name == name or (name == "ticket" and path == ticket):
            raise PermissionError(errno.EACCES, "private detail", str(path))
        return read_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny)
    with pytest.raises(PermissionError):
        workflow.drain()
    assert ticket.exists()
    reason = read(config.with_suffix("") / "batches/blocked.log")["reason"]
    assert (ticket.name if name == "ticket" else name) in reason and "private" not in reason


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs unprivileged POSIX")
@pytest.mark.parametrize("where", ["state", "output", "queue", "blocked"])
def test_storage_permissions(config, video, tmp_path, wakes, capsys, where):
    config.write_text(AUTO + recording(tmp_path, "a"))
    root = config.with_suffix("")
    if where == "state":
        assert cli(video) == 0
        [denied] = snapshots(config)
    elif where == "queue":
        denied = root / "queue"
    else:
        denied = tmp_path / "results"
        denied.mkdir()
    workflow.notify_saved(video, "private title")
    workflow.notify_saved(video)
    tickets = queue(config)
    log = root / "batches/blocked.log"
    log.parent.mkdir()
    if where == "blocked":
        log.parent.chmod(0o500)
    denied.chmod(0 if where in ("state", "queue") else 0o500)
    try:
        finish(process("-m", "wx_dlh.workflow"), 1)
        if where == "blocked":
            assert not log.exists()
        else:
            reason = read(log)["reason"]
            assert str(denied) in reason and os.strerror(errno.EACCES) in reason
            assert "private" not in reason
        assert cli(video) == 2
        assert str(denied) in capsys.readouterr().err
    finally:
        denied.chmod(0o600 if where == "state" else 0o700)
        log.parent.chmod(0o700)
    assert queue(config) == tickets


def test_storage_full(config, video, wakes, monkeypatch):
    config.write_text(AUTO + command(sys.executable, "-V"))
    workflow.notify_saved(video)
    [ticket] = queue(config)
    create = workflow.tempfile.NamedTemporaryFile

    def full(data):
        raise OSError(errno.ENOSPC, "private detail")

    def temp(**kwargs):
        stream = create(**kwargs)
        if "videos" in kwargs["dir"].parts:
            stream.write = full
        return stream

    monkeypatch.setattr(workflow.tempfile, "NamedTemporaryFile", temp)
    with pytest.raises(OSError):
        workflow.drain()
    reason = read(config.with_suffix("") / "batches/blocked.log")["reason"]
    assert "state.json" in reason and os.strerror(errno.ENOSPC) in reason
    assert ticket.exists() and "private" not in reason


@pytest.mark.parametrize("missing", ["shots.json", "output"])
@pytest.mark.parametrize("automatic", [True, False])
def test_rebuild_missing_shots(config, video, wakes, fake_tools, monkeypatch, missing, automatic):
    config.write_text(builtin("shots", auto=True))
    monkeypatch.setattr(summary_cli, "run_step", lambda argv, *a, **kw: main(argv[3:]))
    workflow.notify_saved(video)
    assert workflow.drain() == 0 and not queue(config)
    assert pipeline(config)["status"] == "success"
    folder = Path(pipeline(config)["output_dir"])
    manifest = folder / "shots.json"
    grabs = len(fake_tools.calls_matching("-frames:v"))
    if missing == "shots.json":
        manifest.unlink()
    else:
        shutil.rmtree(folder)
    if automatic:
        workflow.notify_saved(video)
        [ticket] = queue(config)
        assert workflow.drain() == 0 and not queue(config)
        assert receipt(ticket)["success"] == 1
    else:
        assert cli(video) == 0
    assert len(fake_tools.calls_matching("-frames:v")) > grabs
    assert read(manifest)["shots"] and pipeline(config)["status"] == "success"


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs unprivileged POSIX")
@pytest.mark.parametrize("file", ["shots.json", "text.json"])
def test_storage_during_reuse(config, video, wakes, fake_tools, monkeypatch, file):
    config.write_text(builtin("extract", auto=True))
    monkeypatch.setattr(summary_cli, "run_step", lambda argv, *a, **kw: main(argv[3:]))
    assert cli(video) == 0
    workflow.notify_saved(video)
    [ticket] = queue(config)
    folder = Path(pipeline(config)["output_dir"])
    denied = folder / file
    if file == "text.json":
        (folder / "text.txt").unlink()
        denied = folder
    monkeypatch.setattr(summary_cli, "run_step", forbid)
    denied.chmod(0o500 if denied == folder else 0)
    try:
        with pytest.raises(PermissionError):
            workflow.drain()
    finally:
        denied.chmod(0o700 if denied == folder else 0o600)
    reason = read(config.with_suffix("") / "batches/blocked.log")["reason"]
    assert ticket.exists() and str(denied) in reason and os.strerror(errno.EACCES) in reason


def test_unrelated_pipeline_added(config, tmp_path, wakes):
    config.write_text(AUTO + recording(tmp_path, "a"))
    for i in range(3):
        video = tmp_path / f"{i}.mp4"
        video.write_bytes(HEADER)
        workflow.notify_saved(video)
    config.write_text(config.read_text() + LOCAL.replace("local", "manual"))
    assert workflow.drain() == 0 and not queue(config)
    assert Path("calls").read_text().splitlines() == ["a"] * 3


@pytest.mark.parametrize("change", ["edit", "disable", "remove"])
def test_per_pipeline_change(config, tmp_path, video, wakes, change):
    first = AUTO + recording(tmp_path, "a")
    last = (AUTO + recording(tmp_path, "z")).replace("pipelines.local", "pipelines.last")
    config.write_text(first + last)
    workflow.notify_saved(video)
    [ticket] = queue(config)
    if change == "edit":
        first = AUTO + recording(tmp_path, "b")
    elif change == "disable":
        first = first.replace(AUTO, "")
    else:
        first = ""
    config.write_text(first + last + last.replace("pipelines.last", "pipelines.added"))
    assert workflow.drain() == 0 and not queue(config)
    assert Path("calls").read_text().splitlines() == ["z"]
    report = receipt(ticket)
    assert report["video"] == str(video) and report["failed"] == 1
    reason = "steps changed" if change == "edit" else "automatic run switched off"
    assert report["reason"] == f"local: {reason}"


@pytest.mark.parametrize(
    "damage,location",
    [
        ("syntax", "line 1, column"),
        ("field", "pipelines[2].steps[1].uses"),
        ("link", "linked file"),
        ("directory", "regular file"),
    ],
)
def test_pause_before_ticket(config, tmp_path, wakes, monkeypatch, damage, location):
    events = tmp_path / "events"
    record = """
import json, os, sys
with open(sys.argv[1], "a") as log:
    event = [sys.argv[2], os.environ["WX_DLH_TITLE"], os.environ["WX_DLH_AUTHOR"]]
    print(json.dumps(event), file=log)
"""
    valid = AUTO + command(sys.executable, "-c", record, str(events), "{video}")
    valid += LOCAL.replace("local", "manual")
    config.write_text(valid)
    expected = []
    for i in range(3):
        video = tmp_path / f"{i}.mp4"
        video.write_bytes(HEADER)
        expected.append([str(video), f"title-{i}", f"author-{i}"])
        workflow.notify_saved(*expected[-1])
    tickets = {p: p.read_bytes() for p in queue(config)}
    assert len(tickets) == len(wakes) == 3
    if damage == "syntax":
        config.write_text("private = !")
    elif damage == "field":
        config.write_text(valid.replace("shots", "private"))
    elif damage == "link":
        config.rename(tmp_path / "original")
        config.symlink_to(tmp_path / "original")
    else:
        config.unlink()
        config.mkdir()
    batches = config.with_suffix("") / "batches"
    blocked = batches / "blocked.log"
    worker = [sys.executable, "-m", "wx_dlh.workflow"]
    for background in (False, True):
        if background:
            blocked.unlink()
            assert subprocess.run(worker, timeout=10).returncode == 1
        else:
            with monkeypatch.context() as patch:
                patch.setattr(workflow, "_ticket", forbid)
                assert workflow.drain() == 1
        assert {p: p.read_bytes() for p in queue(config)} == tickets
        assert list(batches.iterdir()) == [blocked] and not events.exists()
        reason = read(blocked)["reason"]
        assert repr(str(config)) in reason and location in reason and "private" not in reason
    if damage == "link":
        config.unlink()
    elif damage == "directory":
        config.rmdir()
    config.write_text(valid)
    assert subprocess.run(worker, timeout=10).returncode == 0
    assert not queue(config)
    assert [json.loads(line) for line in events.read_text().splitlines()] == expected
    for ticket, (path, _, _) in zip(tickets, expected, strict=True):
        assert receipt(ticket) == dict(video=path, success=1, failed=0, skipped=0, reason="")


@pytest.mark.parametrize("head", ["running", "acknowledged", "damaged", "output"])
def test_pause_each_ticket(config, tmp_path, wakes, monkeypatch, head):
    valid = AUTO + recording(tmp_path, "a")
    config.write_text(valid)
    for i in range(2):
        video = tmp_path / f"{i}.mp4"
        video.write_bytes(HEADER)
        workflow.notify_saved(video)
    first, last = queue(config)
    batches = first.parents[1] / "batches"
    log = batches / (first.stem + ".log")
    if head == "acknowledged":
        workflow._write(
            log, dict(video=read(first)["video"], success=1, failed=0, skipped=0, reason="")
        )
    elif head == "damaged":
        first.write_bytes(b"")
    elif head == "output":
        workflow._write(first, dict(read(first), output=str(config.parent)))
    saved = {p: p.read_bytes() for p in queue(config)}
    reports = {p: p.read_bytes() for p in batches.glob("*.log")}
    calls = tmp_path / "calls"
    with monkeypatch.context() as patch:
        if head == "running":
            invoke = workflow._invoke

            def break_config(*args):
                config.write_text("private = !")
                return invoke(*args)

            patch.setattr(workflow, "_invoke", break_config)
        elif head != "output":
            config.write_text("private = !")
            patch.setattr(workflow, "_read", forbid)
        assert workflow.drain() == 1
    if head == "running":
        assert calls.read_text() == "a\n" and receipt(first)["success"] == 1
        del saved[first]
        reports[log] = log.read_bytes()
    else:
        assert not calls.exists()
    assert {p: p.read_bytes() for p in queue(config)} == saved
    blocked = batches / "blocked.log"
    assert repr(str(config)) in read(blocked)["reason"]
    assert {p: p.read_bytes() for p in batches.iterdir() if p != blocked} == reports
    if head == "output":
        assert "media directory" in read(blocked)["reason"]
        return
    config.write_text(valid)
    assert workflow.drain() == 0 and not queue(config) and receipt(last)["success"] == 1
    assert calls.read_text() == "a\n" * (2 if head == "running" else 1)
    if head == "damaged":
        assert first.with_suffix(".invalid").read_bytes() == b""
    else:
        assert log.read_bytes() == reports[log]


@pytest.mark.parametrize(
    "reason",
    ["configuration missing", "configuration next to video", "video missing", "video replaced"],
)
def test_batch_reason(config, video, tmp_path, wakes, reason):
    config.write_text(AUTO + recording(tmp_path, "a"))
    workflow.notify_saved(video)
    other = tmp_path / "other.mp4"
    other.write_bytes(HEADER)
    workflow.notify_saved(other)
    ticket, second = queue(config)
    if reason == "configuration missing":
        config.unlink()
    elif reason == "configuration next to video":
        video = video.rename(config.parent / video.name)
        workflow._write(ticket, dict(read(ticket), video=str(video)))
    elif reason == "video missing":
        video.unlink()
    else:
        video.write_bytes(HEADER + b"new")
    assert workflow.drain() == 0 and not queue(config)
    if reason == "configuration missing":
        assert not Path("calls").exists() and receipt(second)["reason"] == reason
    else:
        assert Path("calls").read_text() == "a\n" and receipt(second)["success"] == 1
    report = receipt(ticket)
    assert report["video"] == str(video) and report["reason"] == reason
    assert report["failed"] == 1 and "private" not in str(report)


def test_step_failure_detail(config, video, tmp_path, wakes, capsys):
    config.write_text(
        AUTO
        + command(
            sys.executable,
            "-c",
            "print('private output');raise SystemExit(7)",
            "private argument",
            name="upload",
        )
    )
    workflow.notify_saved(video, "private title")
    [ticket] = queue(config)
    assert workflow.drain() == 0
    report = receipt(ticket)
    assert report["video"] == str(video) and "upload: nonzero exit" in report["reason"]
    assert cli(video) == 1
    out, err = capsys.readouterr()
    assert "failed=1" in out and str(video) in err and "upload: nonzero exit" in err
    assert "private" not in out + err + str(report)


def test_all_failed_steps(config, video, tmp_path, wakes, capsys):
    bad = video.rename(tmp_path / "bad.mp4")
    config.write_text(
        AUTO + recording(tmp_path, "z") + "continue_on_error=true\n" + recording(tmp_path, "a")
    )
    workflow.notify_saved(bad)
    [ticket] = queue(config)
    assert workflow.drain() == 0
    assert cli(bad) == 1
    for message in (receipt(ticket)["reason"], capsys.readouterr().err):
        assert message.index("z: nonzero exit") < message.index("a: nonzero exit")


@pytest.mark.parametrize("pid", [None, "live", "ended"])
def test_confirm_interrupted_step(config, video, tmp_path, wakes, capsys, pid):
    config.write_text(AUTO + recording(tmp_path, "a"))
    workflow.notify_saved(video)
    [ticket] = queue(config)
    crash_after("_invoke")
    [path] = snapshots(config)
    state = read(path)
    step = state["pipelines"]["local"]["steps"][0]
    if pid == "ended":
        assert not workflow._alive(step["pid"])
        step["reason"] = "cleanup unconfirmed"
    elif pid:
        step["pid"] = os.getpid()
    else:
        del step["pid"]
    path.write_text(json.dumps(state))
    other = tmp_path / "other.mp4"
    other.write_bytes(HEADER)
    assert cli(other) == 1
    message = capsys.readouterr().err
    assert repr(str(path)) in message and repr(str(video)) in message
    assert str(step.get("pid", "not recorded")) in message
    assert "delete" in message and "active.json" in message and "retry" in message
    finish(process("-m", "wx_dlh.workflow"), 1)
    root = config.with_suffix("")
    assert ticket.exists() and "active.json" in (root / "batches/blocked.log").read_text()
    (root / "active.json").unlink()
    assert workflow.drain() == 0 and not queue(config)
    assert pipeline(config)["steps"][0]["status"] == "interrupted"
    assert Path("calls").read_text().splitlines() == ["a"]
    assert cli(video) == 0 and Path("calls").read_text().splitlines() == ["a", "a"]


SIGNAL_RUNNER = """
import os, pathlib, signal, subprocess, sys, time
from wx_dlh import workflow
from wx_dlh.__main__ import main
stage, sig, video = sys.argv[1:]
if stage == 'ignored':
    signal.signal(getattr(signal, sig), signal.SIG_IGN)
def send(name):
    os.kill(os.getpid(), getattr(signal, name))
write, wait, killpg = workflow._write, subprocess.Popen.wait, os.killpg
def save(path, state):
    if path.name == 'state.json':
        step = state['pipelines']['local']['steps'][0]
        if stage == 'pid' and step.get('pid') and step['status'] == 'running':
            send(sig)
        if stage == 'final' and step['status'] == 'success':
            send(sig)
    write(path, state)
    if (stage == 'start' and path.name == 'state.json'
        and step['status'] == 'running' and not step.get('pid')):
        send(sig)
def waiting(child, timeout):
    subprocess.Popen.wait = wait
    if stage in ('wait','burst','ignored'):
        deadline = time.monotonic() + 5
        while not pathlib.Path('ready').exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        send(sig)
        if stage == 'ignored':
            pathlib.Path('release').touch()
    if stage == 'cleanup':
        raise subprocess.TimeoutExpired('step', timeout)
    return wait(child, timeout)
def terminate(pid, signum):
    if signum == signal.SIGTERM:
        if stage == 'burst':
            send('SIGHUP')
            send('SIGINT')
            send('SIGINT')
        if stage == 'cleanup':
            send(sig)
    killpg(pid, signum)
workflow._write, subprocess.Popen.wait, os.killpg = save, waiting, terminate
raise SystemExit(workflow.drain() if video == 'worker' else main(['workflow','local',video]))
"""


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="POSIX signal cleanup")
@pytest.mark.parametrize(
    "stage,sig,worker",
    [
        ("start", "SIGINT", False),
        ("pid", "SIGINT", False),
        ("wait", "SIGINT", False),
        ("cleanup", "SIGINT", False),
        ("final", "SIGINT", False),
        ("wait", "SIGHUP", False),
        ("wait", "SIGHUP", True),
        ("burst", "SIGTERM", False),
        ("burst", "SIGINT", False),
        ("burst", "SIGTERM", True),
        ("ignored", "SIGHUP", True),
        ("ignored", "SIGINT", False),
    ],
)
def test_step_signals(config, video, tmp_path, wakes, stage, sig, worker):
    script = tmp_path / "wait.py"
    script.write_text("""
import pathlib, signal, subprocess, sys, time
root = pathlib.Path(__file__).parent
if (root / 'ignore').exists() and len(sys.argv) == 1:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen([sys.executable, __file__, 'child'])
    (root / 'child').write_text(str(child.pid))
if len(sys.argv) == 1:
    (root / 'ready').touch()
deadline = time.monotonic()+15
while not (root / 'release').exists() and time.monotonic() < deadline:
    time.sleep(0.01)
""")
    config.write_text(AUTO + command(sys.executable, str(script)))
    if stage == "burst":
        Path("ignore").touch()
    if stage == "final":
        Path("release").touch()
    if worker:
        workflow.notify_saved(video)
    runner = process("-c", SIGNAL_RUNNER, stage, sig, "worker" if worker else video)
    try:
        finish(runner, 0 if stage == "ignored" else 128 + getattr(signal, sig))
        step = pipeline(config)["steps"][0]
        assert step["finished_at"] and not (config.with_suffix("") / "active.json").exists()
        if stage == "cleanup":
            assert step["status"] == "failed" and step["reason"] == "timeout"
        elif stage in ("final", "ignored"):
            assert step["status"] == "success"
        else:
            assert step["status"] == "interrupted"
        if "pid" in step:
            assert not _running(step["pid"])
        if stage == "burst":
            child = int(Path("child").read_text())
            until(lambda: not _running(child))
    finally:
        Path("release").touch()
        if runner.poll() is None:
            runner.kill()
            runner.wait(timeout=5)
        if snapshots(config) and (pid := pipeline(config)["steps"][0].get("pid")):
            until(lambda: not _running(pid))
        if Path("child").exists():
            until(lambda: not _running(int(Path("child").read_text())))
    other = tmp_path / "other.mp4"
    other.write_bytes(HEADER)
    assert cli(other) == cli(video) == 0
    assert workflow.drain() == 0 and not queue(config)


@pytest.mark.parametrize("where", ["pid", "output"])
def test_storage_write_failure(config, video, wakes, monkeypatch, where):
    config.write_text(AUTO + command(sys.executable, "-V"))
    workflow.notify_saved(video)
    [ticket] = queue(config)
    write, mkdir = workflow._write, Path.mkdir

    def full(path, data):
        if path.name == "state.json" and "pid" in data["pipelines"]["local"]["steps"][0]:
            monkeypatch.setattr(workflow, "_write", write)
            raise OSError("full")
        write(path, data)

    def denied(path, *args, **kwargs):
        if "results" in path.parts:
            raise PermissionError
        mkdir(path, *args, **kwargs)

    if where == "pid":
        monkeypatch.setattr(workflow, "_write", full)
    else:
        monkeypatch.setattr(Path, "mkdir", denied)
    with pytest.raises(OSError):
        workflow.drain()
    assert ticket.exists()


def test_damaged_unicode_ticket(config, video, tmp_path, wakes):
    config.write_text(AUTO + recording(tmp_path, "a"))
    workflow.notify_saved(video)
    [ticket] = queue(config)
    job = read(ticket)
    job["title"] = "\udcff"
    ticket.write_text(json.dumps(job))
    workflow.notify_saved(video)
    assert workflow.drain() == 0 and receipt(ticket)["failed"] == 1
    assert Path("calls").read_text() == "a\n"


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="POSIX signal cleanup")
def test_unconfirmed_cleanup_on_signal(config, video, wakes):
    config.write_text(AUTO + command(sys.executable, "-V"))
    workflow.notify_saved(video)
    finish(
        process(
            "-c",
            """
from wx_dlh import summary_cli, workflow
import os, signal
def unconfirmed(*args, **kwargs):
    os.kill(os.getpid(), signal.SIGTERM)
    raise summary_cli.CleanupError
summary_cli.run_step = unconfirmed
workflow.drain()
""",
        ),
        143,
    )
    log = config.with_suffix("") / "batches/blocked.log"
    assert queue(config) and "cleanup unconfirmed" in log.read_text()


def test_resume_worker_path(config, tmp_path, video, wakes, monkeypatch):
    config.write_text(AUTO + recording(tmp_path, "a") + command("tool", "-V", name="b"))
    saver, worker = tool_paths(tmp_path)
    monkeypatch.setenv("PATH", str(saver))
    workflow.notify_saved(video)
    crash_after("_attempt")
    first, pending = pipeline(config)["steps"]
    monkeypatch.setenv("PATH", str(worker))
    assert workflow.drain() == 0
    done, resumed = pipeline(config)["steps"]
    assert done == first and pending["fingerprint"] != resumed["fingerprint"]
    assert cli(video) == 0 and pipeline(config)["steps"] == [done, resumed]


def test_damaged_pending_steps(config, video, tmp_path, wakes):
    config.write_text(AUTO + recording(tmp_path, "a", "b"))
    other = tmp_path / "other.mp4"
    other.write_bytes(HEADER)
    workflow.notify_saved(video)
    workflow.notify_saved(other)
    crash_after("_attempt")
    [path] = snapshots(config)
    malformed = read(path)
    malformed["pipelines"]["local"]["steps"].pop()
    path.write_text(json.dumps(malformed))
    assert workflow.drain() == 0 and read(path) == malformed
    assert Path("calls").read_text().splitlines() == ["a", "a", "b"]


@pytest.mark.parametrize("damage", ["timestamp", "reason"])
def test_damaged_run_evidence(config, video, tmp_path, wakes, capsys, damage):
    config.write_text(AUTO + recording(tmp_path, "a"))
    workflow.notify_saved(video, TITLE)
    [ticket] = queue(config)
    assert cli(video) == 0
    [path] = snapshots(config)
    bad = read(path)
    record = bad["pipelines"]["local"]
    if damage == "timestamp":
        record.pop("manual_ns", None)
    else:
        record["steps"][0]["reason"] = "private output"
    path.write_text(json.dumps(bad))
    assert workflow.drain() == 0 and read(path) == bad
    assert receipt(ticket)["failed"] == 1 and "private" not in str(receipt(ticket))
    assert cli(video) == 1 and "private" not in capsys.readouterr().err


def test_dashboard_trigger_notifications(config, wakes, monkeypatch):
    config.write_text(TWO)
    notifications = []
    original = workflow.notify_saved

    def notify(*args, **kw):
        notifications.append(args[0])
        return original(*args, **kw)

    monkeypatch.setattr(workflow, "notify_saved", notify)

    def bad_header(url, dest, **kwargs):
        dest.write_bytes(b"invalid")
        return downloader.DownloadResult(dest, 7, 0, 7, b"invalid", 0.1)

    def fail(*args, **kwargs):
        raise OSError()

    for download, overwrite, state, count in [
        (transfer, False, "done", 1),
        (transfer, False, "skipped", 1),
        (transfer, True, "done", 2),
        (fail, True, "failed", 2),
        (bad_header, True, "done", 2),
    ]:
        dash = server.Dashboard(Settings.from_env(), download=download)
        status, body = post(dash, HERE, overwrite=overwrite)
        dash.close()
        assert status == 202 and dash._jobs[body["id"]].state == state
        assert len(notifications) == len(queue(config)) == len(wakes) == count
