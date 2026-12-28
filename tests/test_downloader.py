"""The downloader, with socket-free routing checks and real loopback servers.

A stubbed `urlopen` would not catch the parts that actually go wrong - byte ranges, a
server that ignores one, a body that stops early - so the resume tests use a small
handler that speaks 206 the way a CDN does. Faked responses are kept for the failures
that are awkward to provoke for real.
"""

import http.client
import http.server
import io
import os
import socketserver
import threading
import urllib.error
import urllib.request
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from wx_dlh import downloader, pipeline
from wx_dlh.__main__ import main
from wx_dlh.capture import CaptureLog, Event, Media
from wx_dlh.config import Settings
from wx_dlh.downloader import (
    DownloadError,
    Progress,
    download,
    human_size,
    parse_size,
    suggest_filename,
)
from wx_dlh.keystream import HEAD_BYTES, keystream
from wx_dlh.pipeline import CaptureRunner
from wx_dlh.server import JOB_DONE, Dashboard

KEY = "1234567890"
MP4_HEAD = b"\x00\x00\x00\x20ftypisom"


def plaintext(size: int) -> bytes:
    return (MP4_HEAD + bytes(range(256)) * (size // 256 + 1))[:size]


def ciphertext(plain: bytes, key: str = KEY) -> bytes:
    stream = keystream(key)
    return bytes(b ^ (stream[i] if i < HEAD_BYTES else 0) for i, b in enumerate(plain))


PLAIN = plaintext(HEAD_BYTES + 2500)
CIPHER = ciphertext(PLAIN)


class _Handler(http.server.BaseHTTPRequestHandler):
    body = CIPHER
    honour_range = True
    truncate_to: int | None = None

    def log_message(self, *args):  # keep pytest output clean
        pass

    def do_GET(self):
        header = self.headers.get("Range")
        start = 0
        if header and self.honour_range:
            start = int(header.partition("=")[2].partition("-")[0])
            if start >= len(self.body):
                self.send_error(416)
                return
        chunk = self.body[start:]
        self.send_response(206 if (header and self.honour_range) else 200)
        if header and self.honour_range:
            self.send_header(
                "Content-Range", f"bytes {start}-{len(self.body) - 1}/{len(self.body)}"
            )
        self.send_header("Content-Length", str(len(chunk)))
        self.end_headers()
        self.wfile.write(chunk[: self.truncate_to] if self.truncate_to else chunk)


@pytest.fixture
def server(monkeypatch):
    """A localhost CDN stand-in. `server.handler` tweaks how it behaves."""
    monkeypatch.delenv("WX_DLH_OUTBOUND_PROXY", raising=False)
    handler = type("Handler", (_Handler,), {})
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield SimpleNamespace(
        url=f"http://127.0.0.1:{httpd.server_address[1]}/251/stodownload?token=x",
        handler=handler,
    )
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


def test_downloads_and_decrypts_in_one_pass(tmp_path, server):
    result = download(server.url, tmp_path / "clip.mp4", decode_key=KEY, expected_size=len(CIPHER))
    assert result.path.read_bytes() == PLAIN
    assert result.size == len(CIPHER)
    assert result.decrypted == HEAD_BYTES
    assert result.looks_like_mp4
    assert result.size_matches is True
    assert not list(tmp_path.glob("*.part"))


def test_without_a_key_the_bytes_are_left_as_served(tmp_path, server):
    result = download(server.url, tmp_path / "raw.bin")
    assert result.path.read_bytes() == CIPHER
    assert result.decrypted == 0
    assert not result.looks_like_mp4


@pytest.mark.parametrize("already", [1, 4096, HEAD_BYTES - 1, HEAD_BYTES, HEAD_BYTES + 100])
def test_resumes_from_a_part_file_at_any_offset(tmp_path, server, already):
    """The .part file holds decrypted bytes, so the keystream has to resume at `already`,
    not at zero - the bug this test exists for produces a file that plays as noise."""
    part = tmp_path / "clip.mp4.part"
    part.write_bytes(PLAIN[:already])
    result = download(server.url, tmp_path / "clip.mp4", decode_key=KEY)
    assert result.path.read_bytes() == PLAIN
    assert result.resumed_from == already


def test_no_resume_starts_over(tmp_path, server):
    (tmp_path / "clip.mp4.part").write_bytes(b"stale rubbish")
    result = download(server.url, tmp_path / "clip.mp4", decode_key=KEY, resume=False)
    assert result.resumed_from == 0
    assert result.path.read_bytes() == PLAIN


def test_a_server_that_ignores_the_range_makes_us_start_over(tmp_path, server):
    """Answering 200 to a Range request means the body starts at zero; appending it to
    the .part file would silently produce a file that is too long and unplayable."""
    server.handler.honour_range = False
    (tmp_path / "clip.mp4.part").write_bytes(PLAIN[:5000])
    result = download(server.url, tmp_path / "clip.mp4", decode_key=KEY)
    assert result.resumed_from == 0
    assert result.path.read_bytes() == PLAIN


def test_a_complete_part_file_is_accepted_when_the_server_says_416(tmp_path, server):
    part = tmp_path / "clip.mp4.part"
    part.write_bytes(PLAIN)
    result = download(server.url, tmp_path / "clip.mp4", decode_key=KEY, expected_size=len(CIPHER))
    assert result.path.read_bytes() == PLAIN
    assert not part.exists()


def test_a_part_file_longer_than_the_resource_is_reported_not_guessed(tmp_path, server):
    (tmp_path / "clip.mp4.part").write_bytes(PLAIN + b"extra")
    with pytest.raises(DownloadError, match="resume"):
        download(server.url, tmp_path / "clip.mp4", decode_key=KEY)


def test_a_body_that_stops_early_fails_and_keeps_the_part_file(tmp_path, server):
    server.handler.truncate_to = 40_000
    with pytest.raises(DownloadError, match="ended at"):
        download(server.url, tmp_path / "clip.mp4", decode_key=KEY)
    assert (tmp_path / "clip.mp4.part").stat().st_size == 40_000
    assert not (tmp_path / "clip.mp4").exists()


def test_an_existing_file_is_not_clobbered_unless_asked(tmp_path, server):
    dest = tmp_path / "clip.mp4"
    dest.write_bytes(b"mine")
    with pytest.raises(DownloadError, match="already exists"):
        download(server.url, dest, decode_key=KEY)
    result = download(server.url, dest, decode_key=KEY, overwrite=True)
    assert result.path.read_bytes() == PLAIN


def test_a_size_that_disagrees_with_the_capture_is_flagged_not_hidden(tmp_path, server):
    result = download(server.url, tmp_path / "clip.mp4", decode_key=KEY, expected_size=999)
    assert result.size_matches is False
    assert "file_size said 999" in result.summary()


def test_progress_reaches_the_end(tmp_path, server):
    seen: list[Progress] = []
    download(
        server.url,
        tmp_path / "clip.mp4",
        decode_key=KEY,
        on_progress=seen.append,
        progress_interval=0,
    )
    assert seen and seen[-1].downloaded == len(CIPHER)
    assert seen[-1].fraction == 1.0
    assert "100.0%" in seen[-1].line()


class FakeResponse:
    """Enough of a response for urllib's status check and the download loop."""

    def __init__(self, body: bytes, status: int = 200, headers: dict | None = None) -> None:
        self.status = self.code = status
        self.msg = "OK"
        self.headers = headers if headers is not None else {"content-length": str(len(body))}
        self._body = body

    def info(self):
        return self.headers

    def read(self, size: int) -> bytes:
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# Use the same cases at the transport boundary and on real loopback connections.
ROUTES = pytest.mark.parametrize(
    ("scheme", "source", "outbound"),
    [
        (scheme, source, outbound)
        for scheme in ("http", "https")
        for source in (
            f"{scheme}_proxy",
            f"{scheme.upper()}_PROXY",
            "all_proxy",
            "ALL_PROXY",
            "system",
        )
        for outbound in ("unset", "empty")
    ]
    + [("http", "conflict", "explicit"), ("https", "conflict", "explicit")],
)


@pytest.fixture
def proxy_env(monkeypatch):
    """Keep the host's proxy settings, localhost exemptions and cached opener out."""
    for name in list(os.environ):
        if name.lower().endswith("_proxy") or name == "REQUEST_METHOD":
            monkeypatch.delenv(name)
    monkeypatch.setattr(urllib.request, "_opener", None)
    monkeypatch.setattr(urllib.request, "getproxies", urllib.request.getproxies_environment)
    monkeypatch.setattr(urllib.request, "proxy_bypass", urllib.request.proxy_bypass_environment)

    def configure(
        source, outbound, ambient="ambient.invalid:3128", selected="outbound.invalid:8080"
    ):
        proxy = f"http://{ambient}"
        if source == "system":
            monkeypatch.setattr(
                urllib.request, "getproxies", lambda: {"http": proxy, "https": proxy}
            )
        elif source == "conflict":
            for name in ("http_proxy", "https_proxy", "all_proxy"):
                monkeypatch.setenv(name, proxy)
                monkeypatch.setenv(name.upper(), proxy)
        else:
            monkeypatch.setenv(source, proxy)
        if outbound == "explicit":
            monkeypatch.setenv("WX_DLH_OUTBOUND_PROXY", f"http://{selected}")
        elif outbound == "empty":
            monkeypatch.setenv("WX_DLH_OUTBOUND_PROXY", "")

    return configure


@pytest.fixture
def transport(monkeypatch):
    """Record every first hop after ProxyHandler, before DNS or a socket."""
    attempts = []

    def do_open(handler, http_class, req, **kwargs):
        byte_range = req.get_header("Range")
        attempts.append((req.host, byte_range))
        if byte_range == PROBE_RANGE:
            return range_response(CIPHER)
        if byte_range == "bytes=5000-":
            return tail_response(CIPHER, 5000)
        return FakeResponse(CIPHER)

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", do_open)
    return attempts


@ROUTES
def test_download_first_hop(tmp_path, proxy_env, transport, scheme, source, outbound):
    proxy_env(source, outbound)
    result = download(f"{scheme}://cdn.invalid/x", tmp_path / "raw.bin")
    expected = "outbound.invalid:8080" if outbound == "explicit" else "cdn.invalid"
    assert transport == [(expected, None)]
    assert result.path.read_bytes() == CIPHER


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("name", ["NO_PROXY", "no_proxy"])
def test_explicit_proxy_respects_no_proxy(
    tmp_path, monkeypatch, proxy_env, transport, scheme, name
):
    proxy_env("conflict", "explicit")
    monkeypatch.setenv(name, "cdn.invalid")
    download(f"{scheme}://cdn.invalid/x", tmp_path / "raw.bin")
    assert transport == [("cdn.invalid", None)]


def test_proxy_choice_is_local_to_each_download(tmp_path, monkeypatch, proxy_env, transport):
    proxy_env("conflict", "explicit")
    url = "https://cdn.invalid/x"
    download(url, tmp_path / "proxied.bin")
    monkeypatch.delenv("WX_DLH_OUTBOUND_PROXY")
    download(url, tmp_path / "direct.bin")
    # An injected stock opener should still see the original ambient proxy.
    download(url, tmp_path / "injected.bin", urlopen=urllib.request.urlopen)
    assert transport == [
        ("outbound.invalid:8080", None),
        ("cdn.invalid", None),
        ("ambient.invalid:3128", None),
    ]


@pytest.mark.parametrize("proxy", ["http://127.0.0.1:31x8", "http:/127.0.0.1:3128"])
def test_malformed_proxy_names_the_variable(tmp_path, monkeypatch, proxy_env, capsys, proxy):
    monkeypatch.setenv("WX_DLH_OUTBOUND_PROXY", proxy)
    monkeypatch.setattr("socket.create_connection", lambda *a, **kw: pytest.fail("unexpected dial"))
    args = ["download", "https://cdn.invalid/x", "--no-decrypt", "--out", str(tmp_path / "raw")]
    assert main(args) == 1
    error = capsys.readouterr().err
    assert "WX_DLH_OUTBOUND_PROXY" in error
    assert "Traceback" not in error
    assert proxy not in error


@pytest.mark.parametrize("outbound", ["unset", "explicit"])
def test_malformed_media_port_is_not_a_proxy_error(tmp_path, proxy_env, outbound):
    proxy_env("conflict", outbound)
    with pytest.raises(http.client.InvalidURL):
        download("https://cdn.invalid:bad/x", tmp_path / "raw")


def test_no_proxy_bypasses_a_malformed_proxy_port(tmp_path, monkeypatch, proxy_env, transport):
    proxy_env("conflict", "explicit", selected="outbound.invalid:31x8")
    monkeypatch.setenv("NO_PROXY", "cdn.invalid")
    download("https://cdn.invalid/x", tmp_path / "raw")
    assert transport == [("cdn.invalid", None)]


@pytest.mark.parametrize("caller", ["download", "capture", "dashboard"])
@pytest.mark.parametrize("outbound", ["unset", "explicit"])
def test_download_callers_share_routing_and_resume(
    tmp_path, proxy_env, transport, caller, outbound
):
    proxy_env("conflict", outbound)
    media = Media(url="https://cdn.invalid/x", decode_key=KEY, file_size=len(CIPHER))
    event = Event(kind="capture", media=(media,))
    dest = tmp_path / suggest_filename(media.url)
    dest.with_suffix(".mp4.part").write_bytes(PLAIN[:5000])

    if caller == "download":
        assert main(["download", media.url, "--key", KEY, "--out", str(dest)]) == 0
    elif caller == "capture":
        with closing(CaptureRunner(tmp_path)) as runner:
            runner.on_event(event)
        assert not runner.failures
    else:
        settings = Settings(capture_dir=tmp_path / "captures", download_dir=tmp_path)
        CaptureLog(settings.capture_dir).append_event(event)
        with closing(Dashboard(settings)) as panel:
            job = panel.start_download(media.url)
        assert job.state == JOB_DONE, job.error

    expected = "outbound.invalid:8080" if outbound == "explicit" else "cdn.invalid"
    assert transport == [(expected, PROBE_RANGE), (expected, "bytes=5000-")]
    assert dest.read_bytes() == PLAIN


class _RouteHandler(_Handler):
    """Record every accept. Answer HTTP locally and stop HTTPS at the first hop."""

    timeout = 5
    body = b"clip"

    def handle(self):
        self.server.requests.append("accepted")
        if self.rfile.peek(1).startswith(b"\x16"):  # TLS handshake record
            self.server.requests[-1] = "TLS"
            return
        super().handle()

    def do_GET(self):
        self.server.requests[-1] = f"GET {self.path}"
        super().do_GET()

    def do_CONNECT(self):
        self.server.requests[-1] = f"CONNECT {self.path}"
        self.send_response(502)
        self.end_headers()


@contextmanager
def recording_endpoint():
    with socketserver.TCPServer(("127.0.0.1", 0), _RouteHandler) as endpoint:
        endpoint.host = f"127.0.0.1:{endpoint.server_address[1]}"
        endpoint.requests = []
        thread = threading.Thread(target=endpoint.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield endpoint
        finally:
            endpoint.shutdown()
            thread.join()


def test_loopback_ambient_proxy_control(proxy_env):
    """Prove a stock opener really reaches the proxy even for this loopback URL."""
    with recording_endpoint() as origin, recording_endpoint() as ambient:
        proxy_env("HTTP_PROXY", "unset", ambient.host)
        url = f"http://{origin.host}/x"
        with urllib.request.build_opener().open(url, timeout=5) as response:
            assert response.read() == b"clip"
    assert ambient.requests == [f"GET {url}"]
    assert origin.requests == []


@ROUTES
def test_loopback_download_first_hop(tmp_path, proxy_env, scheme, source, outbound):
    with (
        recording_endpoint() as origin,
        recording_endpoint() as ambient,
        recording_endpoint() as selected,
    ):
        proxy_env(source, outbound, ambient.host, selected.host)
        path = "/clip?token=x"
        url = f"{scheme}://{origin.host}{path}"
        if scheme == "http":
            result = download(url, tmp_path / "clip.bin", timeout=5)
            assert result.path.read_bytes() == b"clip"
            direct, proxied = f"GET {path}", f"GET {url}"
        else:
            # Route evidence only. Neither endpoint completes a TLS handshake.
            with pytest.raises(DownloadError, match="could not reach"):
                download(url, tmp_path / "clip.bin", timeout=5)
            direct, proxied = "TLS", f"CONNECT {origin.host}"

    assert ambient.requests == []
    if outbound == "explicit":
        assert selected.requests == [proxied]
        assert origin.requests == []
    else:
        assert origin.requests == [direct]
        assert selected.requests == []


def test_the_desktop_user_agent_is_the_one_sent(tmp_path):
    sent = {}

    def fake_urlopen(request, timeout=None):
        sent["ua"] = request.get_header("User-agent")
        sent["range"] = request.get_header("Range")
        sent["timeout"] = timeout
        return FakeResponse(CIPHER)

    result = download(
        "http://cdn.invalid/x", tmp_path / "clip.mp4", timeout=7, urlopen=fake_urlopen
    )
    assert result.size == len(CIPHER)
    assert "Chrome" in sent["ua"]
    assert sent["range"] is None
    assert sent["timeout"] == 7


def test_a_resume_asks_for_the_range_it_needs(tmp_path):
    sent = {}

    def fake_urlopen(request, timeout=None):
        sent["range"] = request.get_header("Range")
        return FakeResponse(CIPHER[5000:], status=206)

    (tmp_path / "clip.mp4.part").write_bytes(PLAIN[:5000])
    download("http://cdn.invalid/x", tmp_path / "clip.mp4", decode_key=KEY, urlopen=fake_urlopen)
    assert sent["range"] == "bytes=5000-"
    assert (tmp_path / "clip.mp4").read_bytes() == PLAIN


def test_a_response_without_a_content_length_is_still_written(tmp_path):
    """No length means no completeness check to make - the file still has to land."""

    def fake_urlopen(request, timeout=None):
        return FakeResponse(CIPHER, headers={})

    result = download("http://cdn.invalid/x", tmp_path / "clip.mp4", urlopen=fake_urlopen)
    assert result.path.read_bytes() == CIPHER


def test_an_http_error_is_reported_with_its_status(tmp_path):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)

    with pytest.raises(DownloadError, match="HTTP 403"):
        download("http://example.invalid/x", tmp_path / "clip.mp4", urlopen=fake_urlopen)


def test_an_unreachable_host_is_reported_rather_than_raised_raw(tmp_path):
    def fake_urlopen(request, timeout=None):
        raise OSError("no route to host")

    with pytest.raises(DownloadError, match="could not reach"):
        download("http://example.invalid/x", tmp_path / "clip.mp4", urlopen=fake_urlopen)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("1024", 1024), ("600m", 629145600), ("2G", 2147483648), ("8 KiB", 8192), ("1.5m", 1572864)],
)
def test_parse_size_understands_the_usual_suffixes(text, expected):
    assert parse_size(text) == expected


