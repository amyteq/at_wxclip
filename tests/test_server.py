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
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from wx_dlh import downloader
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
            headers={"content-type": "application/json"},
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
