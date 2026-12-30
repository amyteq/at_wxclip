"""The dashboard: what it shows, what it refuses, and what it hands back.

These drive a real server on a port the OS picks, because the things worth testing here
are HTTP-shaped: the exact bytes `decode_key` goes out as, a range request, a file name
that tries to climb out of the download directory. The downloader itself is a stand-in -
`tests/test_downloader.py` covers the real one.
"""

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_workflow import BAD_BODIES, BAD_ORIGINS, HERE, PANEL_HOSTS, post, until
from wx_dlh import __version__, dashboard_workflow, downloader, workflow
from wx_dlh.__main__ import main
from wx_dlh.capture import CaptureLog
from wx_dlh.config import Settings
from wx_dlh.downloader import DownloadResult, suggest_filename
from wx_dlh.inject import asset_source
from wx_dlh.keystream import keystream
from wx_dlh.server import Dashboard, DashboardHandler, Job, make_server, parse_byte_range

KEY = "1234567890"
#: The key from the background notes: 20 digits, and a float rounds it to
#: 13835058055282164000 without complaining.
BIG_KEY = "13835058055282163712"
MP4_HEAD = b"\x00\x00\x00\x20ftypisom"

#: Nothing listens on port 1, which is what the proxy status should report.
CLOSED_PORT = 1


def media_payload(n: int, *, key: str = KEY, size: int = 4_000_000, token: str = "") -> dict:
    return {
        "url": f"https://finder.video.qq.com/251/clip{n}",
        "url_token": token or f"?token={n}",
        "decode_key": key,
        "decode_key_json_type": "string",
        "file_size": size,
    }


def write_log(directory: Path, name: str, media: list[dict], *, mtime: float | None = None) -> Path:
    """One capture event, the way the proxy records it: the whole visible feed at once."""
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / name
    log.write_text(
        json.dumps({"kind": "capture", "api": "finderH5ExtTransfer", "media": media}) + "\n",
        encoding="utf-8",
    )
    if mtime is not None:
        os.utime(log, (mtime, mtime))
    return log


