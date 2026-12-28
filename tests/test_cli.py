"""CLI surface: what is wired up, what is still a placeholder."""

import http.client
import io
import json
import os
import socket
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from functools import partial
from pathlib import Path

import pytest

from tests.conftest import FakeRunner, static_video
from wx_dlh import __version__, pipeline, platforms, trust
from wx_dlh.__main__ import PLANNED, _warn_unverified_platform, build_parser, main
from wx_dlh.capture import CaptureLog, Event, Media
from wx_dlh.downloader import DownloadResult
from wx_dlh.keystream import HEAD_BYTES, keystream
from wx_dlh.server import Dashboard


def test_version_is_set():
    assert __version__


def test_no_command_prints_help(capsys):
    assert main([]) == 0
    assert "wx-dlh" in capsys.readouterr().out


def test_nothing_is_a_placeholder_any_more():
    """M2 emptied PLANNED - `serve` was the last entry in it. A later milestone's
    commands go back in there, and the help marks them `(planned)` again."""
    assert PLANNED == {}


@pytest.mark.parametrize("command", ["proxy", "ca", "download", "decrypt", "capture", "serve"])
def test_every_command_is_wired_up(command, capsys):
    assert command not in PLANNED
    assert main([]) == 0
    assert command in capsys.readouterr().out


def test_unknown_command_is_rejected():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["nope"])


@pytest.fixture
def wsl(monkeypatch):
    """The certificate stores are on Windows, but the commands run in WSL."""
    monkeypatch.setattr(trust, "detect_os", lambda: "windows")
    monkeypatch.setattr(trust, "is_wsl", lambda: True)


def test_an_unverified_platform_is_announced_before_the_proxy_listens(wsl, capsys):
    """A listening proxy cannot tell us whether WeChat routes through it from WSL."""
    _warn_unverified_platform()
    captured = capsys.readouterr()
    assert "Windows host (from WSL) - NOT verified" in captured.err
    assert platforms.PLAYBOOK in captured.err
    assert captured.out == ""  # never mixed into the capture log's stream


def test_a_verified_platform_says_nothing(host, capsys):
    host("win32", "windows")
    _warn_unverified_platform()
    assert capsys.readouterr().err == ""


LISTENING = "<the proxy would bind its port here>"


@pytest.fixture
def never_listens(monkeypatch):
    """Stand in for the proxy runner - a test binds no port. It marks the moment the proxy
    would come up, so the warning's *placement* can be asserted and not just its text:
    past that line the operator is looking at WeChat, not at the terminal."""
    runs = []

    def run(settings, **kwargs):
        print(LISTENING, file=sys.stderr)
        runs.append(settings)
        return 0

    monkeypatch.setattr("wx_dlh.proxy.run", run)
    return runs


def proxy_argv(command: str, tmp_path: Path) -> list[str]:
    """`proxy` or `capture` with everything either of them writes to under tmp_path."""
    argv = [
        command,
        "--port",
        "18897",
        "--ca-dir",
        str(tmp_path / "ca"),
        "--capture-dir",
        str(tmp_path / "captures"),
    ]
    if command == "capture":
        argv += ["--dir", str(tmp_path / "downloads")]
    return argv


@pytest.mark.parametrize("command", ["proxy", "capture"])
def test_both_runners_warn_before_the_proxy_listens(command, tmp_path, wsl, capsys, never_listens):
    """The helper above being right is half of it; the two call sites are the other half.
    Neither may drop the warning, and neither may leave it until the proxy is already up -
    by then the operator has gone to play a video and the terminal is scrolling flows."""
    pytest.importorskip("mitmproxy")
    main(proxy_argv(command, tmp_path))
    err = capsys.readouterr().err
    assert len(never_listens) == 1
    assert "Windows host (from WSL)" in err
    assert platforms.PLAYBOOK in err
    assert err.index("NOT verified") < err.index(LISTENING)


@pytest.mark.parametrize("command", ["proxy", "capture"])
def test_macos_runners_start_without_an_unverified_warning(
    command, tmp_path, host, capsys, never_listens
):
    pytest.importorskip("mitmproxy")
    host("darwin", "macos")
    main(proxy_argv(command, tmp_path))
    captured = capsys.readouterr()
    assert len(never_listens) == 1
    assert LISTENING in captured.err
    assert "not verified" not in (captured.out + captured.err).lower()
    assert platforms.ISSUE not in captured.out + captured.err