@pytest.mark.parametrize("text", ["", "lots", "12x", "-5m"])
def test_parse_size_rejects_nonsense(text):
    with pytest.raises(ValueError):
        parse_size(text)


def test_human_size_reads_like_a_size():
    assert human_size(512) == "512 B"
    assert human_size(1536) == "1.5 KiB"
    assert human_size(613097472) == "584.7 MiB"


def test_filename_prefers_the_description_and_always_carries_the_digest():
    url = "https://finder.video.qq.com/251/stodownload?encfilekey=abc"
    assert suggest_filename(url, description="猫 in a box!").startswith("猫-in-a-box-")
    assert suggest_filename(url, nickname="someone/else").startswith("someone-else-")
    assert suggest_filename(url).startswith("video-")
    assert all(suggest_filename(url, description=d).endswith(".mp4") for d in ("", "x"))
    # two clips that share a description still get two files
    assert suggest_filename(url, description="same") != suggest_filename(
        url + "2", description="same"
    )


def test_the_digest_name_is_stable_for_a_clip_but_not_shared_between_clips():
    """Names come from the bare `url`: `url_token` is reissued each capture, so hashing
    the full download URL would give one clip a new name every time round the feed."""
    one = "https://finder.video.qq.com/251/a"
    assert suggest_filename(one) == suggest_filename(one)
    assert suggest_filename(one) != suggest_filename("https://finder.video.qq.com/251/b")