def fail_log_operation(monkeypatch, log, operation, error):
    original = getattr(Path, operation)

    def fail_for_log(path, *args, **kwargs):
        if path == log:
            raise error(str(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, operation, fail_for_log)


class Recorder:
    """Stands in for downloader.download and remembers what it was asked for."""

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[dict] = []
        self.fail = fail

    def __call__(self, url, dest, **kw):
        self.calls.append({"url": url, "dest": Path(dest), **kw})
        if self.fail:
            raise RuntimeError("the CDN said no")
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(MP4_HEAD)
        return DownloadResult(
            Path(dest), len(MP4_HEAD), 0, len(MP4_HEAD), MP4_HEAD, 0.1, kw.get("expected_size")
        )


class Panel:
    """A client for the panel under test."""

    def __init__(self, server, recorder: Recorder) -> None:
        self.server = server
        self.recorder = recorder
        self.base = f"http://{server.server_address[0]}:{server.server_address[1]}"

    def get(self, path: str, headers: dict[str, str] | None = None):
        request = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def post(self, path: str, payload: dict):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"content-type": "application/json", "Origin": self.base},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def state(self) -> dict:
        status, _, body = self.get("/api/state")
        assert status == 200
        return json.loads(body)

    def raw_state(self) -> str:
        return self.get("/api/state")[2].decode("utf-8")

    def wait_for(self, state: str, timeout: float = 5.0) -> dict:
        """Poll until the newest job reaches `state` - it runs on a worker thread."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            jobs = self.state()["jobs"]
            if jobs and jobs[0]["state"] == state:
                return jobs[0]
            time.sleep(0.02)
        raise AssertionError(f"no job reached {state!r}: {self.state()['jobs']}")


@pytest.fixture
def captures(tmp_path: Path) -> Path:
    return tmp_path / "captures"


@pytest.fixture
def downloads(tmp_path: Path) -> Path:
    return tmp_path / "downloads"


@pytest.fixture
def settings(captures: Path, downloads: Path) -> Settings:
    return Settings(
        proxy_host="127.0.0.1",
        proxy_port=CLOSED_PORT,
        server_host="127.0.0.1",
        server_port=0,  # the OS picks, so the suite never fights for a port
        download_dir=downloads,
        process_dir=downloads.parent / "processed",
        capture_dir=captures,
    )


@pytest.fixture
def panel(settings: Settings):
    """Starts the panel. Capture logs can be written before or after: the dashboard
    re-reads them per request, which is how it notices a proxy in another terminal."""
    started = []

    def start(*, fail: bool = False) -> Panel:
        recorder = Recorder(fail=fail)
        server = make_server(settings, download=recorder, echo=lambda line: None)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        started.append((server, thread))
        return Panel(server, recorder)

    yield start

    for server, thread in started:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        server.dashboard.close()


# -- what the panel shows ----------------------------------------------------------------


PAGE_EVENT = {
    "kind": "capture",
    "api": "finderH5ExtTransfer",
    "received_at": "2026-01-02T03:04:05+00:00",
}
WORKER_EVENT = {
    "kind": "capture",
    "api": "decrypt-worker:CUT",
    "received_at": "2026-01-02T03:04:06+00:00",
}


@pytest.fixture
def dashboard(settings, monkeypatch):
    monkeypatch.setattr("wx_dlh.server.port_open", lambda host, port: False)
    with closing(Dashboard(settings, download=Recorder(), echo=lambda line: None)) as dashboard:
        yield dashboard


@pytest.mark.parametrize(
    ("operation", "error"), [("open", PermissionError), ("stat", FileNotFoundError)]
)
def test_dashboard_skips_unavailable_capture_log_and_reads_completed_append(
    captures, dashboard, monkeypatch, operation, error
):
    a, b, c = media_payload(0), media_payload(1), media_payload(2)
    write_log(captures, "captures-older.jsonl", [b], mtime=1)
    middle = write_log(captures, "captures-middle.jsonl", [media_payload(3)], mtime=2)
    newest = write_log(captures, "captures-newest.jsonl", [a])
    record = {"media": [c | {"description": "汉"}]}
    line = json.dumps(record, ensure_ascii=False).encode() + b"\n"
    cut = line.index("汉".encode()) + 2
    with newest.open("ab") as stream:
        stream.write(line[:cut])
    os.utime(newest, (3, 3))
    fail_log_operation(monkeypatch, middle, operation, error)

    assert [row["url"] for row in dashboard.state()["media"]] == [a["url"], b["url"]]
    with newest.open("ab") as stream:
        stream.write(line[cut:])
    assert [row["url"] for row in dashboard.state()["media"]] == [c["url"], a["url"], b["url"]]


def test_dashboard_has_no_media_when_the_only_capture_log_is_unreadable(
    captures, dashboard, monkeypatch
):
    log = write_log(captures, "captures-1.jsonl", [media_payload(0)])
    fail_log_operation(monkeypatch, log, "open", PermissionError)
    assert dashboard.state()["media"] == []


@pytest.fixture
def capture_feed(captures, dashboard):
    log = CaptureLog(captures)
    log.append({"media": [media_payload(5)]})
    log.append(
        {"received_at": "bad", "api": "decrypt-worker:CUT-extra", "media": [media_payload(4)]}
    )
    page = media_payload(0, token="?old") | {"description": "a clip", "nickname": "someone"}
    # A newer nickname alone already prevents the older title from being copied.
    other = media_payload(1) | {"description": "older title"}
    log.append(PAGE_EVENT | {"media": [page, other]})
    log.append(PAGE_EVENT | {"media": [media_payload(2, key=BIG_KEY), media_payload(3, key="bad")]})
    log.append(WORKER_EVENT | {"media": [media_payload(1) | {"nickname": "作者"}]})
    log.append(WORKER_EVENT | {"media": [media_payload(0, token="?new")]})
    return dashboard.state()["media"]


def test_capture_time_and_source_follow_each_event(capture_feed):
    assert [(row["url"], row["capture_time"], row["liteapp"]) for row in capture_feed] == [
        (media_payload(0)["url"], "2026-01-02 03:04:06 UTC", True),
        (media_payload(1)["url"], "2026-01-02 03:04:06 UTC", True),
        (media_payload(2)["url"], "2026-01-02 03:04:05 UTC", False),
        (media_payload(3)["url"], "2026-01-02 03:04:05 UTC", False),
        (media_payload(4)["url"], None, False),
        (media_payload(5)["url"], None, False),
    ]
    assert capture_feed[3]["decode_key_ok"] is False


def test_capture_time_and_token_survive_title_fallback(dashboard, capture_feed):
    row = capture_feed[0]
    assert row["capture_time"] == "2026-01-02 03:04:06 UTC"
    assert row["liteapp"] is True
    assert (row["description"], row["nickname"]) == ("a clip", "someone")
    assert row["name"] == suggest_filename(row["url"], description="a clip")
    assert dashboard.find(row["url"]).url_token == "?new"


def test_capture_time_and_preload_hint_render_in_their_columns(capture_feed):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is needed to render the dashboard")
    # Keep the initial poll pending. Drive renderMedia directly with the real state rows.
    script = """
        const fs = require("fs");
        class Element {
          children = [];
          textContent = "";
          appendChild(node) { this.children.push(node); }
          append(...nodes) { this.children.push(...nodes); }
          addEventListener() {}
        }
        const body = new Element();
        const document = {
          getElementById: id => id === "media" ? body : new Element(),
          createElement: () => new Element(),
        };
        const page = {
          document, fetch: () => new Promise(() => {}), setTimeout() {}, clearTimeout() {},
        };
        require("vm").runInNewContext(fs.readFileSync(process.argv[1], "utf8"), page);
        page.renderMedia(JSON.parse(fs.readFileSync(0, "utf8")));
        function text(node) {
          if (typeof node === "string") return node;
          return [node.textContent, ...node.children.map(text)].filter(Boolean).join(" ");
        }
        console.log(JSON.stringify(body.children.map(row => row.children.map(text))));
    """
    result = subprocess.run(
        [node, "-e", script, str(asset_source("dashboard.js"))],
        input=json.dumps(capture_feed),
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    rows = json.loads(result.stdout)
    html = asset_source("dashboard.html").read_text(encoding="utf-8")
    header = html.split('<tbody id="media">')[0].rsplit("<thead>", 1)[1]
    columns = re.findall(r"<th\b[^>]*>(.*?)</th>", header)
    assert columns == ["#", "抓取时间", "说明", "大小", "decode_key", "url", ""]
    assert all(len(row) == len(columns) for row in rows)
    assert [row[1:3] for row in rows] == [
        ["2026-01-02 03:04:06 UTC", "a clip someone"],
        ["2026-01-02 03:04:06 UTC", "来自 liteapp，可能是微信预加载的视频 作者"],
        ["2026-01-02 03:04:05 UTC", "(无说明)"],
        ["2026-01-02 03:04:05 UTC", "(无说明)"],
        ["未知", "(无说明)"],
        ["未知", "(无说明)"],
    ]
    assert rows[2][4] == BIG_KEY


def test_capture_time_refreshes_after_append_and_keeps_existing_file(
    dashboard, captures, downloads
):
    log = CaptureLog(captures)
    page = media_payload(0, token="?old")
    worker = media_payload(0, token="?new")
    log.append(PAGE_EVENT | {"media": [page]})
    [before] = dashboard.state()["media"]
    assert before["capture_time"] == "2026-01-02 03:04:05 UTC"
    assert before["liteapp"] is False
    assert before["downloaded"] is False

    downloads.mkdir()
    name = suggest_filename(page["url"])
    (downloads / name).write_bytes(MP4_HEAD)
    log.append(WORKER_EVENT | {"media": [worker]})
    [after] = dashboard.state()["media"]
    assert after["capture_time"] == "2026-01-02 03:04:06 UTC"
    assert after["liteapp"] is True
    assert after["description"] == after["nickname"] == ""
    assert after["name"] == before["name"] == name
    assert name.startswith("video-")
    assert after["downloaded"] is True
    assert dashboard.find(page["url"]).url_token == "?new"
    job = dashboard.start_download(page["url"])
    assert job.state == "skipped"
    assert job.path == str(downloads / name)


def test_state_lists_the_whole_captured_feed(panel, captures):
    write_log(captures, "captures-20260911-120000.jsonl", [media_payload(n) for n in range(8)])
    state = panel().state()

    assert len(state["media"]) == 8  # one capture carries the feed, not one clip
    first = state["media"][0]
    assert first["human_size"] == "3.8 MiB"
    assert first["decode_key_ok"] is True
    assert first["downloaded"] is False
    assert first["name"].endswith(".mp4")
    assert len(state["logs"]) == 1


def test_state_reports_a_proxy_that_is_not_running(panel):
    proxy = panel().state()["proxy"]
    assert proxy["listening"] is False
    assert proxy["port"] == CLOSED_PORT
    assert "wx-dlh proxy" in proxy["command"]


def test_an_empty_capture_directory_is_not_an_error(panel):
    state = panel().state()
    assert state["media"] == []
    assert state["logs"] == []
    assert state["downloads"] == []


def test_decode_key_goes_out_as_a_quoted_string(panel, captures):
    """The one thing this endpoint must never get wrong: a bare number in the JSON would
    be rounded by JSON.parse in the page, and the keystream would be unrelated."""
    write_log(captures, "captures-20260911-120000.jsonl", [media_payload(0, key=BIG_KEY)])
    live = panel()

    assert f'"decode_key": "{BIG_KEY}"' in live.raw_state()
    value = live.state()["media"][0]["decode_key"]
    assert isinstance(value, str)
    assert value == BIG_KEY  # not 13835058055282164000


def test_the_newest_capture_of_a_clip_is_the_one_offered(panel, captures):
    """`url_token` is reissued every capture, so an older entry's token may be dead.
    Identity is the bare url; the freshest token wins."""
    shared = "https://finder.video.qq.com/251/clip0"
    old = media_payload(0, token="?token=old") | {"url": shared}
    new = media_payload(0, token="?token=new") | {"url": shared}
    write_log(captures, "captures-20260911-100000.jsonl", [old], mtime=1_000_000)
    write_log(captures, "captures-20260911-120000.jsonl", [new], mtime=2_000_000)

    live = panel()
    state = live.state()
    assert len(state["media"]) == 1  # one clip, not two

    status, _ = live.post("/api/download", {"url": shared})
    assert status == 202
    live.wait_for("done")
    assert live.recorder.calls[0]["url"] == shared + "?token=new"


def test_a_worker_capture_keeps_the_title_the_page_reported(panel, captures):
    """The decrypt worker reports a clip after the page did, with a fresh token and no
    title; the title is also what the file is named after."""
    page = media_payload(0, token="&token=old") | {"description": "a clip", "nickname": "someone"}
    worker = media_payload(0, token="&token=new") | {"description": "", "nickname": ""}
    write_log(captures, "captures-20260911-100000.jsonl", [page], mtime=1_000_000)
    write_log(captures, "captures-20260911-120000.jsonl", [worker], mtime=2_000_000)

    live = panel()
    [entry] = live.state()["media"]
    assert (entry["description"], entry["nickname"]) == ("a clip", "someone")
    assert entry["name"].startswith("a-clip-")
    live.post("/api/download", {"url": entry["url"]})
    live.wait_for("done")
    assert live.recorder.calls[0]["url"].endswith("&token=new")


# -- CLI downloads seen by the in-process dashboard --------------------------------------


@pytest.fixture
def cli_recorder(settings, monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(downloader, "download", recorder)
    monkeypatch.setenv("WX_DLH_CAPTURE_DIR", str(settings.capture_dir))
    monkeypatch.setenv("WX_DLH_DOWNLOAD_DIR", str(settings.download_dir))
    return recorder


def append_capture(log, media):
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"kind": "capture", "media": [media]}) + "\n")


@pytest.mark.parametrize("title_first", [True, False], ids=["title-first", "title-last"])
@pytest.mark.parametrize("index", [0, 1])
def test_cli_and_dashboard_share_capture_title(settings, cli_recorder, title_first, index):
    page = media_payload(0, key=BIG_KEY, size=100, token="?page") | {
        "description": "a clip",
        "nickname": "author",
    }
    worker = media_payload(0, size=200, token="?worker")
    rows = [page, worker] if title_first else [worker, page]
    log = write_log(settings.capture_dir, "captures-1.jsonl", [rows[0]])
    append_capture(log, rows[1])

    assert main(["download", "--from-capture", "--index", str(index)]) == 0
    [call] = cli_recorder.calls
    selected = rows[index]
    assert call["url"] == selected["url"] + selected["url_token"]
    assert call["decode_key"] == selected["decode_key"]
    assert call["expected_size"] == selected["file_size"]
    assert call["dest"] == settings.download_dir / "a-clip-9d3e780a4d.mp4"

    with closing(Dashboard(settings)) as dashboard:
        [latest] = dashboard.media()
        assert latest.download_url == rows[1]["url"] + rows[1]["url_token"]
        assert latest.decode_key == rows[1]["decode_key"]
        assert latest.file_size == rows[1]["file_size"]
        assert (latest.description, latest.nickname) == ("a clip", "author")
        entry = dashboard.media_json(latest)
        assert entry["name"] == call["dest"].name
        assert entry["downloaded"] is True


def test_cli_borrows_an_older_title_without_adding_indices(settings, cli_recorder, capsys):
    # Even a row with an unusable key can supply a title. Keep feed order within the event.
    first = media_payload(0, key="bad") | {"nickname": "author"}
    second = media_payload(0) | {"description": "later in feed"}
    write_log(settings.capture_dir, "captures-2.jsonl", [first, second], mtime=1)
    write_log(settings.capture_dir, "captures-1.jsonl", [media_payload(0, key=BIG_KEY)], mtime=2)

    assert main(["download", "--from-capture", "--index", "1"]) == 1
    assert "holds 1 entries" in capsys.readouterr().err
    assert main(["download", "--from-capture", "--index", "0"]) == 0
    [call] = cli_recorder.calls
    assert call["decode_key"] == BIG_KEY
    assert call["dest"].name == "author-9d3e780a4d.mp4"
    with closing(Dashboard(settings)) as dashboard:
        [latest] = dashboard.media()
        assert (latest.description, latest.nickname) == ("", "author")
        assert dashboard.media_json(latest)["downloaded"] is True


@pytest.mark.parametrize(
    ("problem", "older_title"),
    [("damaged", ""), ("denied", ""), ("missing", ""), ("denied", "older title")],
)
def test_cli_skips_bad_capture_log_when_looking_for_a_title(
    captures, cli_recorder, capsys, monkeypatch, problem, older_title
):
    if older_title:
        page = media_payload(0, size=100, token="?page") | {"description": older_title}
        write_log(captures, "captures-older.jsonl", [page], mtime=1)
    unreadable = media_payload(0) | {"description": "unavailable"}
    middle = write_log(captures, "captures-middle.jsonl", [unreadable])
    if problem == "damaged":
        middle.write_bytes(middle.read_bytes().replace(b"unavailable", b"bad\xff"))
    else:
        error = PermissionError if problem == "denied" else FileNotFoundError
        fail_log_operation(monkeypatch, middle, "open", error)
    os.utime(middle, (2, 2))
    selected = media_payload(0, key=BIG_KEY, size=200, token="?selected")
    write_log(captures, "captures-newest.jsonl", [selected], mtime=3)

    assert main(["download", "--list"]) == 0
    header, row = capsys.readouterr().out.splitlines()
    assert header.startswith("1 media entries") and BIG_KEY in row
    assert main(["download", "--from-capture"]) == 0
    [call] = cli_recorder.calls
    assert call["url"] == selected["url"] + "?selected"
    assert call["decode_key"] == BIG_KEY
    assert call["expected_size"] == 200
    assert call["dest"].name == suggest_filename(selected["url"], description=older_title)


def test_cli_does_not_borrow_a_title_across_hosts(settings, cli_recorder):
    other = media_payload(0) | {"url": "https://other.example/251/clip0", "description": "other"}
    write_log(settings.capture_dir, "captures-1.jsonl", [media_payload(0), other])
    assert main(["download", "--from-capture"]) == 0
    [call] = cli_recorder.calls
    assert call["dest"].name == "video-9d3e780a4d.mp4"
    with closing(Dashboard(settings)) as dashboard:
        first, second = dashboard.media()
        assert dashboard.media_json(first)["downloaded"] is True
        assert dashboard.media_json(second)["downloaded"] is False


def test_late_title_preserves_the_old_file(settings, cli_recorder):
    log = write_log(settings.capture_dir, "captures-1.jsonl", [media_payload(0)])
    old = settings.download_dir / "video-9d3e780a4d.mp4"
    old.parent.mkdir()
    old.write_bytes(b"original")
    with closing(Dashboard(settings)) as dashboard:
        [initial] = dashboard.media()
        assert dashboard.media_json(initial)["downloaded"] is True

        append_capture(log, media_payload(0) | {"description": "new title"})
        [latest] = dashboard.media()
        entry = dashboard.media_json(latest)
        assert entry["name"] == "new-title-9d3e780a4d.mp4"
        assert entry["downloaded"] is False
        assert [file["name"] for file in dashboard.downloads()] == [old.name]

        assert main(["download", "--from-capture", "--index", "0"]) == 0
        [latest] = dashboard.media()
        assert dashboard.media_json(latest)["downloaded"] is True
        assert {file["name"] for file in dashboard.downloads()} == {old.name, entry["name"]}
        assert old.read_bytes() == b"original"


def test_cli_keeps_the_selected_title_and_explicit_output(settings, cli_recorder):
    selected = media_payload(0) | {"nickname": "selected"}
    log = write_log(settings.capture_dir, "captures-1.jsonl", [selected])
    append_capture(log, media_payload(0) | {"description": "recent"})
    append_capture(log, media_payload(0))
    explicit = settings.download_dir / "named.mp4"
    assert main(["download", "--from-capture", "--index", "0"]) == 0
    assert main(["download", "--from-capture", "--index", "2", "--out", str(explicit)]) == 0
    assert main(["download", selected["url"], "--key", KEY]) == 0
    titled, named, direct = cli_recorder.calls
    assert titled["dest"].name == "selected-9d3e780a4d.mp4"
    assert named["dest"] == explicit
    assert direct["dest"].name == "video-9d3e780a4d.mp4"


def test_the_page_and_its_script_are_served_with_a_charset(panel):
    live = panel()
    status, headers, body = live.get("/")
    assert status == 200
    assert headers["content-type"] == "text/html; charset=utf-8"
    assert b"wx-dlh" in body

    status, headers, body = live.get("/dashboard.js")
    assert status == 200
    assert "charset=utf-8" in headers["content-type"]  # the script carries Chinese text
    assert b"/api/state" in body


def test_an_unknown_path_is_a_json_404(panel):
    status, _, body = panel().get("/nope")
    assert status == 404
    assert "no such path" in json.loads(body)["error"]


# -- starting a download -----------------------------------------------------------------


def _watch_terminal(monkeypatch):
    """Capture what a poll could see at the first terminal write, before the worker continues."""
    snapshots = []
    original_setattr = Job.__setattr__

    def observe(job, name, value):
        original_setattr(job, name, value)
        if name == "state" and value in ("done", "failed", "skipped"):
            snapshots.append(job.as_json())

    monkeypatch.setattr(Job, "__setattr__", observe)
    return snapshots


def _terminal_snapshot(settings, monkeypatch, *, fail=False, existing=False):
    snapshots = _watch_terminal(monkeypatch)
    write_log(settings.capture_dir, "captures-20260911-120000.jsonl", [media_payload(0)])
    dashboard = Dashboard(settings, download=Recorder(fail=fail), echo=lambda line: None)
    with closing(dashboard):
        media = dashboard.media()[0]
        dest = dashboard.destination(media)
        if existing:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"already downloaded")
        dashboard.start_download(media.url, overwrite=False)

    assert snapshots
    return snapshots[0], dest


def test_done_terminal_state_includes_download_result(settings, monkeypatch):
    done, dest = _terminal_snapshot(settings, monkeypatch)
    assert done["state"] == "done"
    assert done["path"] == str(dest)
    assert done["name"] == dest.name
    assert done["downloaded"] == done["total"] == len(MP4_HEAD)
    assert done["looks_like_mp4"] is True
    assert done["finished_at"]


def test_failed_terminal_state_includes_error(settings, monkeypatch):
    failed, _ = _terminal_snapshot(settings, monkeypatch, fail=True)
    assert failed["state"] == "failed"
    assert "not downloaded" in failed["error"]
    assert "the CDN said no" not in failed["error"]
    assert failed["finished_at"]


def test_skipped_terminal_state_includes_existing_file(settings, monkeypatch):
    skipped, dest = _terminal_snapshot(settings, monkeypatch, existing=True)
    assert skipped["state"] == "skipped"
    assert skipped["path"] == str(dest)
    assert skipped["downloaded"] == dest.stat().st_size
    assert skipped["finished_at"]


def test_a_download_runs_and_lands_a_file(panel, captures, downloads):
    write_log(captures, "captures-20260911-120000.jsonl", [media_payload(0)])
    live = panel()
    entry = live.state()["media"][0]

    status, job = live.post("/api/download", {"url": entry["url"]})
    assert status == 202
    assert job["state"] in ("queued", "running", "done")

    done = live.wait_for("done")
    assert done["name"] == entry["name"]
    assert done["looks_like_mp4"] is True
    assert (downloads / entry["name"]).read_bytes() == MP4_HEAD

    call = live.recorder.calls[0]
    assert call["url"] == entry["url"] + "?token=0"  # url + url_token, as captured
    assert call["decode_key"] == KEY
    assert isinstance(call["decode_key"], str)  # a string the whole way down
    assert call["expected_size"] == 4_000_000

    assert live.state()["media"][0]["downloaded"] is True


def test_a_clip_that_was_never_captured_is_refused(panel, captures):
    write_log(captures, "captures-20260911-120000.jsonl", [media_payload(0)])
    status, payload = panel().post("/api/download", {"url": "https://evil.example/pwn.bin"})
    assert status == 404
    assert "not in the capture logs" in payload["error"]


def test_a_download_with_no_url_says_what_is_missing(panel):
    status, payload = panel().post("/api/download", {})
    assert status == 400
    assert "which clip" in payload["error"]


def test_a_key_that_went_through_a_float_is_refused(panel, captures):
    write_log(captures, "captures-20260911-120000.jsonl", [media_payload(0, key="1.38e+19")])
    live = panel()
    entry = live.state()["media"][0]
    assert entry["decode_key_ok"] is False

    status, payload = live.post("/api/download", {"url": entry["url"]})
    assert status == 400
    assert "not a plain digit string" in payload["error"]
    assert live.recorder.calls == []


def test_a_failed_download_is_reported_and_the_panel_survives(panel, captures):
    write_log(captures, "captures-20260911-120000.jsonl", [media_payload(0)])
    live = panel(fail=True)
    entry = live.state()["media"][0]

    live.post("/api/download", {"url": entry["url"]})
    failed = live.wait_for("failed")
    assert "not downloaded" in failed["error"]
    assert live.state()["media"][0]["downloaded"] is False  # nothing was left behind


def test_asking_again_for_a_file_already_there_skips_it(panel, captures):
    write_log(captures, "captures-20260911-120000.jsonl", [media_payload(0)])
    live = panel()
    entry = live.state()["media"][0]

    live.post("/api/download", {"url": entry["url"]})
    live.wait_for("done")

    status, job = live.post("/api/download", {"url": entry["url"]})
    assert status == 202
    assert job["state"] == "skipped"
    assert len(live.recorder.calls) == 1  # not fetched twice


def test_overwrite_downloads_it_again(panel, captures):
    write_log(captures, "captures-20260911-120000.jsonl", [media_payload(0)])
    live = panel()
    entry = live.state()["media"][0]

    live.post("/api/download", {"url": entry["url"]})
    live.wait_for("done")
    live.post("/api/download", {"url": entry["url"], "overwrite": True})
    live.wait_for("done")

    assert len(live.recorder.calls) == 2
    assert live.recorder.calls[1]["overwrite"] is True


def test_a_second_request_while_one_runs_returns_the_same_job(settings, captures):
    """One download at a time, and a double click must not queue a second copy."""
    write_log(captures, "captures-20260911-120000.jsonl", [media_payload(0)])
    gate = threading.Event()

    def blocking(url, dest, **kw):
        assert gate.wait(5)
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(MP4_HEAD)
        return DownloadResult(Path(dest), 8, 0, 8, MP4_HEAD, 0.1, None)

    dashboard = Dashboard(settings, download=blocking, echo=lambda line: None)
    try:
        url = dashboard.media()[0].url
        first = dashboard.start_download(url)
        second = dashboard.start_download(url)
        assert second.id == first.id
    finally:
        gate.set()
        dashboard.close()


# -- serving what was downloaded ---------------------------------------------------------


def test_a_finished_file_is_served_whole(panel, downloads):
    downloads.mkdir(parents=True, exist_ok=True)
    (downloads / "clip.mp4").write_bytes(MP4_HEAD)

    status, headers, body = panel().get("/files/clip.mp4")
    assert status == 200
    assert body == MP4_HEAD
    assert headers["content-type"] == "video/mp4"
    assert headers["accept-ranges"] == "bytes"


def test_a_range_request_is_answered_with_that_range(panel, downloads):
    downloads.mkdir(parents=True, exist_ok=True)
    (downloads / "clip.mp4").write_bytes(bytes(range(32)))

    status, headers, body = panel().get("/files/clip.mp4", {"Range": "bytes=4-7"})
    assert status == 206
    assert body == bytes(range(4, 8))
    assert headers["content-range"] == "bytes 4-7/32"
    assert headers["content-length"] == "4"


def test_an_unsatisfiable_range_is_a_416(panel, downloads):
    downloads.mkdir(parents=True, exist_ok=True)
    (downloads / "clip.mp4").write_bytes(MP4_HEAD)

    status, headers, _ = panel().get("/files/clip.mp4", {"Range": "bytes=999-"})
    assert status == 416
    assert headers["content-range"] == f"bytes */{len(MP4_HEAD)}"


def test_a_missing_download_is_a_404(panel):
    status, _, body = panel().get("/files/nope.mp4")
    assert status == 404
    assert "no such download" in json.loads(body)["error"]


def test_a_name_that_climbs_out_of_the_download_directory_is_refused(panel, downloads, tmp_path):
    downloads.mkdir(parents=True, exist_ok=True)
    (tmp_path / "secret.txt").write_text("not yours", encoding="utf-8")

    status, _, _ = panel().get("/files/..%2Fsecret.txt")
    assert status == 404


@pytest.mark.parametrize("name", ["../secret.txt", "sub/clip.mp4", "", "/etc/hostname"])
def test_file_path_only_resolves_inside_the_download_directory(settings, downloads, name):
    downloads.mkdir(parents=True, exist_ok=True)
    (downloads.parent / "secret.txt").write_text("not yours", encoding="utf-8")
    (downloads / "clip.mp4").write_bytes(MP4_HEAD)
    dashboard = Dashboard(settings, echo=lambda line: None)

    assert dashboard.file_path(name) is None
    assert dashboard.file_path("clip.mp4") == (downloads / "clip.mp4").resolve()


def test_the_listing_flags_a_part_file_as_resumable(panel, downloads):
    downloads.mkdir(parents=True, exist_ok=True)
    (downloads / "clip.mp4").write_bytes(MP4_HEAD)
    (downloads / "other.mp4.part").write_bytes(b"half of it")

    listing = {entry["name"]: entry for entry in panel().state()["downloads"]}
    assert listing["clip.mp4"]["partial"] is False
    assert listing["other.mp4.part"]["partial"] is True
    assert listing["clip.mp4"]["human_size"] == "12 B"


# -- range parsing -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "size", "expected"),
    [
        ("bytes=0-", 100, (0, 99)),
        ("bytes=10-19", 100, (10, 19)),
        ("bytes=90-200", 100, (90, 99)),  # clamped to what exists
        ("bytes=-10", 100, (90, 99)),  # the last ten bytes
        ("bytes=-500", 100, (0, 99)),
        ("bytes=100-", 100, None),  # first byte past the end
        ("bytes=20-10", 100, None),
        ("bytes=-0", 100, None),
        ("bytes=", 100, None),
        ("items=0-9", 100, None),
        ("bytes=0-", 0, None),  # nothing to serve
    ],
)
def test_parse_byte_range(header, size, expected):
    assert parse_byte_range(header, size) == expected


@pytest.mark.parametrize("case", ["absent", "expired", "changed", "promotion", "success"])
def test_preload_recovery_dashboard_first_snapshot_and_concurrent_reads(
    settings, monkeypatch, case
):
    media = media_payload(1, key=BIG_KEY, token="&token=current-secret", size=len(MP4_HEAD))
    media["url"] += "?encfilekey=private-query"
    write_log(settings.capture_dir, "captures-1.jsonl", [media])
    old = "old-secret"
    if case != "absent":
        CaptureLog(settings.capture_dir, "traffic").append(
            {
                "kind": "flow",
                "method": "GET",
                "status": 206,
                "host": "finder.video.qq.com",
                "path": f"/251/clip1?encfilekey=private-query&token={old}",
            }
        )
    snapshots = _watch_terminal(monkeypatch)
    messages, requests = [], []
    probing, release = threading.Event(), threading.Event()
    good = bytes(a ^ b for a, b in zip(MP4_HEAD, keystream(BIG_KEY, len(MP4_HEAD)), strict=True))

    def respond(opener, request, timeout):
        probe = bool(request.get_header("Range"))
        requests.append(request.full_url)
        if probe:
            probing.set()
            assert release.wait(timeout=5)
            if case == "expired":
                raise TimeoutError(f"{request.full_url} {BIG_KEY}")
        body = good if probe or (old in request.full_url and case != "changed") else MP4_HEAD
        response = io.BytesIO(body)
        response.status = 206 if probe else 200
        response.headers = {"content-length": str(len(body))}
        if probe:
            response.headers["content-range"] = "bytes 0-11/12"
        return response

    def refuse(path, target):
        raise PermissionError(f"{media['url']} {BIG_KEY}")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", respond)
    monkeypatch.setattr("wx_dlh.server.port_open", lambda *args: False)
    if case == "promotion":
        monkeypatch.setattr(Path, "replace", refuse)
    with closing(Dashboard(settings, echo=messages.append)) as panel:
        selected = panel.media()[0]
        dest = panel.destination(selected)
        if case != "absent":
            dest.parent.mkdir()
            dest.write_bytes(MP4_HEAD + b"original")
        job = panel.start_download(selected.url, overwrite=True)
        if case != "absent":
            try:
                assert probing.wait(5)
                assert panel.start_download(selected.url, overwrite=True) is job
                assert panel.state()["jobs"][0]["state"] == "running"
                assert panel.file_path(dest.name).read_bytes() == MP4_HEAD + b"original"
            finally:
                release.set()

    [terminal] = snapshots
    assert terminal["finished_at"]
    if case == "success":
        assert terminal["state"] == "done" and terminal["path"] == str(dest)
        assert dest.read_bytes() == MP4_HEAD
        assert len(requests) == 3
    else:
        assert terminal["state"] == "failed" and not terminal["path"]
        for text in (terminal["error"], "\n".join(messages)):
            assert "not downloaded" in text
            assert ("Try playing" in text) == (case != "promotion")
            for private in ("https://", "private-query", old, "current-secret", BIG_KEY):
                assert private not in text
        if case == "absent":
            assert not dest.exists() and not panel.downloads()
            assert not panel.media_json(selected)["downloaded"]
        else:
            assert dest.read_bytes() == MP4_HEAD + b"original"


def test_preload_recovery_partial_moved_during_dashboard_listing(dashboard, downloads, monkeypatch):
    downloads.mkdir()
    part = downloads / "clip.mp4.part"
    part.write_bytes(b"partial")
    isolated = downloads / ".failed-1"
    isolated.mkdir()
    is_file = Path.is_file

    def move_during_poll(path):
        present = is_file(path)
        if path == part and present:
            part.rename(isolated / part.name)
        return present

    monkeypatch.setattr(Path, "is_file", move_during_poll)
    assert dashboard.downloads() == []


def offline_get(dashboard, path, headers=None):
    """Drive the GET dispatcher including Range handling, without creating a socket."""
    handler = object.__new__(DashboardHandler)
    handler.server = SimpleNamespace(dashboard=dashboard)
    handler.headers = headers or {}
    handler.path = path
    handler.wfile = io.BytesIO()
    status = []
    fields = {}
    handler.send_response = status.append
    handler.send_header = fields.__setitem__
    handler.end_headers = lambda: None
    handler.do_GET()
    return status[0], fields, handler.wfile.getvalue()


@pytest.fixture
def redroid_feed(settings, dashboard):
    write_log(settings.capture_dir, "captures-test.jsonl", [media_payload(1)])
    settings.download_dir.mkdir()
    stage = settings.download_dir / ".redroid-work"
    stage.mkdir()
    (stage / "0.mp4").write_bytes(b"not public")
    base = dict(
        source="Redroid",
        card_date="2024-02-29",
        author="<作者>",
        saved_at="2025-12-01T12:00:00.835295+00:00",
    )
    digest = hashlib.sha256(MP4_HEAD).hexdigest()
    video = dict(
        **base,
        title="视频",
        name=f"2024-02-29-视频-{digest[:10]}.mp4",
        kind="video",
        sha256=digest,
        duration_s=12.5,
    )
    (settings.download_dir / video["name"]).write_bytes(MP4_HEAD)
    contents = [b"png1", b"png2"]
    group = hashlib.sha256(b"".join(hashlib.sha256(c).digest() for c in contents)).hexdigest()
    pictures = dict(
        **base,
        title="<图文>",
        name=f"2024-02-29-图文-{group[:10]}",
        kind="pictures",
        sha256=group,
        duration_s=None,
        pages=[],
    )
    directory = settings.process_dir / pictures["name"]
    directory.mkdir(parents=True)
    for i, c in enumerate(contents, 1):
        name = f"page-{i:03d}.png"
        (directory / name).write_bytes(c)
        digest = hashlib.sha256(c).hexdigest()
        pictures["pages"].append(dict(file=name, sha256=digest, png_sha256=digest))
    (directory / "text.txt").write_text("<script>合成</script>\n", encoding="utf-8")
    (directory / "shots.json").write_text("{}")
    (directory / "text.json").write_text("{}")
    (directory / "page-003.png").write_bytes(b"unregistered")
    log = CaptureLog(settings.capture_dir, name="redroid")
    log.append(video)
    return dashboard, log, video, pictures, directory


def test_redroid_dashboard_mixed(redroid_feed):
    dashboard, log, video, pictures, _ = redroid_feed
    line = json.dumps(pictures, ensure_ascii=False).encode() + b"\n"
    cut = line.index("文".encode()) + 1
    with log.path.open("ab") as stream:
        stream.write(line[:cut])
    assert [entry["name"] for entry in dashboard.state()["downloads"]] == [video["name"]]
    with log.path.open("ab") as stream:
        stream.write(line[cut:])
    state = dashboard.state()
    assert len(state["logs"]) == 1 and "redroid-" not in str(state["logs"])
    assert [item["url"] for item in state["media"]] == [media_payload(1)["url"]]
    rows = {item["kind"]: item for item in state["downloads"]}
    assert len(state["downloads"]) == 2
    for expected in [video, pictures]:
        row = rows[expected["kind"]]
        assert "url" not in row and "decode_key" not in row
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", row["modified"])
        for field in ["title", "author", "card_date", "duration_s", "source"]:
            assert row[field] == expected[field]
        with pytest.raises(LookupError):
            dashboard.start_download(row["name"])
    assert rows["pictures"]["page_count"] == 2
    assert rows["pictures"]["modified"] == "2025-12-01T12:00:00+00:00"
    code, headers, body = offline_get(dashboard, "/files/" + video["name"], {"range": "bytes=4-7"})
    assert (code, body, headers["content-range"]) == (206, b"ftyp", "bytes 4-7/12")
    prefix = "/pictures/" + pictures["sha256"] + "/"
    assert [offline_get(dashboard, prefix + str(i))[2] for i in (1, 2)] == [b"png1", b"png2"]
    code, headers, body = offline_get(dashboard, prefix + "text")
    assert code == 200 and headers["content-type"].startswith("text/plain")
    assert body.decode() == "<script>合成</script>\n"
    (dashboard.settings.download_dir / video["name"]).unlink()
    dashboard.settings.download_dir.rename(dashboard.settings.download_dir.with_name("moved"))
    assert [row["kind"] for row in dashboard.downloads()] == ["pictures"]


@pytest.mark.parametrize("linked_root", [False, True])
def test_redroid_dashboard_paths(redroid_feed, linked_root):
    dashboard, log, video, pictures, directory = redroid_feed
    if linked_root:
        root = directory.parent
        external = root.rename(root.with_name("external"))
        root.symlink_to(external, target_is_directory=True)
    log.append(pictures)
    assert any(row["kind"] == "pictures" for row in dashboard.downloads())
    prefix = "/pictures/" + pictures["sha256"] + "/"
    assert offline_get(dashboard, prefix + "1")[0] == 200
    for tail in (
        "0",
        "3",
        "/1",
        "../1",
        "%2e%2e%2f1",
        "..\\1",
        "1%2F..",
        "text.txt",
        "shots.json",
        "page-003.png",
        "text.json",
        "1/2",
        "%252e%252e",
    ):
        assert offline_get(dashboard, prefix + tail)[0] == 404
    assert offline_get(dashboard, "/pictures/" + "f" * 64 + "/1")[0] == 404
    for name in [".redroid-work%2F0.mp4", "%2Fsecret", "..%5Csecret", log.path.name]:
        assert offline_get(dashboard, "/files/" + name)[0] == 404
    for name, route in [("page-001.png", "1"), ("text.txt", "text")]:
        page = directory / name
        original = page.rename(directory / ("other-" + name))
        page.symlink_to(original)
        assert offline_get(dashboard, prefix + route)[0] == 404
        page.unlink()
        original.rename(page)
    moved = directory.rename(directory.with_name("elsewhere"))
    directory.symlink_to(moved, target_is_directory=True)
    assert offline_get(dashboard, prefix + "1")[0] == 404
    directory.unlink()
    moved.rename(directory)
    for bad in ("../elsewhere", "/secret", "..\\secret", "%2e%2e"):
        log.path.write_text(json.dumps(pictures | {"name": bad}) + "\n")
        assert offline_get(dashboard, prefix + "text")[0] == 404
    pictures["pages"][0]["file"] = "shots.json"
    log.path.write_text(json.dumps(pictures) + "\n")
    assert offline_get(dashboard, prefix + "1")[0] == 404
    link = dashboard.settings.download_dir / "link.mp4"
    link.symlink_to(link.parent / video["name"])
    assert dashboard.file_path(link.name) is None


def test_redroid_dashboard_render(redroid_feed):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed for the simulated dashboard DOM")
    dashboard, log, video, pictures, _ = redroid_feed
    log.append(pictures)
    script = r"""
    const fs = require("fs"), assert = require("assert");
    class Element {
      constructor(tag) { this.tag = tag; }
      children = [];
      textContent = "";
      appendChild(e) { this.children.push(e); }
      append(...items) { this.children.push(...items); }
      addEventListener(name, fn) { this[name] = fn; }
      scrollIntoView() {}
      pause() {}
      set innerHTML(value) { throw Error("unsafe HTML"); }
    }
    const nodes = {};
    const get = id => nodes[id] ??= new Element(id);
    const {state, text, prefix} = JSON.parse(fs.readFileSync(0,"utf8"));
    const page = {
      document: {getElementById:get,createElement:tag=>new Element(tag)},
      fetch: url => {
        if (url==="/api/state") return new Promise(()=>{});
        assert.equal(url,prefix+"text");
        return Promise.resolve({ok:true,text:async()=>text});
      }
    };
    require("vm").runInNewContext(fs.readFileSync(process.argv[1],"utf8"),page);
    page.render(state);
    const walk = n => [n,...(n.children||[]).flatMap(walk)];
    const byTag = (n,tag) => walk(n).filter(x=>x.tag===tag);
    const label = n => walk(n).map(x=>x.textContent).join(" ");
    assert.equal(byTag(get("media"),"button")[0].textContent,"下载");
    const rows=get("files").children;
    assert.equal(rows.length,2);
    for(const row of rows) {
      assert(!label(row).includes("下载"));
      for(const field of ["Redroid","<作者>","2024-02-29"]) assert(label(row).includes(field));
    }
    const video=rows.find(row=>label(row).includes("视频"));
    assert(label(video).includes("12.5"));
    const [a]=byTag(video,"a");
    assert.equal(a.textContent,"另存为");
    assert.equal(a.href,"/files/"+encodeURIComponent(a.download));
    byTag(video,"button")[0].click();
    assert.equal(get("video").src,a.href);
    const post=rows.find(row=>label(row).includes("<图文>"));
    assert(label(post).includes("不适用"));
    assert.equal(byTag(post,"a").length,0);
    (async()=>{
      await byTag(post,"button")[0].click();
      assert.deepEqual(byTag(get("pictures"),"img").map(e=>e.src),[prefix+"1",prefix+"2"]);
      assert(label(get("pictures")).includes(text));
    })().catch(e=>{console.error(e);process.exitCode=1});
    """
    prefix = "/pictures/" + pictures["sha256"] + "/"
    payload = dict(state=dashboard.state(), prefix=prefix, text="<script>合成</script>")
    subprocess.run(
        [node, "-e", script, str(asset_source("dashboard.js"))],
        input=json.dumps(payload),
        text=True,
        check=True,
        timeout=10,
    )


def test_redroid_serve_process_directory(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setenv("WX_DLH_PROCESS_DIR", str(tmp_path))
    monkeypatch.setattr("wx_dlh.server.serve", lambda settings: seen.append(settings) or 0)
    assert main(["serve"]) == 0
    assert seen[0].process_dir == tmp_path


def test_proxy_names_unchanged(dashboard, captures, downloads):
    item = media_payload(5, token="?temporary") | {"description": "猫 in a box!"}
    write_log(captures, "captures-one.jsonl", [item])
    digest = hashlib.sha1(item["url"].encode(), usedforsecurity=False).hexdigest()[:10]
    name = f"猫-in-a-box-{digest}.mp4"
    assert dashboard.destination(dashboard.find(item["url"])) == downloads / name
    assert suggest_filename(item["url"], description=item["description"]) == name
    assert dashboard.start_download(item["url"]).name == name
    dashboard.close()
    assert (downloads / name).read_bytes() == MP4_HEAD
    with pytest.raises(LookupError):
        dashboard.start_download(item["url"] + "?other")


# Workflow HTTP contracts. No listeners, proxy probes or external commands.
PROGRESS = "/api/workflow/state?ids="
DETAIL = "/api/workflow/detail?pipeline=local&video="
MANUAL = "/api/workflow"
LOCAL = '[[pipelines.local.steps]]\nname="one"\nuses="shots"\n'
OTHER = LOCAL.replace("local", "other")
STAMP = "2026-01-02T03:04:05+00:00"


@pytest.fixture
def panel_config(settings, monkeypatch):
    monkeypatch.setenv("WX_DLH_PROCESS_DIR", str(settings.process_dir))
    config = workflow._home() / "workflows.toml"
    config.parent.mkdir(parents=True)
    config.write_text(LOCAL + OTHER)
    return config


def clips(dashboard, *names):
    folder = dashboard.settings.download_dir
    folder.mkdir(exist_ok=True)
    paths = [folder / name for name in names]
    for path in paths:
        path.write_bytes(MP4_HEAD)
    return paths


def api(dash, path="/api/state"):
    code, _, body = offline_get(dash, path)
    assert code == 200, body
    return json.loads(body)


def ids(dash):
    return [row["video_id"] for row in api(dash)["downloads"] if "video_id" in row]


def progress(dash, key):
    return api(dash, PROGRESS + key)[key]["local"]


def submit(dash, videos, mode="resume", **changes):
    data = dict(videos=videos, mode=mode, pipeline="local") | changes
    return post(dash, HERE, path=MANUAL, body=json.dumps(data).encode())


def snapshot(dash, path, *statuses):
    key = workflow._digest(str(path))
    filename = workflow._home() / "workflows/videos" / key / "state.json"
    base = dash.settings.process_dir / key
    steps = [
        dict(
            name=f"s{i}",
            status=status,
            started_at=STAMP,
            finished_at=None,
            log=f"logs/{i:032x}/{i}.log",
            reason=None,
            exit_code=0 if status == "success" else None,
            fingerprint="f" * 64,
        )
        for i, status in enumerate(statuses)
    ]
    status = "success" if all(s == "success" for s in statuses) else "failed"
    records = {
        name: dict(
            steps=steps,
            status=status,
            title="",
            author="",
            manual_ns=0,
            output_dir=str(base / name / ("a" * 32) / path.stem),
        )
        for name in ("local", "other")
    }
    info = path.stat()
    data = dict(
        version=1, video=str(path), size=info.st_size, mtime_ns=info.st_mtime_ns, pipelines=records
    )
    workflow._write(filename, data)
    return filename, data


def test_panel_workflow_state(redroid_feed, panel_config):
    dash, log, video, pictures, _ = redroid_feed
    log.append(pictures)
    regular, *_ = clips(dash, "clip.MP4", "part.mp4.part", "notes.txt")
    state = api(dash)
    assert state["pipelines"] == ["local", "other"]
    rows = {row["name"]: row for row in state["downloads"]}
    assert {n for n, r in rows.items() if "video_id" in r} == {regular.name, video["name"]}
    keys = ids(dash)
    assert keys == ids(dash) and len(keys) == 2
    assert all(re.fullmatch("[a-f0-9]{32}", k) for k in keys)
    a, b = rows[regular.name]["video_id"], rows[video["name"]]["video_id"]
    assert progress(dash, a)["status"] == "new"
    assert api(dash, DETAIL + a)["results"] == []
    assert not panel_config.with_suffix("").exists()
    states = ["success", "failed", "skipped", "interrupted", "running", "pending"]
    snapshot(dash, regular, *states)
    snapshot(dash, regular.parent / video["name"], "success")
    data = api(dash, PROGRESS + a + "," + b)
    assert list(data[a]) == ["local", "other"]
    assert [s["status"] for s in data[a]["local"]["steps"]] == states
    assert data[b]["other"]["status"] == "success"
    for bad in [
        PROGRESS,
        PROGRESS + a + "&ids=" + a,
        PROGRESS + "../",
        PROGRESS + a + "&step=1",
        PROGRESS + ",".join([a] * 51),
        DETAIL,
        DETAIL + a + "&pipeline=x",
        DETAIL + a + "&path=x",
        DETAIL + a + "&video=" + a,
        DETAIL.replace("local", "..") + a,
    ]:
        assert offline_get(dash, bad)[0] == 400
    for stale in [PROGRESS + "0" * 32, DETAIL.replace("local", "unknown") + a]:
        assert offline_get(dash, stale)[0] == 409
    assert offline_get(dash, MANUAL)[0] == 404
    regular.write_bytes(b"new")
    assert offline_get(dash, DETAIL + a)[0] == 409
    path = regular.parent / video["name"]
    os.utime(path, ns=(0, path.stat().st_mtime_ns + 1_000_000))
    assert offline_get(dash, PROGRESS + b)[0] == 409
    assert all(progress(dash, key)["status"] == "new" for key in ids(dash))


def test_panel_workflow_poll(dashboard, panel_config, monkeypatch):
    a, b = clips(dashboard, "a.mp4", "b.mp4")
    first, second = ids(dashboard)
    path, data = snapshot(dashboard, a, "success")
    snapshot(dashboard, b, "success")
    original = Path.open

    def replace_after_open(file, *args, **kwargs):
        stream = original(file, *args, **kwargs)
        if file == path:
            monkeypatch.setattr(Path, "open", original)
            snapshot(dashboard, a, "failed", "skipped")
        return stream

    monkeypatch.setattr(Path, "open", replace_after_open)
    assert progress(dashboard, first)["status"] == "success"
    assert [s["status"] for s in progress(dashboard, first)["steps"]] == ["failed", "skipped"]
    for corrupt in [True, False]:
        if corrupt:
            path.write_text("{")
        else:
            workflow._write(path, data)
            fail_log_operation(monkeypatch, path, "open", PermissionError)
        rows = api(dashboard, PROGRESS + first + "," + second)
        assert rows[first]["local"]["status"] == "unavailable"
        assert rows[second]["local"]["status"] == "success"
        if corrupt:
            assert path.read_text() == "{"
    assert not (panel_config.with_suffix("") / "runner.lock").exists()


def idle_worker(*args, **kwargs):
    return SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO(), wait=lambda: None)


@pytest.mark.parametrize("status", ["pending", "running"])
def test_panel_workflow_poll_worker_finishes(dashboard, panel_config, monkeypatch, status):
    [video] = clips(dashboard, "a.mp4")
    [key] = ids(dashboard)
    marker = dashboard.workflows.videos[key].marker(panel_config.with_suffix(""), "local")
    workflow._write(marker, dict(batch="a" * 32, status=status, pid=1, run=None))
    read = dashboard_workflow._snapshot

    def finish_after_read(root, item):
        state = read(root, item)
        snapshot(dashboard, video, "success")
        marker.unlink()
        return state

    with monkeypatch.context() as patch:
        patch.setattr(workflow, "_alive", lambda pid: marker.exists())
        patch.setattr(dashboard_workflow, "_snapshot", finish_after_read)
        assert progress(dashboard, key)["manual"] == status
    done = progress(dashboard, key)
    assert done["manual"] is None and done["status"] == "success"


def test_panel_workflow_poll_budget(dashboard, panel_config, monkeypatch):
    paths = clips(dashboard, *(f"{i:04}.mp4" for i in range(2000)))
    for video in paths:
        snapshot(dashboard, video, "success")
    root = panel_config.with_suffix("")
    # Populate both markers per row on the cold/hot and last pages, without starting steps.
    keys = ids(dashboard)
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", idle_worker)
        for pipe in ("local", "other"):
            assert submit(dashboard, keys[:50] + keys[-50:], pipeline=pipe)[0] == 202
    reads = []
    original, scan, stat = Path.open, os.scandir, Path.stat

    def watch(file, *args, **kw):
        if file != panel_config:
            reads.append(file)
        return original(file, *args, **kw)

    def guard(path):
        assert not Path(path).is_relative_to(root)
        return scan(path)

    def listing(file, *args, **kwargs):
        assert not file.is_relative_to(root)
        return stat(file, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", guard)
    monkeypatch.setattr(Path, "open", watch)
    for page in [0, 0, 1950]:
        with monkeypatch.context() as check:
            check.setattr(Path, "stat", listing)
            keys = ids(dashboard)
        assert len(keys) == 2000 and not reads
        selected = keys[page : page + 50]
        rows = api(dashboard, PROGRESS + ",".join(selected))
        assert list(rows) == selected
        assert all(row["other"]["status"] == "success" for row in rows.values())
        states = [file for file in reads if file.name == "state.json"]
        assert len(states) == len(set(states)) == 50
        others = [file for file in reads if file not in states]
        assert len(set(others)) == len(others) == 100
        assert all(f.is_relative_to(root / "panel") for f in others)
        assert all(row["local"]["manual"] == "pending" for row in rows.values())
        reads.clear()


def test_panel_workflow_log(dashboard, panel_config):
    [video] = clips(dashboard, "test.mp4")
    [key] = ids(dashboard)
    path, data = snapshot(dashboard, video, "failed", "failed", "interrupted", "skipped", "success")
    steps = data["pipelines"]["local"]["steps"]
    reasons = ["nonzero exit", "timeout", "runner exited", "previous step failed", None]
    for i, (step, reason) in enumerate(zip(steps, reasons, strict=True)):
        step.update(reason=reason)
        if not i:
            step.update(exit_code=7, finished_at=STAMP)
        workflow._write(path.parent / step["log"], step)
    workflow._write(path, data)
    assert [s["reason"] for s in progress(dashboard, key)["steps"]] == reasons

    def logs():
        return api(dashboard, DETAIL + key)["logs"]

    assert logs()[0] == dict(
        status="failed", started_at=STAMP, finished_at=STAMP, reason="nonzero exit", exit_code=7
    )
    assert [r["reason"] for r in logs()] == reasons
    files = [path.parent / s["log"] for s in steps]
    files[1].unlink()
    files[2].write_bytes(b"{")
    files[3].unlink()
    files[3].symlink_to(files[0])
    steps[4]["log"] = "../outside"
    workflow._write(path, data)
    assert logs()[1:] == [None] * 4
    assert progress(dashboard, key)["steps"][1]["reason"] == "timeout"
    for folder in [
        files[0].parent,
        files[0].parent.parent,
        path.parent,
        path.parent.parent,
        panel_config.with_suffix(""),
    ]:
        target = folder.rename(folder.with_name("linked"))
        folder.symlink_to(target, target_is_directory=True)
        assert not any(logs())
        folder.unlink()
        target.rename(folder)


def test_panel_workflow_redaction(dashboard, panel_config):
    [video] = clips(dashboard, "test.mp4")
    [key] = ids(dashboard)
    secrets = [
        "Authorization: Bearer ",
        "sk-",
        "api_key=",
        "token=",
        "password=",
        "secret=",
        "decode_key=",
    ]
    path, data = snapshot(dashboard, video, *(["failed"] * len(secrets)))
    for prefix, step in zip(secrets, data["pipelines"]["local"]["steps"], strict=True):
        step.update(reason=prefix + "SENTINEL", stderr="SENTINEL", env="SENTINEL", argv="SENTINEL")
        workflow._write(
            path.parent / step["log"],
            step
            | dict(reason="timeout", finished_at=step["reason"], exit_code=3, stdout="SENTINEL"),
        )
    workflow._write(path, data)
    for name in [
        PROGRESS + key,
        DETAIL + key,
        DETAIL + key + "&cmd=SENTINEL",
        MANUAL + "/SENTINEL",
    ]:
        code, _, body = offline_get(dashboard, name)
        assert b"SENTINEL" not in body and b"logs/" not in body and b"argv" not in body
        if code == 200:
            assert body.decode().count("[已遮住]") >= len(secrets)
    assert all(
        entry["reason"] == "timeout" and entry["started_at"] == STAMP and entry["exit_code"] == 3
        for entry in api(dashboard, DETAIL + key)["logs"]
    )


def test_panel_workflow_results(dashboard, panel_config, monkeypatch):
    [video] = clips(dashboard, "test.mp4")
    [key] = ids(dashboard)
    path, data = snapshot(dashboard, video, "success")
    pipe = data["pipelines"]["local"]
    directory = Path(pipe["output_dir"])
    directory.mkdir(parents=True)
    maximum = b"x" * (256 << 10)
    good = {
        "summary.md": b"# <ok>",
        "archive.TXT": b"archive",
        "eval.json": b"{}",
        "tags.md": b"tags",
        "transcript.txt": maximum,
    }
    bad = {
        ".private.md": b"x",
        "text.json": b"x",
        "SHOTS.JSON": b"x",
        "text-" + "a" * 32 + ".json": b"x",
        "x.exe": b"x",
        "binary.txt": b"x\0",
        "bad.md": b"\xff",
        "over.txt": maximum + b"x",
        "gone.md": b"x",
    }
    for name, value in (good | bad).items():
        (directory / name).write_bytes(value)
    (directory / "nested").mkdir()
    (directory / "nested/a.txt").write_bytes(b"no")
    (directory / "link.txt").symlink_to(directory / "tags.md")
    (directory / "hard.txt").hardlink_to(directory / "binary.txt")
    old = directory.parent.with_name("b" * 32) / video.stem
    old.mkdir(parents=True)
    (old / "summary.md").write_bytes(b"previous")
    fail_log_operation(monkeypatch, directory / "gone.md", "open", FileNotFoundError)

    def results():
        return api(dashboard, DETAIL + key)["results"]

    assert results() == [dict(name=n, text=v.decode()) for n, v in good.items()]
    for folder in [directory, *list(directory.parents)[:4]]:
        target = folder.rename(folder.with_name("elsewhere"))
        folder.symlink_to(target, target_is_directory=True)
        assert results() == []
        folder.unlink()
        target.rename(folder)
    for fake in [
        directory / "nested",
        directory.parent / "another",
        directory.parent.parent / "bad" / video.stem,
        directory.parent.parent.parent / "other" / ("a" * 32) / video.stem,
    ]:
        fake.mkdir(parents=True, exist_ok=True)
        (fake / "summary.md").write_text("wrong")
        pipe["output_dir"] = str(fake)
        workflow._write(path, data)
        assert results() == []


@pytest.mark.parametrize("host,address", PANEL_HOSTS)
def test_panel_workflow_origin(dashboard, panel_config, host, address, monkeypatch):
    clips(dashboard, "one.mp4")
    [key] = ids(dashboard)
    launches = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: launches.append(a) or idle_worker())
    body = json.dumps(dict(pipeline="local", mode="resume", videos=[key])).encode()
    for origin, bad in BAD_ORIGINS:
        for payload in [b"{", body]:
            assert post(dashboard, origin, bad, path=MANUAL, body=payload)[0] == 403
    assert not launches and not panel_config.with_suffix("").exists()
    assert (
        post(dashboard, "http://" + host, host, address=address, path=MANUAL, body=body)[0] == 202
    )
    assert post(dashboard, None, path=MANUAL, body=body)[0] == 403
    assert submit(dashboard, [key])[0] == 409
    assert len(launches) == 1


def test_panel_workflow_request(dashboard, panel_config, monkeypatch):
    _, video = clips(dashboard, "a.mp4", "b.mp4")
    keys = ids(dashboard)
    launches = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: launches.append(a))
    for body, length in BAD_BODIES:
        assert post(dashboard, HERE, path=MANUAL, body=body, length=length)[0] == 400
    payload = json.dumps(dict(videos=keys, mode="resume", pipeline="local")).encode()
    for wrong in [b'{"pipeline":"local",' + payload[1:], b"{}", b'{"videos":[]}']:
        assert post(dashboard, HERE, path=MANUAL, body=wrong)[0] == 400
    assert post(dashboard, HERE, path=MANUAL + "?x=1", body=payload)[0] == 400
    for videos in [
        [],
        None,
        keys[0],
        [None],
        ["../clip.mp4"],
        ["https://invalid"],
        ["A" * 32],
        [2],
    ]:
        assert submit(dashboard, videos)[0] == 400
    for extra in [
        dict(mode=True),
        dict(mode="full"),
        dict(steps=[]),
        dict(run="x"),
        dict(pipeline="../x"),
        dict(pipeline=1),
        dict(pipeline=""),
        dict(force=True),
    ]:
        assert submit(dashboard, keys, **extra)[0] == 400
    assert submit(dashboard, keys, pipeline="missing")[0] == 409
    assert submit(dashboard, [*keys, "0" * 32])[0] == 409
    video.unlink()
    assert submit(dashboard, keys)[0] == 409
    video.symlink_to(video.parent / "a.mp4")
    assert submit(dashboard, keys)[0] == 409
    assert not launches and not panel_config.with_suffix("").exists()


def recorder(config, base, *names, keep=False, auto=False):
    script = base / "step.py"
    script.write_text("""