@pytest.mark.parametrize("command", ["proxy", "capture"])
def test_a_dry_run_has_no_listener_to_warn_about(command, tmp_path, wsl, capsys, never_listens):
    """--dry-run binds nothing, so there is no silent no-capture to warn about - and its
    output is parsed as JSON, which a warning in front of it would break."""
    pytest.importorskip("mitmproxy")
    assert main([*proxy_argv(command, tmp_path), "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert never_listens == []
    assert "NOT verified" not in captured.out + captured.err


@pytest.fixture
def host(monkeypatch):
    """Make `wx-dlh ca` believe it runs on `raw` - both halves of it: `platforms` for what
    has been verified, `trust` for which stores this machine has."""

    def pretend(raw: str, os_name: str | None) -> None:
        real_current = platforms.current
        monkeypatch.setattr(platforms, "current", lambda r=None: real_current(r or raw))

        def detect_os(*a, **k):
            if os_name is None:
                raise trust.TrustError(f"unsupported platform: {raw}")
            return os_name

        monkeypatch.setattr(trust, "detect_os", detect_os)
        monkeypatch.setattr(trust, "is_wsl", lambda: False)

    return pretend


def test_ca_on_windows_lists_the_store_and_says_it_is_verified(tmp_path, capsys, host):
    pytest.importorskip("mitmproxy")
    host("win32", "windows")
    assert main(["ca", "--ca-dir", str(tmp_path / "ca")]) == 0
    out = capsys.readouterr().out
    assert "Trust stores on this machine (windows)" in out
    status = out.splitlines()[0]
    assert "platform: Windows - verified end to end" in status
    assert r"with LocalMachine\Root (--system)" in status
    assert r"default CurrentUser\Root untested" in status
    assert "WSL" not in status
    assert platforms.ISSUE not in out


def test_ca_on_wsl_lists_windows_stores_before_the_unverified_note(tmp_path, capsys, wsl):
    pytest.importorskip("mitmproxy")
    assert main(["ca", "--ca-dir", str(tmp_path / "ca")]) == 0
    out = capsys.readouterr().out
    assert "Windows host (from WSL) - NOT verified" in out.splitlines()[0]
    listing, note, _ = out.partition(platforms.unsupported_note())
    assert "Trust stores on this machine (windows)" in listing
    stores = [" ".join(line.split()) for line in listing.splitlines()]
    assert any(line.startswith(r"* --windows CurrentUser\Root") for line in stores)
    assert any(line.startswith(r"--system LocalMachine\Root") for line in stores)
    assert platforms.PLAYBOOK in note
    assert platforms.ISSUE in note


def test_ca_on_macos_distinguishes_verified_setup_from_default_store(tmp_path, capsys, host):
    pytest.importorskip("mitmproxy")
    host("darwin", "macos")
    assert main(["ca", "--ca-dir", str(tmp_path / "ca")]) == 0
    out = capsys.readouterr().out
    status = out.splitlines()[0]
    assert status.startswith("platform: macOS - verified end to end")
    assert "same CA already trusted in both the login and System keychains" in status
    assert "neither tested alone" in status
    assert "--install defaults to the login keychain" in status
    assert platforms.PLAYBOOK in status
    assert "mitmproxy-ca-cert.pem" in out
    assert "Trust stores on this machine (macos)" in out
    stores = [" ".join(line.split()) for line in out.splitlines()]
    assert any(line.startswith("* --keychain login keychain") for line in stores)
    assert any(line.startswith("--system System keychain") for line in stores)
    assert "wx-dlh ca --install" in out
    assert "NOT verified" not in out
    assert platforms.ISSUE not in out
    assert "flatpak" not in out.lower()


def test_ca_on_an_unconsidered_platform_names_no_command(tmp_path, capsys, host):
    """`wx-dlh ca --install` and trust-ca.sh both refuse an OS they do not know, so
    pointing at either would be a dead end; the certificate and the playbook remain."""
    pytest.importorskip("mitmproxy")
    host("freebsd13", None)
    assert main(["ca", "--ca-dir", str(tmp_path / "ca")]) == 0
    out = capsys.readouterr().out
    assert "mitmproxy-ca-cert.pem" in out
    assert "ca --install" not in out
    assert platforms.TRUST_SCRIPT not in out
    assert platforms.PLAYBOOK in out
    assert platforms.ISSUE in out


def test_ca_on_linux_adds_no_unverified_note(tmp_path, capsys, host):
    pytest.importorskip("mitmproxy")
    host("linux", "linux")
    assert main(["ca", "--ca-dir", str(tmp_path / "ca")]) == 0
    out = capsys.readouterr().out
    assert "verified end to end" in out
    assert platforms.PLAYBOOK not in out


def test_ca_creates_the_ca_and_explains_the_trust_stores(tmp_path, capsys):
    pytest.importorskip("mitmproxy")
    assert main(["ca", "--ca-dir", str(tmp_path / "ca"), "--app-id", "com.example.App"]) == 0
    out = capsys.readouterr().out
    assert "mitmproxy-ca-cert.pem" in out
    assert "wx-dlh ca --install" in out
    assert (tmp_path / "ca" / "mitmproxy-ca-cert.pem").is_file()


def test_ca_keeps_using_the_ca_made_before_the_rename(tmp_path, capsys):
    pytest.importorskip("mitmproxy")
    from wx_dlh import ca

    before = ca.ensure_ca(tmp_path / "wxclip" / "ca").read_bytes()
    assert main(["ca", "--ca-dir", str(tmp_path / "wx-dlh" / "ca")]) == 0
    assert "moved the existing CA" in capsys.readouterr().err
    assert ca.cert_path(tmp_path / "wx-dlh" / "ca").read_bytes() == before


def test_proxy_dry_run_reports_the_plan_without_listening(tmp_path, capsys):
    pytest.importorskip("mitmproxy")
    code = main(
        [
            "proxy",
            "--dry-run",
            "--port",
            "18899",
            "--ca-dir",
            str(tmp_path / "ca"),
            "--capture-dir",
            str(tmp_path / "captures"),
            "--page-host",
            "channels.weixin.qq.com",
        ]
    )
    assert code == 0
    plan = json.loads(capsys.readouterr().out.split("\nCA certificate:")[0])
    assert plan["proxy"].endswith(":18899")
    assert plan["page_hosts"] == ["channels.weixin.qq.com"]
    assert plan["endpoints"]["capture"] == "/__wx-dlh/capture"
    assert plan["script_bytes"] > 1000
    assert plan["mitmproxy_options"]["connection_strategy"] == "lazy"


# -- download / decrypt / capture --------------------------------------------------------

KEY = "1234567890"
MP4_HEAD = b"\x00\x00\x00\x20ftypisom"


def strict_stdout(monkeypatch, encoding: str) -> io.BytesIO:
    data = io.BytesIO()
    stream = io.TextIOWrapper(data, encoding=encoding, errors="strict", write_through=True)
    monkeypatch.setattr(sys, "stdout", stream)
    return data


def test_cp1252_setup_accepts_stdout_without_reconfigure(monkeypatch):
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    assert main([]) == 0
    assert "wx-dlh" in stream.getvalue()


@pytest.mark.parametrize(("encoding", "quit_text"), [("cp1252", "??"), ("utf-8", "退出")])
def test_cp1252_windows_install_prints_restart_advice(tmp_path, monkeypatch, encoding, quit_text):
    data = strict_stdout(monkeypatch, encoding)
    runner = FakeRunner()

    def windows(cert, **kwargs):
        return trust.Trust(
            "windows", cert, native_windows=True, which=lambda name: name, run=runner
        )

    monkeypatch.setattr(trust.Trust, "for_this_machine", windows)
    assert main(["ca", "--install", "--system", "--ca-dir", str(tmp_path / "ca")]) == 0
    assert [call[:3] for call in runner.calls] == [
        ["certutil", "-addstore", "Root"],
        ["certutil", "-store", "Root"],
    ]
    out = data.getvalue().decode(encoding)
    assert r"installed in LocalMachine\Root (read back)" in out
    assert f"Quit WeChat completely (tray -> {quit_text}) and open it again" in out


@pytest.mark.parametrize("command", ["capture", "serve"])
@pytest.mark.parametrize(("encoding", "display"), [("cp1252", "????"), ("utf-8", "中文标题")])
def test_cp1252_download_keeps_chinese_filename(tmp_path, monkeypatch, command, encoding, display):
    data = strict_stdout(monkeypatch, encoding)
    clip = Media(url="https://example.invalid/clip", decode_key=KEY, description="中文标题")
    event = Event(kind="capture", media=(clip,))
    destinations = []

    def download(url, dest, **kwargs):
        destinations.append(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        size = dest.write_bytes(MP4_HEAD)
        return DownloadResult(dest, size, 0, size, MP4_HEAD, 0.1)

    def capture(settings, *, addon, **kwargs):
        addon.on_event(event)  # cmd_capture drains the runner when the listener returns

    def serve(settings):
        CaptureLog(settings.capture_dir).append_event(event)
        dashboard = Dashboard(settings, download=download)
        try:
            job = dashboard.start_download(clip.url)
        finally:
            dashboard.close()
        assert job.state == "done", destinations
        return 0

    monkeypatch.setattr(
        pipeline, "CaptureRunner", partial(pipeline.CaptureRunner, download=download)
    )
    monkeypatch.setattr("wx_dlh.proxy.run", capture)
    monkeypatch.setattr("wx_dlh.server.serve", serve)
    downloads = tmp_path / "downloads"
    if command == "capture":
        argv = proxy_argv("capture", tmp_path)
    else:
        argv = ["serve", "--dir", str(downloads), "--capture-dir", str(tmp_path / "captures")]
    code = main(argv)
    out = data.getvalue().decode(encoding)
    assert code == 0, (out, destinations)
    if command == "capture":
        assert "downloaded 1 file(s)" in out
    (dest,) = destinations
    assert dest.parent == downloads
    assert dest.name.startswith("中文标题-")
    assert dest.read_bytes() == MP4_HEAD
    assert dest.name.replace("中文标题", display) in out


def encrypted(plain: bytes) -> bytes:
    stream = keystream(KEY)
    return bytes(b ^ (stream[i] if i < HEAD_BYTES else 0) for i, b in enumerate(plain))


def test_decrypt_writes_a_playable_copy_next_to_the_input(tmp_path, capsys):
    src = tmp_path / "clip.bin"
    src.write_bytes(encrypted(MP4_HEAD + b"rest of it"))
    assert main(["decrypt", str(src), "--key", KEY]) == 0
    out = tmp_path / "clip-decrypted.bin"
    assert out.read_bytes().startswith(MP4_HEAD)
    assert "mp4" in capsys.readouterr().out


def test_decrypt_in_place_rewrites_the_file_itself(tmp_path):
    src = tmp_path / "clip.mp4"
    src.write_bytes(encrypted(MP4_HEAD + b"rest of it"))
    assert main(["decrypt", str(src), "--key", KEY, "--in-place"]) == 0
    assert src.read_bytes().startswith(MP4_HEAD)


def test_decrypt_exits_nonzero_when_the_head_is_not_an_mp4(tmp_path, capsys):
    src = tmp_path / "clip.bin"
    src.write_bytes(encrypted(MP4_HEAD + b"rest of it"))
    assert main(["decrypt", str(src), "--key", "999"]) == 1
    assert "wrong decode_key" in capsys.readouterr().out


def test_decrypt_reports_a_key_that_went_through_a_float(tmp_path, capsys):
    src = tmp_path / "clip.bin"
    src.write_bytes(b"whatever")
    assert main(["decrypt", str(src), "--key", "1.38e+19"]) == 1
    assert "decimal digits" in capsys.readouterr().err


def test_decrypt_refuses_two_conflicting_destinations(tmp_path, capsys):
    src = tmp_path / "clip.bin"
    src.write_bytes(b"whatever")
    assert main(["decrypt", str(src), "-k", KEY, "--in-place", "-o", str(tmp_path / "x")]) == 1
    assert "different things" in capsys.readouterr().err


def test_decrypt_says_so_when_the_file_is_missing(tmp_path, capsys):
    assert main(["decrypt", str(tmp_path / "nope.mp4"), "-k", KEY]) == 1
    assert "not a file" in capsys.readouterr().err


def write_capture_log(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / "captures-20260911-120000.jsonl"
    log.write_text(
        json.dumps(
            {
                "kind": "capture",
                "media": [
                    {
                        "url": "https://finder.video.qq.com/251/clip0",
                        "url_token": "?token=0",
                        "decode_key": KEY,
                        "file_size": 4_000_000,
                    }
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return log


@pytest.fixture
def download_calls(monkeypatch):
    calls = []

    def download(url, dest, *, decode_key, expected_size, **kwargs):
        calls.append((url, decode_key, expected_size))
        return DownloadResult(dest, len(MP4_HEAD), 0, len(MP4_HEAD), MP4_HEAD, 0.1)

    monkeypatch.setattr("wx_dlh.downloader.download", download)
    return calls


@pytest.mark.parametrize("truncated", [False, True], ids=["complete", "truncated-utf8"])
def test_download_list_shows_what_was_captured(tmp_path, capsys, truncated):
    captures = tmp_path / "captures"
    log = write_capture_log(captures)
    if truncated:
        with log.open("ab") as stream:
            stream.write(b'{"description":"' + "汉".encode()[:2])
    assert main(["download", "--list", "--capture-dir", str(captures)]) == 0
    header, row = capsys.readouterr().out.splitlines()
    assert header.startswith("1 media entries")
    assert row.startswith("  [0]") and KEY in row and "3.8 MiB" in row


@pytest.mark.parametrize("damaged", [False, True], ids=["complete", "damaged"])
def test_download_list_keeps_duplicate_indices_across_bad_lines(
    tmp_path, capsys, download_calls, damaged
):
    url = "https://example.test/clip"
    first = {"url": url, "url_token": "?first", "decode_key": KEY, "file_size": 10}
    second = {"url": url, "url_token": "?second", "decode_key": "456", "file_size": 20}
    log = tmp_path / "captures-1.jsonl"
    with log.open("wb") as stream:
        stream.write(json.dumps({"media": [first]}).encode() + b"\n")
        if damaged:
            stream.write(b'{"media":[{"url":"bad\xff","decode_key":"7"}]}\n{broken\n\n[]\n')
        stream.write(json.dumps({"media": [second]}).encode() + b"\n")

    args = ["download", "--capture-dir", str(tmp_path)]
    assert main([*args, "--list"]) == 0
    header, a, b = capsys.readouterr().out.splitlines()
    assert header.startswith("2 media entries")
    assert a.startswith("  [0]") and f"{KEY}  {url}" in a
    assert b.startswith("  [1]") and f"456  {url}" in b
    assert main([*args, "--from-capture", "--index", "1"]) == 0
    assert download_calls == [(url + "?second", "456", 20)]


def test_download_list_capture_time_keeps_repeated_entries_in_index_order(
    tmp_path, capsys, download_calls
):
    older = write_capture_log(tmp_path)
    os.utime(older, (1, 1))  # The older file has the later name.
    log = tmp_path / "captures-20260102-030405.jsonl"
    a = {
        "url": "https://example.test/a/" + "x" * 60,
        "url_token": "?first",
        "decode_key": "13835058055282163712",
        "file_size": 4_000_000,
    }
    b = {"url": "https://example.test/b", "decode_key": KEY, "file_size": 42}
    page = {
        "received_at": "2026-01-02T03:04:05+00:00",
        "api": "finderH5ExtTransfer",
        "media": [a, {"decode_key": KEY}, b],
    }
    worker = {
        "received_at": "2026-01-02T03:04:06+00:00",
        "api": "decrypt-worker:CUT",
        "media": [a | {"url_token": "?second"}],
    }
    log.write_text(json.dumps(page) + "\n" + json.dumps(worker) + "\n", encoding="utf-8")
    args = ["download", "--capture-dir", str(tmp_path)]
    assert main([*args, "--list"]) == 0
    prefix = f"{a['decode_key']}  {a['url'][:70]}"
    assert capsys.readouterr().out.splitlines() == [
        f"3 media entries with a decode_key in {log}",
        f"  [0]      3.8 MiB  {prefix}  captured 2026-01-02 03:04:05 UTC",
        f"  [1]         42 B  {KEY}  {b['url']}  captured 2026-01-02 03:04:05 UTC",
        f"  [2]      3.8 MiB  {prefix}  captured 2026-01-02 03:04:06 UTC",
    ]

    assert main([*args, "--from-capture", "--index", "2"]) == 0
    assert download_calls == [(a["url"] + "?second", a["decode_key"], 4_000_000)]


def test_download_list_keeps_indexes_for_unknown_capture_time(tmp_path, capsys):
    log = write_capture_log(tmp_path)  # missing received_at
    bad = {"url": "https://example.test/bad", "decode_key": "invalid"}
    valid = {"url": "https://example.test/b", "decode_key": KEY}
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"received_at": "bad", "media": [bad, valid]}) + "\n")
    assert main(["download", "--list", "--capture-dir", str(tmp_path)]) == 0
    header, first, second = capsys.readouterr().out.splitlines()
    assert header.startswith("2 media entries")
    assert first.startswith("  [0]") and first.endswith("  capture time unknown")
    assert second == f"  [1] size unknown  {KEY}  {valid['url']}  capture time unknown"


def test_download_needs_something_to_download(capsys):
    assert main(["download"]) == 1
    assert "nothing to download" in capsys.readouterr().err


def test_download_will_not_take_a_url_and_a_capture_at_once(tmp_path, capsys):
    assert main(["download", "https://x/y", "--from-capture"]) == 1
    assert "not both" in capsys.readouterr().err


def test_download_without_a_key_refuses_to_produce_an_unplayable_file(capsys):
    assert main(["download", "https://finder.video.qq.com/251/clip0"]) == 1
    assert "--no-decrypt" in capsys.readouterr().err


@pytest.mark.parametrize("option", ["--list", "--from-capture"])
@pytest.mark.parametrize(
    ("error", "reason"),
    [(PermissionError, "permission denied"), (FileNotFoundError, "file disappeared")],
)
def test_cli_reports_unreadable_selected_capture_log(
    tmp_path, capsys, monkeypatch, download_calls, option, error, reason
):
    older = write_capture_log(tmp_path)
    newest = tmp_path / "captures-latest.jsonl"
    newest.write_bytes(older.read_bytes())
    os.utime(older, (1, 1))
    os.utime(newest, (2, 2))
    original_open = Path.open

    def open_log(path, *args, **kwargs):
        if path == newest:
            raise error(reason)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_log)
    assert main(["download", option, "--capture-dir", str(tmp_path)]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "read" in output.err and str(newest) in output.err and reason in output.err
    assert "Traceback" not in output.err and "--index" not in output.err
    assert "no captures-*.jsonl" not in output.err
    assert download_calls == []


@pytest.mark.parametrize("directory", ["empty", "missing"])
def test_download_says_where_it_looked_for_captures(tmp_path, capsys, download_calls, directory):
    captures = tmp_path if directory == "empty" else tmp_path / "none"
    assert main(["download", "--from-capture", "--capture-dir", str(captures)]) == 1
    output = capsys.readouterr()
    assert "no captures-*.jsonl" in output.err
    assert output.out == ""
    assert download_calls == []


def test_download_rejects_an_index_the_log_does_not_have(tmp_path, capsys):
    captures = tmp_path / "captures"
    write_capture_log(captures)
    assert main(["download", "--from-capture", "--index", "7", "--capture-dir", str(captures)]) == 1
    assert "holds 1 entries" in capsys.readouterr().err


def test_capture_dry_run_reports_the_plan_without_listening(tmp_path, capsys):
    pytest.importorskip("mitmproxy")
    code = main(
        [
            "capture",
            "--dry-run",
            "--port",
            "18898",
            "--ca-dir",
            str(tmp_path / "ca"),
            "--capture-dir",
            str(tmp_path / "captures"),
            "--dir",
            str(tmp_path / "downloads"),
            "--max-size",
            "200m",
        ]
    )
    assert code == 0
    plan = json.loads(capsys.readouterr().out.split("\nCA certificate:")[0])
    assert plan["proxy"].endswith(":18898")
    assert plan["endpoints"]["capture"] == "/__wx-dlh/capture"


def test_capture_rejects_a_max_size_that_is_not_a_size(tmp_path, capsys):
    assert main(["capture", "--max-size", "loads", "--ca-dir", str(tmp_path / "ca")]) == 1
    assert "not a size" in capsys.readouterr().err


# -- serve -------------------------------------------------------------------------------


def test_serve_keeps_the_panel_and_the_proxy_on_separate_ports():
    """The panel only reports the proxy's status; they are two processes."""
    args = build_parser().parse_args(["serve", "--port", "18080", "--proxy-port", "18899"])
    assert (args.port, args.proxy_port) == (18080, 18899)


def test_serve_reports_a_port_it_cannot_have(capsys):
    import socket

    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        port = taken.getsockname()[1]
        assert main(["serve", "--host", "127.0.0.1", "--port", str(port)]) == 1
    assert "cannot listen" in capsys.readouterr().err


# -- M3: post-processing ------------------------------------------------------------------


@pytest.mark.parametrize("command", ["shots", "extract", "summarize", "process"])
def test_m3_commands_are_wired_up(command):
    assert command not in PLANNED
    assert build_parser().parse_args([command, "x"]).command == command


@pytest.mark.parametrize(
    ("duration", "picture", "last", "every", "expected"),
    [
        # 30 and 60 silent frames at 30000/1001 fps, then 25 fps with longer audio.
        pytest.param(1.001, 1.001, 0.967633, None, [0, 0.242, 0.726], id="silent30"),
        pytest.param(2.002, 2.002, 1.968633, None, [0, 1, 1.484], id="silent60"),
        pytest.param(1.05, 1, 0.960, None, [0, 0.24, 0.72], id="audio1"),
        pytest.param(2.05, 2, 1.960, None, [0, 1, 1.48], id="audio2"),
        pytest.param(20, 10, 9.960, None, [0, 1, 2, 5.98], id="static10"),
        pytest.param(10.05, 10, 9.960, 5, [0, 5], id="interval10"),
        pytest.param(1.001, 1.001, 0.967633, 0.967, [0, 0.967], id="below"),
        pytest.param(1.001, 1.001, 0.967633, 0.968, [0], id="above"),
        pytest.param(1.001, 1.001, 0.967633, 0.967633, [0], id="rounds-past"),
        pytest.param(1.04, 1.04, 1, 1, [0, 1], id="exact"),
        pytest.param(
            2.05, 2, 1.96, 0.28, [0, 0.28, 0.56, 0.84, 1.12, 1.4, 1.68, 1.96], id="exact-tick"
        ),
        pytest.param(120, 120, 119.960, 5, list(range(0, 120, 5)), id="uncapped"),
        pytest.param(1.05, 0.04, 0, None, [0], id="single-frame"),
    ],
)
def test_shots_stays_on_picture(
    video, tmp_path, ffmpeg, monkeypatch, duration, picture, last, every, expected
):
    static_video(ffmpeg, duration, picture, last)
    monkeypatch.setattr("subprocess.run", ffmpeg)
    root = tmp_path / "out"
    options = [] if every is None else ["--every", str(every)]
    assert main(["shots", str(video), "--out", str(root), *options]) == 0

    directory = root / video.stem
    saved = json.loads((directory / "shots.json").read_text(encoding="utf-8"))
    assert saved["duration"] == duration
    assert saved["strategy"] == ("even" if every is None else "interval")
    grabs = ffmpeg.calls_matching("-frames:v")
    seeks = [float(call[call.index("-ss") + 1]) for call in grabs]
    assert seeks == [s["time"] for s in saved["shots"]] == expected
    assert seeks == sorted(set(seeks)) and max(seeks) <= last
    assert sorted(directory.glob("*.jpg")) == [directory / s["file"] for s in saved["shots"]]
    if every is not None:
        assert not ffmpeg.calls_matching("metadata=print")

    primary, tail = ffmpeg.calls_matching("ffprobe")
    assert "-show_streams" in primary
    assert tail[tail.index("-select_streams") + 1] == "v:0"
    assert "-show_frames" in tail and "-count_packets" in tail
    assert tail[tail.index("-show_entries") + 1] == (
        "frame=best_effort_timestamp_time:stream=nb_read_packets"
    )
    start, cap = tail[tail.index("-read_intervals") + 1].split("%+#")
    assert float(start) == pytest.approx(max(0, picture - 2))
    assert cap == "512"
    assert ffmpeg.timeouts[ffmpeg.calls.index(tail)] == 5


@pytest.mark.parametrize(
    ("command", "response", "diagnostic"),
    [
        ("-show_streams", "corrupt", "could not parse ffprobe"),
        (
            "metadata=print",
            subprocess.CompletedProcess([], 1, "", "detection failed"),
            "detection failed",
        ),
        ("-frames:v", subprocess.CompletedProcess([], 1, "", "grab failed"), "grab failed"),
        ("-frames:v", "", "wrote no still"),
    ],
    ids=["probe", "detection", "grab", "no-file"],
)
def test_shots_reports_required_failures(
    video, tmp_path, ffmpeg, monkeypatch, capsys, command, response, diagnostic
):
    ffmpeg.rules.insert(0, (command, response))
    monkeypatch.setattr("subprocess.run", ffmpeg)
    root = tmp_path / "out"
    assert main(["shots", str(video), "--out", str(root)]) != 0
    assert diagnostic in capsys.readouterr().err
    assert not (root / video.stem / "shots.json").exists()


def test_shots_reports_a_failed_grab_after_tail_fallback(
    video, tmp_path, ffmpeg, monkeypatch, capsys
):
    static_video(ffmpeg, 20, 10, 9.96)
    ffmpeg.rules.insert(0, ("-show_frames", ""))
    monkeypatch.setattr("subprocess.run", ffmpeg)
    root = tmp_path / "out"
    assert main(["shots", str(video), "--out", str(root)]) != 0
    assert "seek 11.0 past 9.96" in capsys.readouterr().err
    assert not (root / video.stem / "shots.json").exists()


def test_extract_check_reports_the_ocr_setup(monkeypatch, capsys):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/tesseract")
    monkeypatch.setattr(
        "wx_dlh.extract.run_tool", lambda *a, **kw: "List of languages (2):\nchi_sim\neng\n"
    )
    assert main(["extract", "--check"]) == 0
    assert "is ready" in capsys.readouterr().out


def test_extract_without_a_target_says_what_it_wants(capsys):
    assert main(["extract"]) == 1
    assert "give a video or a directory" in capsys.readouterr().err


def test_summarize_without_a_target_says_what_it_wants(capsys):
    assert main(["summarize"]) == 1
    assert "give a video or a directory" in capsys.readouterr().err


def test_a_target_that_does_not_exist_is_reported(tmp_path, capsys):
    assert main(["extract", str(tmp_path / "nope.mp4")]) == 1
    assert "neither a file nor a directory" in capsys.readouterr().err


def test_a_directory_without_a_manifest_is_reported(tmp_path, capsys):
    assert main(["extract", str(tmp_path)]) == 1
    assert "no shots.json" in capsys.readouterr().err


def test_summarize_can_take_a_text_file_on_its_own(tmp_path, monkeypatch, capsys):
    """For working on the prompt without a video anywhere near it."""
    transcript = tmp_path / "text.txt"
    transcript.write_text("价值 15999 元视觉效果\n", encoding="utf-8")
    monkeypatch.setattr(
        "wx_dlh.summarize.post_messages",
        lambda body, **kw: {
            "model": "claude-opus-5",
            "content": [{"type": "text", "text": "## 一句话概要\n\n讲了一个开源项目。"}],
            "usage": {"input_tokens": 10, "output_tokens": 20},
        },
    )
    assert main(["summarize", "--text", str(transcript)]) == 0
    assert (tmp_path / "summary.md").is_file()
    assert "claude-opus-5" in capsys.readouterr().out


@pytest.mark.parametrize("text", ["价值 15999 元视觉效果\n开发者直接开源了\n", ""])
def test_summarize_dry_run_prints_the_request_and_calls_nothing(
    tmp_path, monkeypatch, capsys, text
):
    transcript = tmp_path / "text.txt"
    transcript.write_text(text, encoding="utf-8")

    def forbidden(*a, **kw):  # pragma: no cover - must not be reached
        raise AssertionError("--dry-run must not call the API")

    monkeypatch.setattr("wx_dlh.summarize.post_messages", forbidden)
    assert main(["summarize", "--text", str(transcript), "--dry-run"]) == 0

    body = json.loads(capsys.readouterr().out)
    assert body["model"] == "claude-opus-5"
    assert body["output_config"]["effort"] == "medium"
    content = body["messages"][0]["content"]
    assert all(block["type"] == "text" for block in content)
    assert (text.strip() or "（没有识别到文字）") in content[0]["text"]
    assert not (tmp_path / "summary.md").exists()


def test_summarize_directory_dry_run_with_zero_images_uses_deduplicated_text(
    video, tmp_path, ffmpeg, monkeypatch, capsys
):
    from wx_dlh import extract, frames, media

    directory = tmp_path / "processed"
    shots = frames.take_shots(video, directory, run=ffmpeg)
    frames.write_manifest(shots)
    ffmpeg.rules.append(("tesseract", "重复的标题\n"))
    extract.write_text(extract.extract_text(shots, run=ffmpeg), directory)
    monkeypatch.setattr("wx_dlh.__main__.probe", lambda path: media.probe(path, run=ffmpeg))
    monkeypatch.setattr("wx_dlh.summarize.post_messages", lambda *a, **kw: pytest.fail("API call"))

    assert main(["summarize", str(directory), "--max-images", "0", "--dry-run"]) == 0
    output = capsys.readouterr().out
    # Reuse notices for shots.json and text.json precede the request.
    body = json.loads(output[output.index("{") :])
    content = body["messages"][0]["content"]
    assert all(block["type"] == "text" for block in content)
    assert sum(block["text"].count("重复的标题") for block in content) == 1
    assert not (directory / "summary.md").exists()


def test_summarize_without_credentials_says_what_to_set(tmp_path, monkeypatch, capsys):
    transcript = tmp_path / "text.txt"
    transcript.write_text("有文字\n", encoding="utf-8")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)  # so a real .env cannot leak in
    assert main(["summarize", "--text", str(transcript)]) == 1
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_the_dry_run_redacts_the_image_blobs():
    """Four base64 jpegs would bury the prompt that --dry-run exists to show."""
    from wx_dlh.__main__ import _redact

    body = {
        "messages": [
            {
                "content": [
                    {"type": "text", "text": "keep me"},
                    {"type": "image", "source": {"type": "base64", "data": "A" * 5000}},
                ]
            }
        ]
    }
    shown = _redact(body)
    assert shown["messages"][0]["content"][0]["text"] == "keep me"
    assert shown["messages"][0]["content"][1]["source"]["data"] == "<5000 base64 chars>"
    assert body["messages"][0]["content"][1]["source"]["data"] == "A" * 5000  # not mutated


def test_shot_width_zero_means_native_size():
    from wx_dlh.__main__ import _shot_kwargs

    args = build_parser().parse_args(["shots", "v.mp4", "--shot-width", "0"])
    assert _shot_kwargs(args)["width"] is None


def test_summarize_writes_where_out_says(tmp_path, monkeypatch):
    """Without --out the summary lands beside the text file, which would drop output into
    the read-only fixtures in evals/summarize/."""
    transcript = tmp_path / "text.txt"
    transcript.write_text("价值 15999 元视觉效果\n", encoding="utf-8")
    monkeypatch.setattr(
        "wx_dlh.summarize.post_messages",
        lambda body, **kw: {
            "model": "claude-opus-5",
            "content": [{"type": "text", "text": "## 一句话概要\n\n讲了一个开源项目。"}],
            "usage": {"input_tokens": 10, "output_tokens": 20},
        },
    )
    out = tmp_path / "runs"
    assert main(["summarize", "--text", str(transcript), "--out", str(out)]) == 0
    assert (out / "summary.md").is_file()
    assert not (tmp_path / "summary.md").exists()


@pytest.mark.parametrize(
    "mode", ["direct", "bad", "raw", "saved-raw", "override", "working-override", "transport"]
)
def test_preload_recovery_controls(tmp_path, monkeypatch, capsys, mode):
    media = {
        "url": "https://cdn.invalid/a?encfilekey=private-query",
        "url_token": "&token=private-token",
        "decode_key": "13835058055282163713",
    }
    url = media["url"] + media["url_token"]
    (tmp_path / "captures-1.jsonl").write_text(json.dumps({"media": [media]}) + "\n")
    original = MP4_HEAD if mode != "bad" else b"missing signature"
    body = encrypted(original)
    dest = tmp_path / "clip.mp4"
    requests = []
    lookups = []
    glob = Path.glob

    def track(path, pattern):
        if pattern.startswith("traffic-"):
            lookups.append(path)
        return glob(path, pattern)

    def serve(opener, request, timeout):
        requests.append((request.full_url, request.get_header("Range")))
        if mode == "transport":
            raise TimeoutError(f"{url} {media['decode_key']}")
        response = io.BytesIO(body)
        response.headers = {"content-length": str(len(body))}
        response.status = 200
        return response

    monkeypatch.setattr(Path, "glob", track)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", serve)
    args = ["download", "--out", str(dest), "--capture-dir", str(tmp_path)]
    args += [url] if mode in ("direct", "bad", "raw") else ["--from-capture"]
    if mode in ("raw", "saved-raw"):
        args += ["--no-decrypt"]
    elif mode != "transport":
        args += ["--key", "42" if mode == "override" else KEY]

    assert main(args) == (1 if mode in ("bad", "override", "transport") else 0)
    assert requests == [(url, None)] and not lookups
    if mode in ("bad", "override", "transport"):
        assert not dest.exists()
    else:
        assert dest.read_bytes() == (body if mode in ("raw", "saved-raw") else original)
    out, err = capsys.readouterr()
    if mode == "bad":
        assert "MP4" in err and "supplied" in err and "key" in err
        assert str(dest) in err
        assert "Wrote" not in out + err
    if mode in ("override", "transport"):
        assert "not downloaded" in err
        assert ("Try playing" in err) == (mode == "override")
    assert all(
        secret not in out + err
        for secret in ("private-query", "private-token", media["decode_key"], KEY)
    )


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize(
    ("kind", "proxied", "reason"),
    [
        ("tunnel-407", True, "outbound proxy tunnel failed (HTTP 407)"),
        ("tunnel-403", True, "outbound proxy tunnel failed (HTTP 403)"),
        ("tunnel-502", True, "outbound proxy tunnel failed (HTTP 502)"),
        ("tunnel-504", True, "outbound proxy tunnel failed (HTTP 504)"),
        ("auth", True, "outbound proxy"),
        ("refused", True, "outbound proxy refused"),
        pytest.param("refused", False, "could not reach the media server", id="direct-refused"),
        ("dns", True, "resolve the outbound proxy name. Check WX_DLH_OUTBOUND_PROXY"),
        ("dns", False, "resolve the server name. Check DNS"),
        ("cert", True, "certificate"),
        ("timeout", True, "timed out"),
        ("reset", True, "Network transfer interrupted"),
        ("incomplete", True, "Network transfer interrupted"),
        ("eof", True, "Network transfer interrupted"),
    ],
)
def test_preload_recovery_transport_advice(
    tmp_path, monkeypatch, capsys, saved, kind, proxied, reason
):
    media = Media(
        url="https://private.invalid/media?encfilekey=secret-query",
        url_token="&token=secret-token",
        decode_key=KEY,
    )
    CaptureLog(tmp_path).append_event(Event(kind="capture", media=(media,)))
    dest = tmp_path / "clip.mp4"
    part = tmp_path / "clip.mp4.part"
    raw = f"exception-secret {media.download_url} {KEY}"
    interrupted = kind in ("reset", "incomplete", "eof")
    plain = MP4_HEAD + bytes(400)

    class Interrupted(io.BytesIO):
        status = code = 200
        msg = "OK"
        headers = {"content-length": str(len(plain) + 1)}

        def info(self):
            return self.headers

        def read(self, size):
            chunk = super().read(size)
            if not chunk and kind == "reset":
                raise ConnectionResetError(raw)
            if not chunk and kind == "incomplete":
                raise http.client.IncompleteRead(raw.encode())
            return chunk

    def serve(handler, http_class, request, **kwargs):
        assert request.host == ("proxy.invalid:8080" if proxied else "private.invalid")
        if interrupted:
            return Interrupted(encrypted(plain))
        if kind == "auth":
            raise urllib.error.HTTPError(request.full_url, 407, raw, {}, None)
        if kind.startswith("tunnel-"):
            status = kind.removeprefix("tunnel-")
            raise urllib.error.URLError(OSError(f"Tunnel connection failed: {status} {raw}"))
        raise urllib.error.URLError(
            {
                "refused": ConnectionRefusedError(raw),
                "dns": socket.gaierror(raw),
                "cert": ssl.SSLCertVerificationError(raw),
                "timeout": TimeoutError(raw),
            }[kind]
        )

    if proxied:
        monkeypatch.setenv("WX_DLH_OUTBOUND_PROXY", "http://proxy.invalid:8080")
    else:
        monkeypatch.delenv("WX_DLH_OUTBOUND_PROXY", raising=False)
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", serve)
    monkeypatch.setattr(pipeline, "_history_links", lambda *_: pytest.fail("unexpected lookup"))
    source = (
        ["--from-capture", "--capture-dir", str(tmp_path)]
        if saved
        else [media.download_url, "--key", KEY]
    )
    assert main(["download", *source, "--out", str(dest)]) == 1
    out, err = capsys.readouterr()
    assert reason in err and "Try playing" not in err and "expired" not in err
    if not proxied:
        assert "proxy" not in err.lower()
    if kind.startswith("tunnel-"):
        assert "refused" not in err
        assert ("could not reach the media server" in err) == (kind in ("tunnel-502", "tunnel-504"))
    for secret in (
        "https://",
        "private.invalid",
        "secret-query",
        "secret-token",
        KEY,
        "exception-secret",
        "proxy.invalid",
    ):
        assert secret not in out + err
    assert not dest.exists() and part.exists() == interrupted
    if interrupted:
        assert part.read_bytes() == plain
        assert "The .part file was kept." in err
        assert "same command" not in err and "--no-resume" not in err