class TrackedResponse(FakeResponse):
    """Record actual body consumption, including short reads and early closes."""

    def __init__(self, *args, chunk_size=12001, **kwargs):
        super().__init__(*args, **kwargs)
        self.chunk_size = chunk_size
        self.reads = []
        self.closed = False

    def read(self, size=-1):
        data = super().read(min(size, self.chunk_size) if size >= 0 else len(self._body))
        self.reads.append((size, len(data)))
        return data

    def close(self):
        self.closed = True

    def __exit__(self, *exc):
        self.close()


@pytest.mark.parametrize("start", [0, 3, 5000, len(PLAIN)])
def test_preload_recovery_rejects_before_promotion_and_retries_from_zero(
    tmp_path, start, monkeypatch
):
    dest = tmp_path / "clip.mp4"
    part = tmp_path / "clip.mp4.part"
    bad = b"!" * len(PLAIN)
    requests = []
    promoted = []
    replace = Path.replace

    def observe(path, target):
        if target == dest:
            promoted.append(path.read_bytes())
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", observe)

    def invalid(request, timeout):
        requests.append(request.get_header("Range"))
        if requests[-1] == PROBE_RANGE:
            return range_response(ciphertext(bad))
        return TrackedResponse(ciphertext(bad), chunk_size=5)

    options = dict(decode_key=KEY, expected_size=len(PLAIN), require_mp4=True)
    url = "https://cdn.invalid/clip"
    for attempt in (1, 2):
        if start:
            part.write_bytes(bad[:start])
        with pytest.raises(DownloadError):
            download(url, dest, urlopen=invalid, **options)
        assert not promoted and not dest.exists() and not part.exists()
        if start:
            saved = list(tmp_path.glob("*/*"))
            assert len({path.parent for path in saved}) == attempt
            assert all(path.read_bytes().startswith(bad[:start]) for path in saved)

    def valid(request, timeout):
        requests.append(request.get_header("Range"))
        return TrackedResponse(CIPHER, chunk_size=3)

    result = download(url, dest, urlopen=valid, **options)
    assert requests == [PROBE_RANGE if start == 3 else None] * 2 + [None]
    assert result.looks_like_mp4 and result.resumed_from == 0
    assert promoted == [PLAIN] and dest.read_bytes() == PLAIN


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        (3, len(PLAIN)),
        (5000, len(PLAIN)),
        (HEAD_BYTES + 1, len(PLAIN)),
        (len(PLAIN), len(PLAIN)),
        (len(PLAIN), None),
    ],
)
def test_preload_recovery_preserves_interrupted_valid_part(tmp_path, start, expected):
    dest = tmp_path / "clip.mp4"
    part = tmp_path / "clip.mp4.part"
    url = "https://cdn.invalid/x"
    options = dict(decode_key=KEY, expected_size=expected, require_mp4=True)

    def interrupted(request, timeout):
        return TrackedResponse(CIPHER[:start], headers={"content-length": str(len(CIPHER) + 1)})

    with pytest.raises(DownloadError, match="ended at"):
        download(url, dest, urlopen=interrupted, **options)
    assert not dest.exists() and part.read_bytes() == PLAIN[:start]

    def resume(request, timeout):
        if request.get_header("Range") == PROBE_RANGE:
            return range_response(CIPHER)
        assert request.get_header("Range") == f"bytes={start}-"
        if start == len(PLAIN):
            raise urllib.error.HTTPError(url, 416, "past end", {}, None)
        return tail_response(CIPHER, start, chunk_size=7)

    result = download(url, dest, urlopen=resume, **options)
    assert result.resumed_from == start and result.looks_like_mp4
    assert dest.read_bytes() == PLAIN and not part.exists()