import sys, os, time
from pathlib import Path
video,out,label=sys.argv[1:]
base=Path(__file__).parent
with (base/"events").open("a") as stream:
    print(Path(video).name, label, file=stream)
Path(out,"result.txt").write_text(os.environ["WX_DLH_TITLE"]+"|"+os.environ["WX_DLH_AUTHOR"])
deadline=time.monotonic()+15
while (base/"hold").exists() or (base/("hold-"+Path(video).name)).exists():
    if time.monotonic()>deadline: sys.exit(2)
    time.sleep(.01)
(base/"done").touch()
if (base/label).exists(): sys.exit(3)
""")
    text = '[pipelines.local]\non=["download"]\n' if auto else ""
    for name in names:
        args = json.dumps([sys.executable, str(script), "{video}", "{out}", name])
        text += f'[[pipelines.local.steps]]\nname="{name}"\nrun={args}\n'
        if keep:
            text += "continue_on_error=true\n"
    config.write_text(text)
    return base / "events"


def finished(dash, key):
    until(lambda: progress(dash, key)["manual"] not in ("pending", "running"))
    return progress(dash, key)


@pytest.mark.parametrize("change", ["missing", "invalid", "removed", "different", "video"])
def test_panel_workflow_stale(dashboard, panel_config, tmp_path, monkeypatch, change):
    from tests.test_workflow import observed_workers, waiting

    [video] = clips(dashboard, "clip.mp4")
    events = recorder(panel_config, tmp_path, "one", auto=change == "invalid")
    original = panel_config.read_text()
    [key] = ids(dashboard)
    root = panel_config.with_suffix("")
    if change == "invalid":
        [other] = clips(dashboard, "other.mp4")
        monkeypatch.setattr(workflow, "_wake", lambda: None)
        for path in video, other:
            workflow.notify_saved(path, settings=dashboard.settings)
        tickets = {p: p.read_bytes() for p in root.glob("queue/*.json")}
        assert len(tickets) == 2
    with observed_workers(tmp_path, monkeypatch) as children, workflow._lock(root):
        assert submit(dashboard, [key])[0] == 202
        if os.name == "posix":
            until(lambda: waiting(root, children))
        assert progress(dashboard, key)["manual"] == "pending"
        if change == "missing":
            panel_config.unlink()
        elif change == "invalid":
            panel_config.write_text("bad")
            state = api(dashboard)
            assert state["workflow_error"] == "流水线配置不可用，请检查 workflows.toml"
            assert "pipelines" not in state
            assert {row["name"] for row in state["downloads"]} == {video.name, other.name}
            assert all("video_id" not in row for row in state["downloads"])
            assert offline_get(dashboard, PROGRESS + key)[0] == 409
            assert {p: p.read_bytes() for p in root.glob("queue/*.json")} == tickets
            assert not list(root.glob("batches/*.log"))
        elif change == "removed":
            panel_config.write_text(OTHER)
        elif change == "different":
            recorder(panel_config, tmp_path, "two")
        else:
            video.write_bytes(b"changed")
        assert (
            submit(dashboard, [key], pipeline="other" if change == "removed" else "local")[0] == 409
        )
    # Leave the change in place until the independent child has rejected this version.
    folder = root / "panel"
    until(lambda: any('"failed"' in p.read_text() for p in folder.glob("*.json")))
    if change == "invalid":
        assert len(list(folder.glob("*.json"))) == 1
        assert {p: p.read_bytes() for p in root.glob("queue/*.json")} == tickets
        assert not list(root.glob("batches/*.log"))
        assert workflow.drain() == 1 and (root / "batches/blocked.log").exists()
    panel_config.write_text(original)
    refreshed = {row["name"]: row["video_id"] for row in api(dashboard)["downloads"]}
    fresh = refreshed[video.name]
    if change == "invalid":
        assert progress(dashboard, refreshed[other.name]) == dict(
            status="new", steps=[], manual=None
        )
    assert progress(dashboard, fresh)["manual"] == "failed"
    assert not events.exists()
    assert main(["workflow", "local", str(video)]) == 0
    assert progress(dashboard, fresh)["manual"] is None
    panel_config.write_text(OTHER)
    assert submit(dashboard, [fresh], pipeline="other")[0] == 409
    assert offline_get(dashboard, DETAIL + fresh)[0] == 409


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("change", ["replaced", "blocked", "missing", "automatic"])
def test_panel_workflow_replaced(dashboard, panel_config, tmp_path, batch, change):
    _, video = clips(dashboard, "a.mp4", "b.mp4")
    events = recorder(panel_config, tmp_path, "one", auto=True)
    root = panel_config.with_suffix("")
    snapshot(dashboard, video, "success")
    keys = ids(dashboard)
    with workflow._lock(root):
        assert submit(dashboard, keys if batch else keys[1:], "force")[0] == 202
        if change == "missing":
            moved = video.rename(tmp_path / "away")
        else:
            video.write_bytes(MP4_HEAD + b"new")
        if change == "blocked":
            (root / "active.json").write_text("{")
        if change == "automatic":
            job = workflow._input(video, dashboard.settings.process_dir)
            steps = workflow._load(panel_config.parent, [])["local"]["steps"]
            workflow._run(root, job, "local", steps, task="1" * 20)
            assert progress(dashboard, ids(dashboard)[1])["manual"] == "pending"
    expected = "blocked" if change == "blocked" else "failed"
    if change == "missing":
        until(lambda: any('"failed"' in p.read_text() for p in root.glob("panel/*.json")))
        moved.rename(video)
    key = ids(dashboard)[1]
    record = finished(dashboard, key)
    assert record["manual"] == expected
    assert record["status"] == ("success" if change in ("automatic", "missing") else "new")
    output = events.read_text() if events.exists() else ""
    assert output.count("b.mp4") == int(change == "automatic")
    (root / "active.json").unlink(missing_ok=True)
    assert main(["workflow", "local", str(video)]) == 0
    assert progress(dashboard, key)["manual"] is None
    video.write_bytes(MP4_HEAD + b"another version")
    fresh = ids(dashboard)[1]
    assert progress(dashboard, fresh) == dict(status="new", steps=[], manual=None)
    assert api(dashboard, DETAIL + fresh) == dict(logs=[], results=[])


def test_panel_workflow_repaired_state(dashboard, panel_config, tmp_path):
    [video] = clips(dashboard, "a.mp4")
    events = recorder(panel_config, tmp_path, "one")
    [key] = ids(dashboard)
    assert main(["workflow", "local", str(video)]) == 0
    [state] = panel_config.with_suffix("").glob("videos/*/state.json")
    link = tmp_path / "extra-link"
    link.hardlink_to(state)
    assert submit(dashboard, [key], "force")[0] == 202
    assert finished(dashboard, key)["manual"] == "blocked"
    link.unlink()
    repaired = progress(dashboard, key)
    assert repaired["status"] == "success" and repaired["manual"] == "blocked"
    assert events.read_text().splitlines() == ["a.mp4 one"]
    assert submit(dashboard, [key], "force")[0] == 202
    retried = finished(dashboard, key)
    assert retried["status"] == "success" and retried["manual"] is None
    assert events.read_text().splitlines() == ["a.mp4 one"] * 2


def test_panel_workflow_ticket(dashboard, panel_config, inline_worker):
    [video] = clips(dashboard, "a.mp4")
    [key] = ids(dashboard)
    root = panel_config.with_suffix("")
    path, state = snapshot(dashboard, video, "success")
    pipe = state["pipelines"]["local"]
    pipe.update(task="1" * 20, status="running")
    workflow._write(path, state)
    (root / "active.json").write_text("{")
    assert submit(dashboard, [key])[0] == 202
    pipe["status"] = "success"
    workflow._write(path, state)
    assert progress(dashboard, key)["manual"] == "blocked"
    pipe["task"] = "2" * 20
    workflow._write(path, state)
    assert progress(dashboard, key)["manual"] is None
    marker = dashboard.workflows.videos[key].marker(root, "local")
    workflow._write(marker, dict(batch="a" * 32, status="failed", revision="b" * 64))
    assert progress(dashboard, key)["manual"] == "failed"


@pytest.mark.parametrize("change", ["different", "broken"])
def test_panel_workflow_stale_running(dashboard, panel_config, tmp_path, change):
    clips(dashboard, "clip.mp4")
    events = recorder(panel_config, tmp_path, "first", "second")
    hold = tmp_path / "hold"
    hold.touch()
    original = panel_config.read_text()
    assert submit(dashboard, ids(dashboard))[0] == 202
    try:
        until(events.exists)
        panel_config.write_text(
            original.replace("second", "replacement") if change == "different" else "{"
        )
    finally:
        hold.unlink()
    with workflow._lock(panel_config.with_suffix("")):
        assert events.read_text().splitlines() == ["clip.mp4 first", "clip.mp4 second"]


def worker_at_lock(argv, ready):
    assert argv[1:] == ["-m", "wx_dlh.dashboard_workflow"]
    return [
        sys.executable,
        "-c",
        """