def test_preload_recovery_isolation_failure_stops_safely(tmp_path, monkeypatch):
    dest = tmp_path / "clip.mp4"
    part = tmp_path / "clip.mp4.part"
    dest.write_bytes(PLAIN)
    part.write_bytes(b"!" * 20)

    def refuse(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr("tempfile.mkdtemp", refuse)
    with pytest.raises((OSError, DownloadError)) as error:
        download(
            "https://cdn.invalid/x",
            dest,
            decode_key=KEY,
            require_mp4=True,
            overwrite=True,
            urlopen=lambda *a, **kw: range_response(CIPHER),
        )
    assert not isinstance(error.value, downloader.HeaderMismatch)
    assert part.read_bytes().startswith(b"!" * 20) and dest.read_bytes() == PLAIN


PRELOAD_KEY = "13835058055282163713"
CLIP_PATH = "/251/stodownload?encfilekey=clip-id&token="
CDN = "finder.video.qq.com"
ALTERNATE = "findera4.video.qq.com"
PROBE_RANGE = "bytes=0-131071"
CURRENT = Media(
    url=f"https://{CDN}/251/stodownload?encfilekey=clip-id",
    url_token="&token=current",
    decode_key=PRELOAD_KEY,
    file_size=len(PLAIN),
)
WINNER = PLAIN[:HEAD_BYTES] + b"W" * 2500
GOOD = ciphertext(WINNER, PRELOAD_KEY)
BAD = ciphertext(b"-" * len(PLAIN), PRELOAD_KEY)


def recorded_links(directory, *tokens, host=ALTERNATE):
    log = CaptureLog(directory, "traffic")
    for token in reversed(tokens):
        log.append(
            {
                "kind": "flow",
                "method": "GET",
                "host": host,
                "path": CLIP_PATH + token,
                "status": 206,
                "at": "2026-01-01T10:00:00Z",
            }
        )


def range_response(body):
    end = min(len(body), HEAD_BYTES)
    return TrackedResponse(
        body[:end],
        206,
        {"Content-Range": f"bytes 0-{end - 1}/{len(body)}", "Content-Length": str(end)},
    )


def tail_response(body, start, **kwargs):
    return TrackedResponse(
        body[start:],
        206,
        {"Content-Range": f"bytes {start}-{len(body) - 1}/{len(body)}"},
        **kwargs,
    )


@pytest.fixture
def direct_download(tmp_path, monkeypatch, capsys):
    """Exercise the CLI with scripted HTTP responses and observe real file replacements."""
    dest = tmp_path / "clip.mp4"
    part = tmp_path / "clip.mp4.part"
    replace = Path.replace
    monkeypatch.setattr(pipeline, "_history_links", lambda *_: pytest.fail("unexpected lookup"))

    def run(exchanges, *, key=PRELOAD_KEY, force=True, resume=True, error=None):
        original = dest.read_bytes() if dest.exists() else None
        requests, promoted = [], []

        def serve(opener, request, timeout):
            assert request.full_url == CURRENT.download_url
            assert len(requests) < len(exchanges), "unexpected request"
            requests.append(request.get_header("Range"))
            return exchanges[len(requests) - 1][1]

        def observe(path, target):
            if target == dest:
                assert path == part
                assert (dest.read_bytes() if dest.exists() else None) == original
                promoted.append(path.read_bytes())
            return replace(path, target)

        monkeypatch.setattr(urllib.request.OpenerDirector, "open", serve)
        monkeypatch.setattr(Path, "replace", observe)
        args = ["download", CURRENT.download_url, "--key", key, "--out", str(dest)]
        if force:
            args.append("--force")
        if not resume:
            args.append("--no-resume")
        code = main(args)
        out, err = capsys.readouterr()
        for secret in (
            "https://",
            CDN,
            "encfilekey",
            "clip-id",
            "token=",
            PRELOAD_KEY,
            KEY,
            "exception-secret",
        ):
            assert secret not in out + err
        assert requests == [span for span, _ in exchanges]
        if error is None:
            assert code == 0 and str(dest) in out
            assert promoted == [WINNER] and dest.read_bytes() == WINNER and not part.exists()
        else:
            assert code == 1 and not out and "Wrote" not in err
            assert error in err and str(dest) in err
            assert not promoted
            assert (dest.read_bytes() if dest.exists() else None) == original
            assert ("original file was kept" in err) == (original is not None and force)
        return err

    return run


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("case", ["good", "wrong-key", "non-mp4", "reset", "short"])
def test_direct_download_publication(tmp_path, direct_download, existing, force, case):
    dest = tmp_path / "clip.mp4"
    part = tmp_path / "clip.mp4.part"
    if existing:
        dest.write_bytes(PLAIN)
    key = KEY if case == "wrong-key" else PRELOAD_KEY
    if existing and not force:
        part.write_bytes(b"existing partial")
        direct_download([], key=key, force=False, error="already exists")
        assert part.read_bytes() == b"existing partial"
    elif case in ("reset", "short"):

        class Interrupted(TrackedResponse):
            def read(self, size):
                data = super().read(size)
                if not data and case == "reset":
                    raise ConnectionResetError(f"exception-secret {CURRENT.download_url} {key}")
                return data

        reply = Interrupted(GOOD[:5000], headers={"Content-Length": str(len(GOOD))})
        err = direct_download([(None, reply)], force=force, error="Network transfer interrupted")
        assert "The .part file was kept." in err and part.read_bytes() == WINNER[:5000]
        assert ("ended at 5000" in err) == (case == "short")
    else:
        reply = TrackedResponse(BAD if case == "non-mp4" else GOOD)
        error = None if case == "good" else "MP4 header check failed"
        err = direct_download([(None, reply)], key=key, force=force, error=error)
        if error:
            assert "Check the supplied URL and key" in err and not part.exists()
    assert not list(tmp_path.glob(".failed-*"))


@pytest.mark.parametrize("case", ["no-length", "invalid-length", "full-range", "missing-range"])
def test_direct_download_fresh_response(tmp_path, direct_download, case):
    reply = {
        "no-length": TrackedResponse(GOOD, headers={}),
        "invalid-length": TrackedResponse(GOOD, headers={"Content-Length": "-1"}),
        "full-range": tail_response(GOOD, 0),
        "missing-range": TrackedResponse(GOOD, 206),
    }[case]
    error = "Missing media range" if case == "missing-range" else None
    direct_download([(None, reply)], error=error)
    assert not (tmp_path / "clip.mp4.part").exists()


@pytest.mark.parametrize("start", [5000, HEAD_BYTES + 100, len(GOOD)])
def test_direct_download_resumes_matching_prefix(tmp_path, direct_download, start):
    (tmp_path / "clip.mp4").write_bytes(PLAIN)
    (tmp_path / "clip.mp4.part").write_bytes(WINNER[:start])
    probe = range_response(GOOD)
    tail = tail_response(GOOD, start) if start < len(GOOD) else TrackedResponse(b"", 416)
    direct_download([(PROBE_RANGE, probe), (f"bytes={start}-", tail)])
    assert sum(n for _, n in probe.reads) == HEAD_BYTES


@pytest.mark.parametrize(
    "case", ["different", "oversized", "ignore-head", "ignore-tail", "no-resume"]
)
@pytest.mark.parametrize("valid", [False, True])
def test_direct_download_restart_checks_before_truncating(tmp_path, direct_download, case, valid):
    (tmp_path / "clip.mp4").write_bytes(PLAIN)
    part = tmp_path / "clip.mp4.part"
    previous = {
        "different": WINNER[:5000] + b"other",
        "oversized": WINNER + b"extra",
    }.get(case, WINNER[:5000])
    part.write_bytes(previous)
    full = TrackedResponse(GOOD if valid else BAD)
    exchanges = {
        "no-resume": [(None, full)],
        "ignore-head": [(PROBE_RANGE, full)],
        "ignore-tail": [(PROBE_RANGE, range_response(GOOD)), ("bytes=5000-", full)],
    }.get(case, [(PROBE_RANGE, range_response(GOOD)), (None, full)])
    error = None if valid else "MP4 header check failed"
    direct_download(exchanges, resume=case != "no-resume", error=error)
    if not valid:
        assert part.read_bytes() == previous
    assert not list(tmp_path.glob(".failed-*"))


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("wrong-key", "Check the supplied URL and key"),
        ("probe-416", "HTTP 416"),
        ("short-probe", "header transfer was interrupted"),
        ("early-416", "HTTP 416"),
        ("missing-range", "Missing media range"),
        ("changed-total", "Media size changed"),
        ("changed-full", "Media size changed"),
        ("empty-range", "Incomplete media range"),
    ],
)
def test_direct_download_rejected_resume_keeps_part(
    tmp_path, direct_download, existing, case, error
):
    if existing:
        (tmp_path / "clip.mp4").write_bytes(PLAIN)
    part = tmp_path / "clip.mp4.part"
    previous = WINNER if case in ("wrong-key", "probe-416", "empty-range") else WINNER[:5000]
    part.write_bytes(previous)
    probe = range_response(GOOD)
    if case == "probe-416":
        probe = TrackedResponse(b"", 416)
    elif case == "short-probe":
        probe._body = probe._body[:-1]
    exchanges = [(PROBE_RANGE, probe)]
    if case not in ("wrong-key", "probe-416", "short-probe"):
        tail = {
            "early-416": TrackedResponse(b"", 416),
            "missing-range": TrackedResponse(GOOD[5000:], 206),
            "changed-total": tail_response(GOOD + b"extra", 5000),
            "changed-full": TrackedResponse(GOOD + b"extra"),
            "empty-range": tail_response(GOOD, len(GOOD)),
        }[case]
        exchanges.append((f"bytes={len(previous)}-", tail))
    direct_download(exchanges, key=KEY if case == "wrong-key" else PRELOAD_KEY, error=error)
    assert part.read_bytes() == previous and not list(tmp_path.glob(".failed-*"))