import runpy, sys
from pathlib import Path
from wx_dlh import workflow
lock = workflow._lock
def announce(root):
    Path(sys.argv[1]).touch()
    return lock(root)
workflow._lock = announce
runpy.run_module("wx_dlh.dashboard_workflow", run_name="__main__")
""",
        str(ready),
    ]


def test_panel_workflow_restart(settings, dashboard, panel_config, tmp_path):
    clips(dashboard, "a.mp4", "b.mp4")
    events = recorder(panel_config, tmp_path, "one")
    hold = tmp_path / "hold"
    hold.touch()
    root = panel_config.with_suffix("")
    # A separate panel process exits while its child still waits on this process's lock.
    with workflow._lock(root):
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
import os, signal, subprocess, sys
from pathlib import Path
from tests.test_server import ids, submit, Dashboard, Settings, until, worker_at_lock
from wx_dlh import server
server.port_open=lambda *args: False
ready=Path(sys.argv[1]).parent/"waiting"
popen=subprocess.Popen
subprocess.Popen=lambda argv,**kw: popen(worker_at_lock(argv,ready),**kw)
dash=Dashboard(Settings(download_dir=Path(sys.argv[1]),process_dir=Path(sys.argv[2]),
                        capture_dir=Path(sys.argv[3])))
assert submit(dash,ids(dash))[0]==202
until(ready.exists,seconds=5)
if os.name == "posix":
    try:
        os.killpg(os.getpgrp(), signal.SIGINT)
    except KeyboardInterrupt:
        pass
dash.close()
""",
                str(settings.download_dir),
                str(settings.process_dir),
                str(settings.capture_dir),
            ],
            check=True,
            start_new_session=True,
            timeout=8,
        )
        a, b = ids(dashboard)
        assert all(progress(dashboard, k)["manual"] == "pending" for k in (a, b))
        assert not events.exists()
    try:
        until(events.exists)
        with closing(Dashboard(settings)) as restarted:
            x, y = ids(restarted)
            assert progress(restarted, x)["status"] == "running"
            assert progress(restarted, y)["manual"] == "pending"
            assert submit(restarted, [y])[0] == 409
    finally:
        hold.unlink()
    assert finished(dashboard, b)["status"] == "success"
    assert finished(dashboard, a)["status"] == "success"
    assert events.read_text().splitlines() == ["a.mp4 one", "b.mp4 one"]
    (root / "active.json").write_text("{")
    assert submit(dashboard, [a], "force")[0] == 202
    assert finished(dashboard, a)["manual"] == "blocked"
    assert (root / "active.json").read_text() == "{" and len(events.read_text().splitlines()) == 2


@pytest.mark.parametrize(
    "failure,prior",
    [
        ("write", None),
        ("spawn", None),
        ("pipe", None),
        ("write", "blocked"),
        ("pipe", "blocked"),
        ("write", "failed"),
        ("full", "blocked"),
    ],
)
def test_panel_workflow_restart_failure(
    dashboard, panel_config, tmp_path, monkeypatch, failure, prior
):
    clips(dashboard, "a.mp4", "b.mp4")
    events = recorder(panel_config, tmp_path, "one")
    keys = ids(dashboard)
    root = panel_config.with_suffix("")
    if prior == "blocked":
        root.mkdir()
        active = root / "active.json"
        active.write_text("{")
        assert submit(dashboard, keys)[0] == 202
        assert all(finished(dashboard, k)["manual"] == prior for k in keys)
        active.unlink()
    elif prior == "failed":
        for key in keys:
            path = dashboard.workflows.videos[key].marker(root, "local")
            workflow._write(path, dict(batch="a" * 32, status=prior, revision=None))
    save = workflow._write
    calls = []

    def write(*args):
        calls.append("write")
        if failure == "full" and len(calls) >= 2:
            raise OSError("private")
        save(*args)
        if len(calls) == 2 and failure == "write":
            raise OSError("private")

    popen = subprocess.Popen
    workers = []

    def start(argv, **kw):
        if failure == "spawn":
            raise OSError("private")
        if failure == "pipe":
            argv = [sys.executable, "-c", "raise SystemExit(1)"]
        worker = popen(argv, **kw)
        workers.append(worker)
        if failure == "pipe":
            worker.wait(timeout=5)
        return worker

    monkeypatch.setattr(workflow, "_write", write)
    monkeypatch.setattr(subprocess, "Popen", start)
    code, body = submit(dashboard, keys)
    for worker in workers:
        worker.wait(timeout=5)
    assert code == 503 and "private" not in str(body)
    assert [progress(dashboard, k)["manual"] for k in keys] == [prior, prior]
    assert not events.exists()
    monkeypatch.setattr(workflow, "_write", save)
    monkeypatch.setattr(subprocess, "Popen", popen)
    assert submit(dashboard, keys)[0] == 202
    assert finished(dashboard, keys[-1])["status"] == "success"