def test_direct_download_isolates_only_the_invalid_partial(tmp_path, direct_download, monkeypatch):
    (tmp_path / "clip.mp4").write_bytes(PLAIN)
    part = tmp_path / "clip.mp4.part"
    part.write_bytes(b"invalid old bytes")

    def refuse(*args, **kwargs):
        raise PermissionError("exception-secret")

    with monkeypatch.context() as patch:
        patch.setattr("tempfile.mkdtemp", refuse)
        direct_download([], error="Download failed")
    assert part.read_bytes() == b"invalid old bytes"
    direct_download([(None, TrackedResponse(BAD))], error="MP4 header check failed")
    assert not part.exists()
    [saved] = tmp_path.glob(".failed-*/*")
    assert saved.read_bytes() == b"invalid old bytes"
    direct_download([(None, TrackedResponse(GOOD))])
    assert saved.read_bytes() == b"invalid old bytes"


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("force", [False, True])
def test_preload_recovery_ciphertext_overwrite(
    tmp_path, monkeypatch, capsys, saved, existing, force
):
    CaptureLog(tmp_path).append_event(Event(kind="capture", media=(CURRENT,)))
    dest = tmp_path / "clip.mp4"
    if existing:
        dest.write_bytes(PLAIN)
    requests = []

    def serve(opener, request, timeout):
        requests.append((request.full_url, request.get_header("Range")))
        return TrackedResponse(GOOD)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", serve)
    monkeypatch.setattr(pipeline, "_history_links", lambda *_: pytest.fail("unexpected lookup"))
    args = ["download", "--no-decrypt", "--out", str(dest), "--capture-dir", str(tmp_path)]
    args += ["--from-capture"] if saved else [CURRENT.download_url, "--key", PRELOAD_KEY]
    if force:
        args.append("--force")
    refused = existing and not force
    assert main(args) == (1 if refused else 0)
    assert requests == ([] if refused else [(CURRENT.download_url, None)])
    assert dest.read_bytes() == (PLAIN if refused else GOOD)
    out, err = capsys.readouterr()
    assert ("already exists" in err) == refused
    assert all(secret not in out + err for secret in (CDN, "clip-id", "token=", PRELOAD_KEY))


RAW_SOURCES = pytest.mark.parametrize("recorded_size", [None, len(GOOD)], ids=["url", "capture"])


@pytest.fixture
def raw_download(tmp_path, monkeypatch, capsys, recorded_size):
    """Retry a partial through either CLI entry point, serving the requested range."""
    if recorded_size is None:
        source = [CURRENT.download_url, "--key", PRELOAD_KEY]
    else:
        media = replace(CURRENT, file_size=recorded_size)
        CaptureLog(tmp_path).append_event(Event(kind="capture", media=(media,)))
        source = ["--from-capture", "--capture-dir", str(tmp_path)]

    def run(dest, previous, *, span=None, reply=None, error=None, body=GOOD, resumed_from=0):
        part = dest.with_suffix(".mp4.part")
        part.write_bytes(previous)
        original = dest.read_bytes() if dest.exists() else None
        requests = []

        def serve(opener, request, timeout):
            assert request.full_url == CURRENT.download_url
            assert part.read_bytes() == previous
            requested = request.get_header("Range")
            requests.append(requested)
            if isinstance(reply, Exception):
                raise reply
            if reply is not None:
                return reply
            if requested is None:
                return TrackedResponse(GOOD)
            start = int(requested.removeprefix("bytes=").removesuffix("-"))
            if start >= len(GOOD):
                return TrackedResponse(b"", 416)
            return tail_response(GOOD, start)

        monkeypatch.setattr(urllib.request.OpenerDirector, "open", serve)
        args = ["download", *source, "--no-decrypt", "--out", str(dest)]
        if original is not None:
            args.append("--force")
        code = main(args)
        out, err = capsys.readouterr()
        assert requests == [span]
        assert not list(tmp_path.glob(".failed-*"))
        if error:
            assert code == 1 and not out and error in err
            assert (dest.read_bytes() if dest.exists() else None) == original
            assert ("original file was kept" in err) == (original is not None)
        else:
            assert code == 0 and str(dest) in out
            assert dest.read_bytes() == body and not part.exists()
        if resumed_from:
            assert f"resumed from {human_size(resumed_from)}" in out
        else:
            assert "resumed from" not in out + err

    return run


@pytest.mark.parametrize(
    ("recorded_size", "start"),
    [
        (size, start)
        for size in (None, len(GOOD))
        for start in (8, 5000, HEAD_BYTES, HEAD_BYTES + 100, len(GOOD))
    ]
    + [(len(GOOD) + 1, len(GOOD))],
)
def test_no_decrypt_partial_offset(tmp_path, raw_download, recorded_size, start):
    plain = tmp_path / "plain.mp4"
    cipher = tmp_path / "cipher.mp4"
    if start == HEAD_BYTES + 100:
        plain.write_bytes(PLAIN)
        cipher.write_bytes(PLAIN)
    raw_download(plain, WINNER[:start])
    span = f"bytes={start}-"
    if start == len(GOOD) and recorded_size != start:
        raw_download(cipher, GOOD, span=span, error="rejected a resume")
        assert cipher.with_suffix(".mp4.part").read_bytes() == GOOD
    else:
        raw_download(cipher, GOOD[:start], span=span, resumed_from=start)


@RAW_SOURCES
@pytest.mark.parametrize("start", [1, 7])
@pytest.mark.parametrize("prefix", [WINNER, GOOD], ids=["plain", "cipher"])
def test_no_decrypt_short_partial(tmp_path, raw_download, start, prefix):
    raw_download(tmp_path / "short.mp4", prefix[:start])


@RAW_SOURCES
def test_no_decrypt_full_response(tmp_path, raw_download):
    raw_download(
        tmp_path / "ignored.mp4", GOOD[:5000], span="bytes=5000-", reply=TrackedResponse(GOOD)
    )
    raw_download(tmp_path / "plain.mp4", WINNER[:5000], reply=TrackedResponse(WINNER), body=WINNER)


@RAW_SOURCES
@pytest.mark.parametrize("case", ["forbidden", "connection", "short"])
def test_no_decrypt_force_failure(tmp_path, raw_download, case):
    dest = tmp_path / "existing.mp4"
    dest.write_bytes(PLAIN)
    if case == "forbidden":
        reply = urllib.error.HTTPError(CURRENT.download_url, 403, "forbidden", {}, None)
        error = "HTTP 403"
    elif case == "connection":
        reply = ConnectionRefusedError()
        error = "could not reach"
    else:
        reply = TrackedResponse(GOOD[:5000], headers={"Content-Length": str(len(GOOD))})
        error = "ended at 5000"
    raw_download(dest, WINNER[:5000], reply=reply, error=error)
    expected = GOOD if case == "short" else WINNER
    assert dest.with_suffix(".mp4.part").read_bytes() == expected[:5000]


@pytest.mark.parametrize("start", [50000, HEAD_BYTES + 1000])
def test_preload_recovery_retries_interrupted_winner(tmp_path, monkeypatch, capsys, start):
    event = Event(kind="capture", media=(CURRENT,))
    CaptureLog(tmp_path).append_event(event)
    recorded_links(tmp_path, "bad1", "bad2", "winner")
    dest = tmp_path / suggest_filename(CURRENT.url)
    part = dest.with_suffix(".mp4.part")
    dest.write_bytes(PLAIN)
    requests, checks = [], []
    winner = f"https://{ALTERNATE}{CLIP_PATH}winner"

    def serve(opener, request, timeout):
        url, span = request.full_url, request.get_header("Range")
        requests.append((url, span))
        assert dest.read_bytes() == PLAIN
        if span == PROBE_RANGE:
            reply = range_response(GOOD if url == winner else BAD)
            checks.append(reply)
            return reply
        if url == CURRENT.download_url:
            return tail_response(BAD, start) if span else TrackedResponse(BAD)
        assert url == winner and span is None
        if requests.count((winner, None)) == 1:
            return TrackedResponse(GOOD[:start], headers={"content-length": str(len(GOOD))})
        return TrackedResponse(GOOD)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", serve)
    args = ["download", "--from-capture", "--force", "--capture-dir", str(tmp_path)]
    assert main([*args, "--out", str(dest)]) == 1
    error = capsys.readouterr().err
    assert "Network transfer interrupted." in error and "The .part file was kept." in error
    assert "resume" not in error and "same command" not in error
    assert dest.read_bytes() == PLAIN and part.read_bytes() == WINNER[:start]
    with closing(CaptureRunner(tmp_path, capture_dir=tmp_path, overwrite=True)) as runner:
        runner.on_event(event)
    assert len(runner.results) == 1 and runner.wait(0) and not runner.failures
    assert dest.read_bytes() == WINNER and not part.exists()
    recovery = [
        (f"https://{ALTERNATE}{CLIP_PATH}bad1", PROBE_RANGE),
        (f"https://{ALTERNATE}{CLIP_PATH}bad2", PROBE_RANGE),
        (winner, PROBE_RANGE),
        (winner, None),
    ]
    assert requests == [
        (CURRENT.download_url, None),
        *recovery,
        (CURRENT.download_url, PROBE_RANGE),
        *recovery,
    ]
    assert all(r.closed and sum(n for _, n in r.reads) == HEAD_BYTES for r in checks)


def test_preload_recovery_spliced_complete_part_never_counts_on_miss(tmp_path, monkeypatch):
    event = Event(kind="capture", media=(CURRENT,))
    CaptureLog(tmp_path).append_event(event)
    recorded_links(tmp_path, "older")
    dest = tmp_path / suggest_filename(CURRENT.url)
    dest.write_bytes(PLAIN)
    part = dest.with_suffix(".mp4.part")
    part.write_bytes(WINNER[:50000] + b"-" * (len(WINNER) - 50000))
    requests = []

    def serve(opener, request, timeout):
        span = request.get_header("Range")
        requests.append((request.full_url, span))
        if span == PROBE_RANGE:
            return range_response(BAD)
        raise urllib.error.HTTPError(request.full_url, 416, "past end", {}, None)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", serve)
    with closing(CaptureRunner(tmp_path, capture_dir=tmp_path, overwrite=True)) as runner:
        runner.on_event(event)
    assert not runner.results and not runner.wait(0) and len(runner.failures) == 1
    assert isinstance(runner.failures[0][1], downloader.HeaderMismatch)
    assert requests == [
        (CURRENT.download_url, PROBE_RANGE),
        (f"https://{ALTERNATE}{CLIP_PATH}older", PROBE_RANGE),
    ]
    assert dest.read_bytes() == PLAIN


@pytest.mark.parametrize("stale", ["ciphertext", "spliced", "different", "oversized"])
def test_preload_recovery_current_restarts_incompatible_part(tmp_path, monkeypatch, stale):
    dest = tmp_path / "clip.mp4"
    part = tmp_path / "clip.mp4.part"
    previous = {
        "ciphertext": GOOD[:60000],
        "spliced": WINNER[:50000] + b"!" * (len(WINNER) - 50000),
        "different": WINNER[:40000] + b"other bytes",
        "oversized": WINNER + b"extra",
    }[stale]
    part.write_bytes(previous)
    requests = []

    def serve(opener, request, timeout):
        span = request.get_header("Range")
        requests.append((request.full_url, span))
        if span == PROBE_RANGE:
            return range_response(GOOD)
        if span and len(previous) >= len(GOOD):
            raise urllib.error.HTTPError(request.full_url, 416, "past end", {}, io.BytesIO())
        return tail_response(GOOD, len(previous)) if span else TrackedResponse(GOOD)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", serve)
    monkeypatch.setattr(pipeline, "_history_links", lambda *_: pytest.fail("unexpected lookup"))
    result = pipeline.download_capture(CURRENT, dest, tmp_path)
    assert result.resumed_from == 0 and dest.read_bytes() == WINNER and not part.exists()
    if stale == "ciphertext":
        assert requests == [(CURRENT.download_url, None)]
        [saved] = tmp_path.glob(".failed-*/*")
        assert saved.read_bytes() == previous
    else:
        assert requests == [(CURRENT.download_url, PROBE_RANGE), (CURRENT.download_url, None)]


@pytest.mark.parametrize("mode", ["no-resume", "ignore-head", "ignore-tail"])
@pytest.mark.parametrize("response", ["good", "bad", "short"])
def test_preload_recovery_replaces_valid_part_only_after_check(tmp_path, mode, response):
    dest = tmp_path / "clip.mp4"
    part = tmp_path / "clip.mp4.part"
    previous = WINNER[: HEAD_BYTES + 1000]
    part.write_bytes(previous)
    dest.write_bytes(PLAIN)
    requests = []

    def serve(request, timeout):
        assert part.read_bytes() == previous
        requests.append(request.get_header("Range"))
        if mode == "ignore-tail" and requests[-1] == PROBE_RANGE:
            return range_response(GOOD)
        body = {"good": GOOD, "bad": BAD, "short": GOOD[:3]}[response]
        return TrackedResponse(body, headers={"content-length": str(len(GOOD))})

    options = dict(
        decode_key=PRELOAD_KEY,
        urlopen=serve,
        require_mp4=True,
        resume=mode != "no-resume",
        overwrite=True,
    )
    if response == "good":
        result = download(CURRENT.download_url, dest, **options)
        assert result.resumed_from == 0 and dest.read_bytes() == WINNER and not part.exists()
    else:
        with pytest.raises(DownloadError):
            download(CURRENT.download_url, dest, **options)
        assert dest.read_bytes() == PLAIN and part.read_bytes() == previous
    assert not list(tmp_path.glob(".failed-*"))
    assert (
        requests
        == {
            "no-resume": [None],
            "ignore-head": [PROBE_RANGE],
            "ignore-tail": [PROBE_RANGE, f"bytes={len(previous)}-"],
        }[mode]
    )