@pytest.mark.parametrize("pid", [None, -1, "unknown"])
def test_panel_workflow_unknown_worker(dashboard, panel_config, monkeypatch, pid):
    monkeypatch.setattr(subprocess, "Popen", idle_worker)
    [video] = clips(dashboard, "a.mp4")
    [key] = ids(dashboard)
    root = panel_config.with_suffix("")
    path = dashboard.workflows.videos[key].marker(root, "local")
    marker = dict(batch="0" * 32, status="pending", revision=None)
    if pid is not None:
        marker["pid"] = pid
    workflow._write(path, marker)
    snapshot(dashboard, video, "success")
    assert progress(dashboard, key)["manual"] == "pending"
    assert submit(dashboard, [key], "force")[0] == 409
    assert workflow._read(path) == marker


@pytest.mark.parametrize("stage", ["startup", "waiting", "running"])
def test_panel_workflow_worker_exit(dashboard, panel_config, tmp_path, monkeypatch, stage):
    a, _ = clips(dashboard, "a.mp4", "b.mp4")
    events = recorder(panel_config, tmp_path, "one")
    root = panel_config.with_suffix("")
    snapshot(dashboard, a, "success")
    x, y = ids(dashboard)
    workers = []
    popen = subprocess.Popen

    def start(argv, **kwargs):
        if stage == "startup":
            argv = [sys.executable, "-c", "raise SystemExit(1)"]
        if stage == "waiting":
            argv = worker_at_lock(argv, tmp_path / "waiting")
        workers.append(popen(argv, **kwargs))
        return workers[-1]

    hold = tmp_path / "hold"
    if stage == "running":
        hold.touch()
    try:
        with workflow._lock(root), monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", start)
            code, _ = submit(dashboard, [x, y], "force")
            if stage == "waiting":
                until((tmp_path / "waiting").exists)
                workers[0].kill()
            assert code == 202 or (stage == "startup" and code == 503)
        if stage == "running":
            until(events.exists)
            workers[0].kill()
        if code == 202:
            until(lambda: progress(dashboard, x)["manual"] == "blocked", seconds=3)
            assert progress(dashboard, y)["manual"] == "blocked"
        if stage == "running":
            assert progress(dashboard, x)["status"] == "running"
            assert submit(dashboard, [x], "force")[0] == 202
            assert finished(dashboard, x)["manual"] == "blocked"
            assert "step may still be active" in (root / "batches/blocked.log").read_text()
            assert events.read_text().splitlines() == ["a.mp4 one"]
            return
        assert not events.exists()
        assert main(["workflow", "local", str(a)]) == 0
        assert progress(dashboard, x)["manual"] is None
    finally:
        hold.unlink(missing_ok=True)
        for worker in workers:
            worker.wait(timeout=5)
        if stage == "running":
            until((tmp_path / "done").exists)
    assert submit(dashboard, [y])[0] == 202
    assert finished(dashboard, y)["status"] == "success"
    assert events.read_text().splitlines() == ["a.mp4 one", "b.mp4 one"]


@pytest.mark.parametrize("keep", [False, True])
def test_panel_workflow_rerun(dashboard, panel_config, tmp_path, monkeypatch, keep):
    a, b = clips(dashboard, "a.mp4", "b.mp4")
    events = recorder(panel_config, tmp_path, "one", "two", "three", keep=keep)
    x, y = ids(dashboard)
    fail = tmp_path / "two"
    fail.touch()
    assert submit(dashboard, [y, x, y])[0] == 202
    assert finished(dashboard, x)["status"] == "failed"
    assert finished(dashboard, y)["status"] == "failed"
    steps = ["one", "two", "three"] if keep else ["one", "two"]
    order = [p.name + " " + s for p in (b, a) for s in steps]
    assert events.read_text().splitlines() == order
    path = panel_config.with_suffix("") / "videos" / workflow._digest(str(a)) / "state.json"

    def record():
        return json.loads(path.read_text())["pipelines"]["local"]

    first = record()
    first_log = path.parent / first["steps"][0]["log"]
    assert first_log.exists() and first["task"] is None and first["manual_ns"] > 0
    assert not (panel_config.with_suffix("") / "queue").exists()
    fail.unlink()
    assert submit(dashboard, [x])[0] == 202
    assert finished(dashboard, x)["status"] == "success"
    order += ["a.mp4 two"] + ([] if keep else ["a.mp4 three"])
    assert events.read_text().splitlines() == order
    assert record()["steps"][0] == first["steps"][0]
    assert api(dashboard, DETAIL + x)["logs"][0]["status"] == "success"
    assert main(["workflow", "local", str(a)]) == 0
    assert submit(dashboard, [x])[0] == 202
    assert finished(dashboard, x)["status"] == "success"
    assert events.read_text().splitlines() == order
    assert submit(dashboard, [x, y], "force")[0] == 202
    assert finished(dashboard, y)["status"] == "success"
    assert record()["output_dir"] != first["output_dir"]
    assert first_log.is_file() and Path(first["output_dir"], "result.txt").is_file()
    for p in [a, b]:
        order.extend(p.name + " " + step for step in ("one", "two", "three"))
    assert events.read_text().splitlines() == order
    recorder(panel_config, tmp_path, "one", auto=True)
    monkeypatch.setattr(workflow, "_wake", lambda: None)
    workflow.notify_saved(a, "title", "author", settings=dashboard.settings)
    assert workflow.drain() == 0
    x = ids(dashboard)[0]
    assert progress(dashboard, x)["status"] == "success"
    assert api(dashboard, DETAIL + x)["results"] == [dict(name="result.txt", text="title|author")]
    workflow.notify_saved(a, settings=dashboard.settings)
    x = ids(dashboard)[0]
    assert submit(dashboard, [x], "force")[0] == 202
    assert finished(dashboard, x)["status"] == "success"
    assert Path(record()["output_dir"], "result.txt").read_text() == "title|author"
    before = events.read_text()
    assert workflow.drain() == 0 and events.read_text() == before
    [receipt] = [
        json.loads(f.read_text())
        for f in path.parents[2].glob("batches/*.log")
        if "already run by hand" in f.read_text()
    ]
    assert receipt["skipped"] == 1


@contextmanager
def cli_runner(video, base):
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            """
from wx_dlh import workflow
from wx_dlh.__main__ import main
from pathlib import Path
import sys
lock=workflow._lock
def signal(root):
    Path(sys.argv[2],"contender").touch()
    return lock(root)
workflow._lock=signal
raise SystemExit(main(["workflow","local",sys.argv[1],"--force"]))
""",
            str(video),
            str(base),
        ]
    )
    try:
        until((base / "contender").exists)
        yield proc
    finally:
        (base / "hold").unlink(missing_ok=True)
        assert proc.wait(timeout=10) == 0


def test_panel_workflow_exit_during_cli(dashboard, panel_config, tmp_path, monkeypatch):
    a, _ = clips(dashboard, "a.mp4", "b.mp4")
    events = recorder(panel_config, tmp_path, "one")
    x, y = ids(dashboard)
    ready = tmp_path / "waiting"
    popen = subprocess.Popen
    workers = []

    def start(argv, **kwargs):
        workers.append(popen(worker_at_lock(argv, ready), **kwargs))
        return workers[-1]

    hold = tmp_path / "hold"
    hold.touch()
    second = tmp_path / "hold-b.mp4"
    with cli_runner(a.parent, tmp_path):
        try:
            until(events.exists)
            assert progress(dashboard, x)["status"] == "running"
            with monkeypatch.context() as patch:
                patch.setattr(subprocess, "Popen", start)
                assert submit(dashboard, [x], "force")[0] == 202
            until(ready.exists)
            hold.rename(second)
            until(lambda: progress(dashboard, y)["status"] == "running")
            assert progress(dashboard, x)["manual"] == "pending"
        finally:
            for worker in workers:
                worker.kill()
                worker.wait(timeout=5)
            second.unlink(missing_ok=True)
    record = progress(dashboard, x)
    assert record["status"] == "success" and record["manual"] == "blocked"
    assert events.read_text().splitlines() == ["a.mp4 one", "b.mp4 one"]