@pytest.mark.parametrize("error", ["timeout", "http", "short", "premature-416"])
def test_preload_recovery_failed_resume_head_keeps_part(tmp_path, monkeypatch, error):
    dest = tmp_path / "clip.mp4"
    dest.write_bytes(PLAIN)
    part = dest.with_suffix(".mp4.part")
    part.write_bytes(WINNER)
    requests = []

    def serve(opener, request, timeout):
        requests.append(request.get_header("Range"))
        if error == "timeout":
            raise TimeoutError(request.full_url)
        if error == "http":
            raise urllib.error.HTTPError(request.full_url, 416, "past end", {}, None)
        if error == "premature-416":
            if requests[-1] == PROBE_RANGE:
                return range_response(GOOD + b"extra")
            raise urllib.error.HTTPError(request.full_url, 416, "past end", {}, None)
        reply = range_response(BAD)
        reply._body = reply._body[:-1]
        return reply

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", serve)
    monkeypatch.setattr(pipeline, "_history_links", lambda *_: pytest.fail("unexpected lookup"))
    with pytest.raises(DownloadError) as failure:
        pipeline.download_capture(CURRENT, dest, tmp_path, overwrite=True)
    assert not isinstance(failure.value, downloader.HeaderMismatch)
    expected = [PROBE_RANGE]
    if error == "premature-416":
        expected.append(f"bytes={len(WINNER)}-")
    assert requests == expected
    assert dest.read_bytes() == PLAIN and part.read_bytes() == WINNER
    assert str(failure.value).endswith("The .part file was kept.")
    assert "same command" not in str(failure.value) and "--no-resume" not in str(failure.value)


@pytest.mark.parametrize("defect", ["offset", "shortened", "missing"])
def test_preload_recovery_rejects_incomplete_resume_range(tmp_path, defect):
    dest = tmp_path / "clip.mp4"
    part = tmp_path / "clip.mp4.part"
    start = 5000
    part.write_bytes(PLAIN[:start])
    requests = []

    def serve(request, timeout):
        span = request.get_header("Range")
        requests.append(span)
        if span == PROBE_RANGE:
            return range_response(CIPHER)
        if defect == "missing":
            return TrackedResponse(CIPHER[start:], 206)
        # Both malformed ranges serve the expected byte count, so length alone cannot reject them.
        first = start + (defect == "offset")
        end = len(CIPHER) + (defect == "offset")
        size = len(CIPHER) + 1
        return TrackedResponse(
            (CIPHER + b"!")[first:end], 206, {"Content-Range": f"bytes {first}-{end - 1}/{size}"}
        )

    with pytest.raises(DownloadError, match="range") as failure:
        download(CURRENT.download_url, dest, decode_key=KEY, require_mp4=True, urlopen=serve)
    reason = "Missing" if defect == "missing" else "Incomplete"
    assert str(failure.value) == f"{reason} media range. The .part file was kept."
    assert requests == [PROBE_RANGE, f"bytes={start}-"]
    assert not dest.exists() and part.read_bytes() == PLAIN[:start]


@pytest.mark.parametrize("caller", ["direct", "saved", "capture", "dashboard"])
@pytest.mark.parametrize("status", [403, 404, 410, 503])
@pytest.mark.parametrize("partial", [False, True])
def test_preload_recovery_http_advice(tmp_path, monkeypatch, capsys, caller, status, partial):
    event = Event(kind="capture", media=(CURRENT,))
    CaptureLog(tmp_path).append_event(event)
    dest = tmp_path / suggest_filename(CURRENT.url)
    part = dest.with_suffix(".mp4.part")
    if partial:
        part.write_bytes(WINNER[:5000])

    def fail(opener, request, timeout):
        raw = f"exception-secret {request.full_url} {PRELOAD_KEY}"
        raise urllib.error.HTTPError(request.full_url, status, raw, {}, None)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fail)
    monkeypatch.setattr(pipeline, "_history_links", lambda *_: pytest.fail("unexpected lookup"))
    reports = []
    if caller == "capture":
        with closing(CaptureRunner(tmp_path, capture_dir=tmp_path)) as runner:
            runner.on_event(event)
        reports.append(runner.summary())
    elif caller == "dashboard":
        with closing(Dashboard(Settings(capture_dir=tmp_path, download_dir=tmp_path))) as panel:
            job = panel.start_download(CURRENT.url)
        reports.append(job.error)
    else:
        source = (
            [CURRENT.download_url, "--key", PRELOAD_KEY]
            if caller == "direct"
            else ["--from-capture", "--capture-dir", str(tmp_path)]
        )
        assert main(["download", *source, "--out", str(dest)]) == 1
    out, err = capsys.readouterr()
    reports.append(out + err)
    for text in reports:
        assert f"HTTP {status}." in text
        assert ("may have expired" in text) == (status != 503)
        assert ("Try playing the clip again with capture running" in text) == (status != 503)
        assert ("new link" in text) == (status != 503)
        assert ("The .part file was kept." in text) == partial
        assert "same command" not in text and "--no-resume" not in text
        for secret in ("https://", CDN, "clip-id", "token=", PRELOAD_KEY, "exception-secret"):
            assert secret not in text
    assert not dest.exists() and part.exists() == partial
    if partial:
        assert part.read_bytes() == WINNER[:5000]


@pytest.mark.parametrize("caller", ["capture", "saved", "dashboard"])
@pytest.mark.parametrize("recover", [False, True])
def test_preload_recovery_callers(tmp_path, proxy_env, monkeypatch, capsys, caller, recover):
    proxy_env("conflict", "explicit")
    captures = tmp_path / "history"
    directory = tmp_path / "dl"
    event = Event(kind="capture", media=(CURRENT,))
    CaptureLog(captures).append_event(event)
    recorded_links(captures, "bad", "winner", "later")
    recorded_links(captures, "bad", host=CDN)
    recorded_links(captures, "current")
    original = ciphertext(PLAIN, PRELOAD_KEY)
    replies = [TrackedResponse(BAD if recover else original)]
    if recover:
        replies += [range_response(BAD), range_response(GOOD), TrackedResponse(GOOD)]
    else:

        def no_scan(*args):
            pytest.fail("working link must not read traffic")

        monkeypatch.setattr(pipeline, "_history_links", no_scan, raising=False)
    requests = []

    def respond(handler, http_class, req, **kwargs):
        requests.append(
            (
                req.full_url,
                req.get_header("Range"),
                req.host,
                req.get_header("User-agent"),
                req.timeout,
            )
        )
        return replies[len(requests) - 1]

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", respond)
    dest = directory / suggest_filename(CURRENT.url)
    options = ["--capture-dir", str(captures), "--user-agent", "test agent", "--timeout", "7"]
    if caller == "capture":
        stops = []

        def run(settings, addon, on_ready, **kwargs):
            on_ready(lambda: stops.append(True))
            addon.on_event(event)

        monkeypatch.setattr("wx_dlh.__main__._ensure_ca", lambda *_: tmp_path / "stub")
        monkeypatch.setattr("wx_dlh.proxy.run", run)
        assert main(["capture", "--dir", str(directory), *options]) == 0
        assert stops == [True]
        assert "downloaded 1 file(s)" in capsys.readouterr().out
    elif caller == "saved":
        dest = directory / "chosen.mp4"
        assert main(["download", "--from-capture", "--out", str(dest), *options]) == 0
        assert capsys.readouterr().out.count(str(dest)) == 1
    else:
        with closing(Dashboard(Settings(capture_dir=captures, download_dir=directory))) as panel:
            job = panel.start_download(CURRENT.url)
        assert job.state == JOB_DONE and job.path == str(dest) and job.looks_like_mp4
        assert job.downloaded == job.total == len(PLAIN)
        assert len(panel.jobs()) == 1

    expected = [(CURRENT.download_url, None)]
    if recover:
        prefix = f"https://{ALTERNATE}{CLIP_PATH}"
        expected += [
            (f"https://{CDN}{CLIP_PATH}bad", PROBE_RANGE),
            (prefix + "winner", PROBE_RANGE),
            (prefix + "winner", None),
        ]
    ua, timeout = (
        (downloader.DEFAULT_USER_AGENT, 30) if caller == "dashboard" else ("test agent", 7)
    )
    assert requests == [(*pair, "outbound.invalid:8080", ua, timeout) for pair in expected]
    assert all(reply.closed for reply in replies)
    assert dest.read_bytes() == (WINNER if recover else PLAIN)
    assert list(directory.iterdir()) == [dest]


@pytest.mark.parametrize(
    "case",
    [
        "ignored",
        "offset",
        "too-short",
        "truncated",
        "redirect",
        "expired",
        "timeout",
        "bad",
        "small",
        "full",
    ],
)
def test_preload_recovery_probe_bounds(tmp_path, monkeypatch, proxy_env, case):
    proxy_env("conflict", "unset")
    requests = []
    probe = range_response(GOOD)
    if case == "ignored":
        probe = TrackedResponse(GOOD)
    elif case == "offset":
        probe.headers["Content-Range"] = f"bytes 1-131072/{len(GOOD)}"
    elif case == "too-short":
        probe = TrackedResponse(GOOD[:32], 206, {"content-range": "bytes 0-31/999"})
    elif case == "truncated":
        probe._body = probe._body[:-1]
    elif case == "redirect":
        probe = TrackedResponse(GOOD, 302, {"location": "https://elsewhere.invalid/redirect"})
    elif case == "expired":
        probe = TrackedResponse(GOOD, 403)
    elif case == "bad":
        probe = range_response(BAD)
    elif case == "small":
        probe = range_response(GOOD[:39])
        probe.chunk_size = 3

    def respond(handler, http_class, req, **kwargs):
        requests.append((req.full_url, req.get_header("Range"), req.host))
        if case == "timeout":
            raise TimeoutError(req.full_url)
        return probe

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", respond)
    expected = {"small": 39, "full": len(GOOD)}.get(case)
    assert downloader.probe_mp4(CURRENT.download_url, PRELOAD_KEY) == expected
    assert requests == [(CURRENT.download_url, PROBE_RANGE, CDN)]
    if case != "timeout":
        assert probe.closed
    n = sum(size for _, size in probe.reads)
    assert all(0 < size <= HEAD_BYTES for size, _ in probe.reads)
    assert n <= HEAD_BYTES
    if case in ("ignored", "redirect", "offset", "expired", "too-short"):
        assert probe.reads == []
    elif case in ("full", "bad", "small"):
        assert n == (39 if case == "small" else HEAD_BYTES)
        assert len(probe.reads) > 1


@pytest.mark.parametrize(
    "failure",
    ["original", "fourth", "changed", "interrupted", "short", "redirect", "promotion", "none"],
)
def test_preload_recovery_overwrite_and_limits(tmp_path, monkeypatch, proxy_env, failure):
    proxy_env("conflict", "unset")
    dest = tmp_path / "existing.mp4"
    dest.write_bytes(PLAIN)
    captures = tmp_path / "captures"
    CaptureLog(captures).append_event(Event(kind="capture", media=(CURRENT,)))
    recorded_links(captures, "1", "2", "3", "4")
    requests = []
    replies = []
    observed = []

    def respond(handler, http_class, req, **kwargs):
        requests.append((req.full_url, req.get_header("Range")))
        observed.append(dest.read_bytes())
        if req.full_url == CURRENT.download_url:
            if failure == "original":
                raise OSError(CURRENT.download_url)
            reply = TrackedResponse(BAD)
        elif req.get_header("Range"):
            reply = range_response(
                BAD if failure == "fourth" and not req.full_url.endswith("4") else GOOD
            )
        elif failure == "redirect":
            reply = TrackedResponse(GOOD, 302, {"location": "https://elsewhere.invalid/x"})
        elif failure == "interrupted":
            reply = TrackedResponse(GOOD[:4096], headers={"content-length": str(len(GOOD))})
        elif failure == "short":
            reply = TrackedResponse(GOOD[:4096], headers={})
        else:
            reply = TrackedResponse(BAD if failure == "changed" else GOOD)
        replies.append(reply)
        return reply

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", respond)
    if failure == "promotion":

        def reject(path, target):
            observed.append(dest.read_bytes())
            raise PermissionError(CURRENT.download_url)

        monkeypatch.setattr(Path, "replace", reject)

    args = ["download", "--from-capture", "--capture-dir", str(captures), "--out", str(dest)]
    assert main(args) == 1 and not requests
    assert main([*args, "--force"]) == (0 if failure == "none" else 1)
    expected = [(CURRENT.download_url, None)]
    prefix = f"https://{ALTERNATE}{CLIP_PATH}"
    if failure == "fourth":
        expected += [(prefix + token, PROBE_RANGE) for token in ("1", "2", "3")]
        assert sum(n for reply in replies[1:] for _, n in reply.reads) == 384 * 1024
    elif failure != "original":
        expected += [(prefix + "1", PROBE_RANGE), (prefix + "1", None)]
    assert requests == expected
    assert all(reply.closed for reply in replies)
    assert all(data == PLAIN for data in observed)
    assert dest.read_bytes() == (WINNER if failure == "none" else PLAIN)
    if failure == "interrupted":
        assert dest.with_suffix(".mp4.part").read_bytes() == WINNER[:4096]


@pytest.mark.parametrize("caller", ["capture", "saved", "retry"])
@pytest.mark.parametrize("history", [False, True])
def test_preload_recovery_miss_is_private_and_not_counted(
    tmp_path, monkeypatch, proxy_env, capsys, caller, history
):
    proxy_env("conflict", "unset")
    captures = tmp_path / "logs"
    dest = tmp_path / "dl"
    event = Event(kind="capture", media=(CURRENT,))
    CaptureLog(captures).append_event(event)
    if history:
        recorded_links(captures, "expired-secret", "bad-secret")
    requests = []

    def respond(handler, http_class, req, **kwargs):
        requests.append(req.full_url)
        if req.full_url.endswith("retried"):
            return TrackedResponse(GOOD)
        if "expired-secret" in req.full_url:
            raise TimeoutError(f"{req.full_url} {PRELOAD_KEY}")
        return range_response(BAD) if req.get_header("Range") else TrackedResponse(BAD)

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", respond)
    args = ["--dir", str(dest), "--capture-dir", str(captures)]
    if caller != "saved":
        stops = []
        failed = threading.Event()

        def run(settings, addon, on_ready, **kwargs):
            on_ready(lambda: stops.append(True))
            addon.on_event(event)
            if caller == "retry":
                assert failed.wait(timeout=5) and not stops
                retried = Media(url=CURRENT.url, url_token="&token=retried", decode_key=PRELOAD_KEY)
                addon.on_event(Event(kind="capture", media=(retried,)))

        def report(exc):
            failed.set()
            return failure_message(exc)

        failure_message = pipeline.capture_failure
        monkeypatch.setattr(pipeline, "capture_failure", report)
        monkeypatch.setattr("wx_dlh.__main__._ensure_ca", lambda *_: tmp_path / "stub")
        monkeypatch.setattr("wx_dlh.proxy.run", run)
        assert main(["capture", "--count", "1", *args]) == 1
        assert stops == ([True] if caller == "retry" else [])
    else:
        assert main(["download", "--from-capture", *args]) == 1
    out, err = capsys.readouterr()
    if caller == "capture":
        assert "downloaded 0 file(s)" in out and "1 failed" in out
    elif caller == "retry":
        assert "downloaded 1 file(s)" in out and "1 failed" in out
    message = out + err
    assert "not downloaded" in message and "may" in message and "Try playing" in message
    for secret in (
        CDN,
        ALTERNATE,
        "clip-id",
        "token=",
        "expired-secret",
        "bad-secret",
        PRELOAD_KEY,
    ):
        assert secret not in message
    assert len(requests) == (3 if history else 1) + (caller == "retry")
    if caller == "retry":
        assert (dest / suggest_filename(CURRENT.url)).read_bytes() == WINNER
    else:
        assert not list(dest.iterdir())


def test_preload_recovery_missing_length_cannot_publish_short_capture(tmp_path, monkeypatch):
    dest = tmp_path / "clip.mp4"
    dest.write_bytes(PLAIN)
    requests = []

    def short(opener, request, timeout):
        requests.append(request.full_url)
        return TrackedResponse(GOOD[:4096], headers={})

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", short)
    with pytest.raises(DownloadError):
        pipeline.download_capture(CURRENT, dest, tmp_path, overwrite=True)
    assert requests == [CURRENT.download_url]
    assert dest.read_bytes() == PLAIN
    assert dest.with_suffix(".mp4.part").read_bytes() == WINNER[:4096]