@pytest.mark.skipif(os.name != "posix", reason="trace flock")
def test_panel_workflow_manual_with_waiter(dashboard, panel_config, tmp_path, monkeypatch):
    from tests.test_workflow import blocking, finish, observed_workers, process, waiting

    automatic, manual, panel = clips(dashboard, "a.mp4", "b.mp4", "c.mp4")
    blocking(panel_config, tmp_path)
    root = panel_config.with_suffix("")
    keys = {row["name"]: row["video_id"] for row in api(dashboard)["downloads"]}
    key = keys[panel.name]
    events = tmp_path / "events"
    with observed_workers(tmp_path, monkeypatch) as children:
        with workflow._lock(root):
            workflow.notify_saved(automatic, settings=dashboard.settings)
            [worker] = children
            until(lambda: waiting(root, children) == {worker.pid})
            cli = process("-m", "wx_dlh", "workflow", "local", manual)
            assert submit(dashboard, [key])[0] == 202
            _, _, request = children
            until(lambda: waiting(root, children) == {worker.pid, cli.pid, request.pid})
            assert progress(dashboard, key)["manual"] == "pending"
            assert submit(dashboard, [key])[0] == 409
            assert not events.exists()
        until((tmp_path / "ready").exists)
        assert len(events.read_text().splitlines()) == 1
        (tmp_path / "release").touch()
        assert "success=1" in finish(cli)
        assert worker.wait(timeout=10) == request.wait(timeout=10) == 0
        assert all((root / f"{child.pid}.acquired").exists() for child in children)
    assert all(progress(dashboard, k)["status"] == "success" for k in keys.values())
    assert progress(dashboard, key)["manual"] is None
    assert not list(root.glob("queue/*.json"))
    lines = events.read_text().splitlines()
    order = [line.split()[0] for line in lines[::4]]
    assert sorted(order) == sorted(keys)
    assert lines == [
        f"{name} {step} {action}"
        for name in order
        for step in ("a", "b")
        for action in ("start", "end")
    ]


@pytest.mark.parametrize("first", ["panel", "cli"])
def test_panel_workflow_overlap(dashboard, panel_config, tmp_path, first):
    video, _ = clips(dashboard, "a.mp4", "b.mp4")
    events = recorder(panel_config, tmp_path, "one")
    a, b = ids(dashboard)
    assert submit(dashboard, [a])[0] == 202
    assert finished(dashboard, a)["status"] == "success"
    events.unlink()
    hold = tmp_path / "hold"
    hold.touch()
    if first == "panel":
        assert submit(dashboard, [a], "force")[0] == 202
        until(events.exists)
    with cli_runner(video, tmp_path) as proc:
        until(events.exists)
        if first == "cli":
            assert submit(dashboard, [a])[0] == 202
            waiting = progress(dashboard, a)
            assert waiting["manual"] == "pending" and waiting["status"] == "running"
        assert submit(dashboard, [b, a], "force")[0] == 409
        assert progress(dashboard, b)["manual"] is None
        assert events.read_text().splitlines() == ["a.mp4 one"] and proc.poll() is None
    assert finished(dashboard, a)["status"] == "success"
    assert events.read_text().splitlines() == ["a.mp4 one"] * (2 if first == "panel" else 1)


@pytest.mark.parametrize("broken", [False, True])
def test_panel_workflow_compat(redroid_feed, monkeypatch, broken):
    dash, log, video, pictures, _ = redroid_feed
    log.append(pictures)
    write_log(
        dash.settings.capture_dir,
        "captures-more.jsonl",
        [media_payload(2, key=BIG_KEY), media_payload(3, key="bad")],
    )
    os.utime(dash.settings.capture_dir / "captures-test.jsonl", (1, 1))
    monkeypatch.setattr("wx_dlh.server._now", lambda: "fixed")
    config = workflow._home() / "workflows.toml"
    if broken:
        config.parent.mkdir(parents=True)
        config.write_text("private invalid")
    state = api(dash)
    if broken:
        assert "private" not in state.pop("workflow_error")
    assert state == dict(
        version=__version__,
        now="fixed",
        proxy=dict(
            host="127.0.0.1",
            port=1,
            listening=False,
            command="wx-dlh proxy --host 127.0.0.1 --port 1",
        ),
        capture_dir=str(dash.settings.capture_dir),
        download_dir=str(dash.settings.download_dir),
        logs=[
            str(dash.settings.capture_dir / p)
            for p in ["captures-more.jsonl", "captures-test.jsonl"]
        ],
        media=[
            dash.media_json(row.media) | dict(capture_time=row.capture_time, liteapp=row.liteapp)
            for row in dash._media_rows()
        ],
        downloads=dash.downloads(),
        jobs=[],
    )
    assert any(item["decode_key"] == BIG_KEY for item in state["media"])
    for route in [MANUAL, "/api/download"]:
        assert post(dash, None, path=route)[0] == 403
    assert post(dash, HERE, url=media_payload(3)["url"])[0] == 400
    assert not dash.jobs()
    assert post(dash, HERE, url=media_payload(2)["url"])[0] == 202
    dash.close()
    assert api(dash)["jobs"][0]["state"] == "done"
    assert not config.with_suffix("").exists()
    path = "/files/" + video["name"]
    assert offline_get(dash, path)[::2] == (200, MP4_HEAD)
    assert offline_get(dash, path, {"range": "bytes=4-7"})[::2] == (206, b"ftyp")
    assert offline_get(dash, path, {"range": "bytes=99-"})[0] == 416
    assert offline_get(dash, "/pictures/" + pictures["sha256"] + "/1")[2] == b"png1"
    config.parent.mkdir(exist_ok=True, parents=True)
    config.write_text(LOCAL)
    assert len(ids(dash)) == 2


@pytest.mark.parametrize("location", ["base", "home", "relative"])
def test_panel_workflow_compat_missing(dashboard, monkeypatch, tmp_path, location):
    clips(dashboard, "clip.mp4")
    monkeypatch.setattr("wx_dlh.server._now", lambda: "fixed")
    original = api(dashboard)
    home = workflow._home()
    if location == "relative":
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("XDG_CONFIG_HOME", "config")
    else:
        target = tmp_path / "target"
        target.mkdir()
        link = home.parent if location == "base" else home
        link.parent.mkdir(exist_ok=True)
        link.symlink_to(target, target_is_directory=True)
    assert api(dashboard) == original
    assert not (home / "workflows").exists()
    home.mkdir(parents=True, exist_ok=True)
    (home / "workflows.toml").write_text(LOCAL)
    assert "workflow_error" in api(dashboard)


def test_panel_workflow_readme():
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    section = readme.split("### 面板（浏览器里挑）")[1].split("\n##")[0]
    assert "compose.yaml" in section and "挂载配置目录" in section and "自定义步骤" in section
    assert "/data/.config/wx-dlh" in section and "可写" in section
    assert "wx_dlh.dashboard_workflow" in section and "workflows/panel/" in section
    assert "WX_DLH_PROCESS_DIR" in section and "workflows/batches/blocked.log" in section


def test_panel_workflow_text_dom(dashboard, panel_config):
    clips(dashboard, "a.mp4", "b.mp4")
    script = r"""
const fs=require("fs"), assert=require("assert");
const state=JSON.parse(fs.readFileSync(0,"utf8"));
const poison='<img src="https://invalid" onerror="boom()"> **text**';
class Element {
  constructor(tag){ this.tag=tag; }
  children=[]; style={}; textContent="";
  get firstChild(){return this.children[0];}
  removeChild(n){this.children.splice(this.children.indexOf(n),1);}
  appendChild(n){this.children.push(n);return n;}
  append(...nodes){this.children.push(...nodes);}
  addEventListener(event,f){this[event]=f;}
  set innerHTML(x){throw Error("unsafe HTML");}
}
const nodes={}, get=id=>nodes[id]??=new Element(id);
const walk=n=>[n,...(n.children||[]).flatMap(walk)];
const by=tag=>Object.values(nodes).flatMap(walk).filter(n=>n.tag===tag);
const text=()=>Object.values(nodes).flatMap(walk).map(n=>n.textContent).join(" ");
const button=t=>by("button").find(n=>n.textContent.includes(t));
state.downloads[0].title=poison;
const keys=state.downloads.map(f=>f.video_id);
let revision="a", hold=false, posts=0, release, detail, details=0, reads=0;
let manual, status="failed", empty=false, offline=false;
const response=data=>({ok:true,json:async()=>data});
const page={
  document:{getElementById:get, createElement:t=>new Element(t)},
  setTimeout(){},clearTimeout(){},
  async fetch(url,opts){
    if(url==="/api/state")return response(state);
    if(url.startsWith("/api/workflow/state?ids=")){
      reads++;
      if(offline)return {ok:false};
      const ids=url.split("=")[1].split(",");
      assert(ids.length<=50);
      const steps=["pending","running","success","failed","skipped","interrupted"].map(
        status=>({status,name:poison,reason:poison}));
      return response(Object.fromEntries(ids.map(id=>[id,{
        local:{revision,status,manual,steps},
        other:{status:id===keys[0]?"new":"unavailable",steps:[]}
      }])));
    }
    if(url.startsWith("/api/workflow/detail?")){
      details++;
      const result=response({revision,logs:[{reason:poison},null,
        {status:"pending",started_at:null,finished_at:null,reason:null,exit_code:null}],
        results:empty?[]:[{name:poison,text:poison+"RESULT"}]});
      if(hold)await new Promise(r=>detail=r);
      return result;
    }
    assert.equal(url,"/api/workflow");
    posts++;
    assert.deepStrictEqual(JSON.parse(opts.body),{pipeline:"local",mode:"resume",videos:[keys[0]]});
    if(posts===2)return response({accepted:true});
    await new Promise(r=>release=r);
    return {ok:false,status:409,json:async()=>({error:"刷新重选"})};
  }
};
const tick=()=>new Promise(r=>setImmediate(r));
(async()=>{
  const names=state.pipelines;
  delete state.pipelines;
  require("vm").runInNewContext(fs.readFileSync(process.argv[1],"utf8"),page);
  await tick();
  assert.equal(reads,0);
  assert(!button("续跑"));
  state.workflow_error="流水线配置不可用，请检查 workflows.toml";
  await page.poll();
  assert(!get("workflow-config").hidden);
  assert.equal(get("workflow-config").textContent,state.workflow_error);
  assert(get("workflow-tools").hidden && !by("input").length && reads===0);
  delete state.workflow_error;
  state.pipelines=names;
  await page.poll();
  assert(get("workflow-config").hidden && !get("workflow-tools").hidden);
  assert.equal(details,0);
  for(const s of ["等待","运行中","成功","失败","跳过","中断","未运行","状态不可用",poison])
    assert(text().includes(s),s);
  for(const [value,message] of [["pending","面板请求等待中"],["running","面板请求运行中"],
      ["failed","面板请求失败"],["blocked","面板请求受阻"]]){
    manual=value;
    status="success";
    await page.poll();
    const heading=by("div").find(n=>n.children.some(c=>c.textContent==="local"&&c.tag==="strong"));
    assert(heading.children.some(c=>c.textContent.startsWith(message)),message);
    assert(heading.children.some(c=>c.textContent==="已记录进度：成功"));
    if(value==="blocked")assert(text().includes("blocked.log"));
  }
  manual="pending";
  for(const [value,label] of [["running","运行中"],["failed","失败"]]){
    status=value;
    await page.poll();
    assert(text().includes("面板请求等待中 已记录进度："+label));
  }
  manual=undefined;
  status="failed";
  await page.poll();
  const check=by("input")[0];
  check.checked=true;check.change();
  await page.poll();
  assert(by("input")[0].checked);
  const run=button("续跑");
  run.click();run.click();
  assert(run.disabled && button("全部重跑").disabled && posts===1);
  release();await tick();await page.poll();
  assert(text().includes("刷新重选"));
  await button("详情").click();await tick();
  assert(text().includes(poison+"RESULT") && text().includes("日志不可用"));
  assert(text().includes("开始 — · 结束 — · 原因 — · 退出码 —"));
  state.downloads[1].title="changed";
  for(const failed of [true,false]){
    offline=failed;
    await page.poll();
    assert.equal(get("workflow-read").hidden,!failed);
    assert(text().includes("changed") && by("input")[0].checked);
    assert(button("收起") && text().includes(poison+"RESULT") && details===1);
  }
  offline=true;
  button("清空选择").click();await tick();
  assert(!get("workflow-read").hidden && !by("input")[0].checked);
  assert(text().includes(poison+" · 失败") && button("收起") && text().includes(poison+"RESULT"));
  const again=by("input")[0];
  again.checked=true;again.change();
  await button("续跑").click();
  assert(text().includes("已受理 1 个视频"));
  await page.poll();
  assert(!get("workflow-read").hidden && !by("input")[0].checked);
  assert(button("收起") && text().includes(poison+"RESULT") && details===1);
  assert(text().includes(poison+" · 失败"));
  offline=false;
  assert.equal(by("img").length+by("script").length,0);
  button("收起").click();
  empty=true;
  await button("详情").click();await tick();
  assert(text().includes("无可用结果"));
  button("收起").click();
  empty=false;
  hold=true;
  button("详情").click();await tick();
  revision="b";await page.poll();
  detail();await tick();
  assert(!text().includes("RESULT"));
  assert(button("收起") && button("刷新详情"));
  state.downloads[0].video_id="c".repeat(32);
  await page.poll();
  assert(!by("input")[0].checked);
  const originalFetch=page.fetch;
  let late;
  page.fetch=url=>new Promise(resolve=>late=resolve);
  const obsolete=page.poll();
  page.fetch=originalFetch;
  await page.poll();
  late(response({...state,pipelines:null,downloads:[]}));
  await obsolete;
  assert.equal(by("input").length,2);
  for(let i=2;i<2000;i++)state.downloads.push({...state.downloads[1],
    video_id:i.toString(16).padStart(32,"0"),name:"file-"+i});
  await page.poll();
  for(let i=1;i<40;i++){button("下一页").click();await tick();}
  assert.equal(by("input").length,50);
  assert(text().includes("file-1999") && button("下一页").disabled);
  const finalIds=state.downloads.slice(-2).reverse().map(f=>f.video_id);
  for(const box of by("input").slice(-2).reverse()){box.checked=true;box.change();}
  by("select")[0].value="other";
  await page.poll();
  let posted;
  page.fetch=async(url,options)=>{
    assert.equal(url,"/api/workflow");
    posted=JSON.parse(options.body);
    return response({accepted:true});
  };
  await button("全部重跑").click();
  assert.deepStrictEqual(posted,{mode:"force",pipeline:"other",videos:finalIds});
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    subprocess.run(
        ["node", "-e", script, str(asset_source("dashboard.js"))],
        input=json.dumps(api(dashboard)),
        text=True,
        check=True,
        timeout=15,
    )


@pytest.fixture
def inline_worker(monkeypatch):
    @contextmanager
    def pipe():
        stream = io.BytesIO()
        yield stream
        dashboard_workflow._run_batch(json.loads(stream.getvalue()))

    def launch(argv, **kwargs):
        # Exercise the child entry point in-process so no real media tools can be launched.
        assert argv[1:] == ["-m", "wx_dlh.dashboard_workflow"]
        return SimpleNamespace(pid=os.getpid(), stdin=pipe(), wait=lambda: None)

    monkeypatch.setattr(subprocess, "Popen", launch)


def test_panel_workflow_cleanup_stops_batch(
    dashboard, panel_config, tmp_path, monkeypatch, inline_worker
):
    clips(dashboard, "a.mp4", "b.mp4", "c.mp4")
    recorder(panel_config, tmp_path, "one")
    keys = ids(dashboard)
    calls = []

    def step(argv, *args, **kwargs):
        calls.append(Path(argv[2]).name)
        if calls[-1] == "b.mp4":
            raise workflow.summary_cli.CleanupError
        return 0

    monkeypatch.setattr(workflow.summary_cli, "run_step", step)
    assert submit(dashboard, keys)[0] == 202
    assert calls == ["a.mp4", "b.mp4"]
    assert progress(dashboard, keys[0])["status"] == "success"
    assert progress(dashboard, keys[1])["manual"] == "blocked"
    assert progress(dashboard, keys[2]) == dict(status="new", steps=[], manual="blocked")


def test_panel_workflow_rerun_missing_artifact(dashboard, panel_config, monkeypatch, inline_worker):
    [video] = clips(dashboard, "video.mp4")
    [key] = ids(dashboard)
    calls = []

    def shots(argv, *args, **kwargs):
        assert argv[3] == "shots"
        out = Path(argv[-1]) / video.stem
        calls.append(out)
        (out / "frame.jpg").touch()
        workflow._write(out / "shots.json", dict(shots=[dict(file="frame.jpg")]))
        return 0

    monkeypatch.setattr(workflow.summary_cli, "run_step", shots)
    assert submit(dashboard, [key])[0] == 202
    [folder] = calls
    assert submit(dashboard, [key])[0] == 202 and calls == [folder]
    (folder / "frame.jpg").unlink()
    assert submit(dashboard, [key])[0] == 202 and calls == [folder, folder]
    assert (folder / "frame.jpg").is_file()


def test_panel_workflow_rerun_interrupted(dashboard, panel_config, tmp_path):
    [video] = clips(dashboard, "one.mp4")
    events = recorder(panel_config, tmp_path, "one", "two")
    [key] = ids(dashboard)
    assert main(["workflow", "local", str(video)]) == 0
    assert progress(dashboard, key)["status"] == "success"
    root = panel_config.with_suffix("")
    [path] = root.glob("videos/*/state.json")
    data = json.loads(path.read_text())
    pipe = data["pipelines"]["local"]
    pipe["status"] = "interrupted"
    pipe["steps"][1].update(status="interrupted", reason="runner exited", exit_code=None)
    workflow._write(path, data)
    assert submit(dashboard, [key])[0] == 202
    assert finished(dashboard, key)["status"] == "success"
    assert events.read_text().splitlines() == ["one.mp4 one", "one.mp4 two", "one.mp4 two"]
    path.write_text("{")
    assert submit(dashboard, [key], "force")[0] == 202
    assert finished(dashboard, key)["manual"] == "blocked"
    assert path.read_text() == "{" and len(events.read_text().splitlines()) == 3


def test_panel_workflow_overlap_simultaneous(dashboard, panel_config, tmp_path):
    [video] = clips(dashboard, "one.mp4")
    events = recorder(panel_config, tmp_path, "one")
    [key] = ids(dashboard)
    assert main(["workflow", "local", str(video)]) == 0
    barrier = threading.Barrier(2)
    results = []

    def click():
        barrier.wait(timeout=5)
        results.append(submit(dashboard, [key], "force")[0])

    with workflow._lock(panel_config.with_suffix("")):
        tabs = [threading.Thread(target=click) for _ in range(2)]
        for tab in tabs:
            tab.start()
        for tab in tabs:
            tab.join(timeout=5)
        assert sorted(results) == [202, 409]
        assert progress(dashboard, key)["status"] == "success"
        assert progress(dashboard, key)["manual"] == "pending"
    assert finished(dashboard, key)["status"] == "success"
    assert events.read_text().splitlines() == ["one.mp4 one"] * 2


@pytest.mark.parametrize("change", ["missing", "invalid", "removed", "different"])
def test_panel_workflow_stale_click(dashboard, panel_config, change):
    clips(dashboard, "one.mp4")
    [key] = ids(dashboard)
    if change == "missing":
        panel_config.unlink()
    elif change == "invalid":
        panel_config.write_text("broken")
    elif change == "removed":
        panel_config.write_text(OTHER)
    else:
        panel_config.write_text(LOCAL.replace('name="one"', 'name="other"') + OTHER)
    for path in (PROGRESS + key, DETAIL + key):
        assert offline_get(dashboard, path)[0] == 409
    assert submit(dashboard, [key])[0] == 409
    panel_config.write_text(LOCAL + OTHER)
    assert ids(dashboard) != [key]
    assert not panel_config.with_suffix("").exists()


def test_panel_workflow_stale_link_in_batch(dashboard, panel_config, tmp_path):
    first, _ = clips(dashboard, "a.mp4", "b.mp4")
    events = recorder(panel_config, tmp_path, "one")
    a, b = ids(dashboard)
    with workflow._lock(panel_config.with_suffix("")):
        assert submit(dashboard, [a, b])[0] == 202
        moved = first.rename(tmp_path / "original.mp4")
        first.symlink_to(moved)
    assert finished(dashboard, b)["status"] == "success"
    assert events.read_text().splitlines() == ["b.mp4 one"]
    first.unlink()
    moved.rename(first)
    assert progress(dashboard, a)["manual"] == "failed"


def test_panel_workflow_results_relative_root(settings, panel_config, tmp_path, monkeypatch):
    settings.download_dir.mkdir()
    monkeypatch.chdir(settings.download_dir)
    settings = Settings(
        download_dir=Path("."), process_dir=Path("../results"), capture_dir=settings.capture_dir
    )
    recorder(panel_config, tmp_path, "one")
    with closing(Dashboard(settings)) as dash:
        clips(dash, "one.mp4")
        [key] = ids(dash)
        assert submit(dash, [key])[0] == 202
        assert finished(dash, key)["status"] == "success"
        assert api(dash, DETAIL + key)["results"] == [{"name": "result.txt", "text": "|"}]


def test_panel_workflow_block_linked_storage(dashboard, panel_config, tmp_path):
    clips(dashboard, "one.mp4")
    events = recorder(panel_config, tmp_path, "one")
    [key] = ids(dashboard)
    root = panel_config.with_suffix("")
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "panel").symlink_to(outside, target_is_directory=True)
    assert submit(dashboard, [key])[0] == 503
    assert progress(dashboard, key)["manual"] == "blocked"
    assert not events.exists() and not list(outside.iterdir())
    (root / "panel").unlink()
    (root / "videos").symlink_to(outside, target_is_directory=True)
    assert submit(dashboard, [key])[0] == 202
    assert finished(dashboard, key)["manual"] == "blocked"
    assert not events.exists() and not list(outside.iterdir())


@pytest.mark.parametrize("problem", ["state", "log", "output", "round"])
def test_panel_workflow_damaged_video(dashboard, panel_config, tmp_path, problem):
    _, b, _ = clips(dashboard, "a.mp4", "b.mp4", "c.mp4")
    events = recorder(panel_config, tmp_path, "one")
    state, data = snapshot(dashboard, b, "success")
    pipe = data["pipelines"]["local"]
    if problem == "state":
        state.write_text("{")
        expected = str(state)
    elif problem == "round":
        pipe["output_dir"] = str(Path(pipe["output_dir"]).parents[1] / "invalid" / b.stem)
        workflow._write(state, data)
        expected = repr(pipe["output_dir"])
    else:
        path = (
            state.parent / pipe["steps"][0]["log"] if problem == "log" else Path(pipe["output_dir"])
        )
        path.parent.mkdir(parents=True)
        path.symlink_to(tmp_path / "outside", target_is_directory=problem == "output")
        expected = repr(str(path))
    original = state.read_bytes()
    x, y, z = ids(dashboard)
    assert submit(dashboard, [x, y, z])[0] == 202
    assert finished(dashboard, z)["status"] == "success"
    assert events.read_text().splitlines() == ["a.mp4 one", "c.mp4 one"]
    assert progress(dashboard, y)["manual"] == "blocked"
    assert state.read_bytes() == original and not (tmp_path / "outside").exists()
    reason = workflow._read(panel_config.with_suffix("") / "batches/blocked.log")["reason"]
    assert b.name in reason and expected in reason
    assert reason not in str(progress(dashboard, y))


def test_panel_workflow_batch_reasons(dashboard, panel_config, tmp_path):
    a, b, _ = clips(dashboard, "a.mp4", "b.mp4", "c.mp4")
    events = recorder(panel_config, tmp_path, "one")
    state, _ = snapshot(dashboard, a, "success")
    state.write_text("{")
    link = dashboard.settings.process_dir / workflow._digest(str(b))
    link.parent.mkdir()
    link.symlink_to(tmp_path / "outside", target_is_directory=True)
    x, y, z = ids(dashboard)
    assert submit(dashboard, [x, y, z])[0] == 202
    assert finished(dashboard, z)["status"] == "success"
    assert events.read_text().splitlines() == ["c.mp4 one"]
    assert all(progress(dashboard, key)["manual"] == "blocked" for key in (x, y))
    log = panel_config.with_suffix("") / "batches/blocked.log"
    first, second = workflow._read(log)["reason"].splitlines()
    assert a.name in first and str(state) in first and "invalid" in first
    assert b.name in second and repr(str(link)) in second and "linked output" in second
    assert submit(dashboard, [y])[0] == 202
    assert finished(dashboard, y)["manual"] == "blocked"
    assert workflow._read(log) == dict(reason=second)


@pytest.mark.skipif(os.name != "posix", reason="Undecodable filename")
@pytest.mark.parametrize("linked", [True, False])
def test_panel_workflow_bad_output_name(dashboard, panel_config, tmp_path, inline_worker, linked):
    clips(dashboard, "a.mp4")
    output = tmp_path / "bad-\udcff"
    if linked:
        output.symlink_to(tmp_path / "outside", target_is_directory=True)
    dashboard.workflows.settings = replace(dashboard.settings, process_dir=output)
    [key] = ids(dashboard)
    assert submit(dashboard, [key])[0] == 202
    assert progress(dashboard, key)["manual"] == "blocked"
    reason = workflow._read(panel_config.with_suffix("") / "batches/blocked.log")["reason"]
    assert "a.mp4" in reason and repr(str(output)) in reason


@pytest.mark.parametrize("problem", ["linked", "active", "unwritable", "marker"])
def test_panel_workflow_block_reason(
    dashboard, panel_config, tmp_path, monkeypatch, inline_worker, problem
):
    a, _ = clips(dashboard, "a.mp4", "b.mp4")
    events = recorder(panel_config, tmp_path, "one")
    root = panel_config.with_suffix("")
    output = dashboard.settings.process_dir
    if problem == "linked":
        output.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
        expected = "linked output directory"
    elif problem == "active":
        root.mkdir()
        (root / "active.json").write_text("{")
        expected = repr(str(root / "active.json"))
    elif problem == "marker":
        state, _ = snapshot(dashboard, a, "success")
        state.write_text("{")
        write = workflow._write

        def fail_once(path, data):
            if data.get("status") == "blocked":
                monkeypatch.setattr(workflow, "_write", write)
                raise PermissionError(13, "private", str(path))
            write(path, data)

        monkeypatch.setattr(workflow, "_write", fail_once)
        expected = str(state)
    else:
        mkdir = Path.mkdir

        def reject(path, *args, **kwargs):
            if path.is_relative_to(output / workflow._digest(str(a))):
                raise PermissionError(13, "private", str(path))
            mkdir(path, *args, **kwargs)

        monkeypatch.setattr(Path, "mkdir", reject)
        expected = os.strerror(13)
    keys = ids(dashboard)
    code, body = submit(dashboard, keys)
    assert code == 202 and not events.exists()
    assert all(progress(dashboard, key)["manual"] == "blocked" for key in keys)
    reason = workflow._read(root / "batches/blocked.log")["reason"]
    assert expected in reason and reason not in str(body)
    assert reason.count("a.mp4") == reason.count("b.mp4") == 1
    for query in [PROGRESS + ",".join(keys), DETAIL + keys[0]]:
        response = offline_get(dashboard, query)[2]
        assert expected.encode() not in response and str(tmp_path).encode() not in response


@pytest.mark.parametrize("directory", [True, False])
def test_panel_workflow_block_linked_log(dashboard, panel_config, tmp_path, directory):
    clips(dashboard, "a.mp4")
    events = recorder(panel_config, tmp_path, "one")
    root = panel_config.with_suffix("")
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "blocked.log"
    target.write_text("original")
    link = root / "batches"
    if not directory:
        link /= "blocked.log"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside if directory else target, target_is_directory=directory)
    [key] = ids(dashboard)
    assert submit(dashboard, [key])[0] == 202
    assert finished(dashboard, key)["manual"] == "blocked"
    assert link.is_symlink() and target.read_text() == "original" and not events.exists()
