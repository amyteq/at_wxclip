"""The addon, driven by stand-in flows so no proxy has to run.

Only the mitmproxy `Response.make` factory is faked; the handlers see the same attribute
names mitmproxy hands them.
"""

import gzip
import json
import re
from datetime import datetime
from types import SimpleNamespace

import pytest

from wx_dlh import inject
from wx_dlh.capture import CaptureLog
from wx_dlh.config import Settings
from wx_dlh.pipeline import media_from_log
from wx_dlh.proxy import (
    DEFAULT_IGNORE_HOSTS,
    DEFAULT_STREAM_LARGE_BODIES,
    WxDlhAddon,
    build_addon,
    proxy_options,
)

CAPTURE_BODY = json.dumps(
    {
        "kind": "capture",
        "api": "getVideoInfo",
        "err_msg": "finderH5ExtTransfer:ok",
        "media": [
            {
                "url": "https://finder.video.qq.com/x",
                "url_token": "?token=1",
                "decode_key": "13835058055282163712",
                "decode_key_json_type": "string",
                "file_size": 4194304,
            }
        ],
    }
).encode()


def make_response(status_code=200, content=b"", headers=None):
    return SimpleNamespace(status_code=status_code, content=content, headers=dict(headers or {}))


class FakeFlow:
    """Enough of a mitmproxy flow for the handlers under test."""

    def __init__(self, *, host, path="/", method="GET", body=b"", response=None, headers=None):
        self.request = SimpleNamespace(
            method=method,
            path=path,
            pretty_host=host,
            headers=dict(headers or {}),
            get_content=lambda: body,
        )
        self.response = response
        self.error = None


def html_flow(
    host="channels.weixin.qq.com", path="/web/pages/feed", html="<body>page</body>", **kw
):
    headers = {"content-type": "text/html; charset=utf-8"} | kw.pop("headers", {})
    response = SimpleNamespace(status_code=kw.pop("status_code", 200), headers=headers, text=html)
    return FakeFlow(host=host, path=path, response=response)


@pytest.fixture
def addon(tmp_path):
    return WxDlhAddon(
        script="/* hook */",
        worker_hook="/* worker hook */;",
        capture_log=CaptureLog(tmp_path, "captures"),
        traffic_log=CaptureLog(tmp_path, "traffic"),
        page_dir=tmp_path / "pages",
        echo=lambda line: None,
        response_factory=make_response,
    )


def test_serves_the_hook_script_without_going_upstream(addon):
    flow = FakeFlow(host="channels.weixin.qq.com", path=inject.SCRIPT_PATH)
    addon.request(flow)
    assert flow.response.status_code == 200
    assert flow.response.content == "/* hook */"
    assert "javascript" in flow.response.headers["content-type"]
    assert flow.is_wx_dlh is True


def test_answers_the_ping_path_on_any_host(addon):
    flow = FakeFlow(host="example.com", path=inject.PING_PATH)
    addon.request(flow)
    assert flow.response.status_code == 200
    assert "wx-dlh" in flow.response.content


def test_takes_a_capture_and_logs_it(addon):
    flow = FakeFlow(
        host="channels.weixin.qq.com",
        path=inject.CAPTURE_PATH,
        method="POST",
        body=CAPTURE_BODY,
    )
    addon.request(flow)
    assert flow.response.status_code == 204
    assert addon.stats.events == 1
    assert addon.stats.captures == 1
    record = json.loads(addon.capture_log.path.read_text(encoding="utf-8").splitlines()[0])
    assert record["media"][0]["decode_key"] == "13835058055282163712"


def worker_skip_flow(**fields):
    body = {"kind": "worker_skip", "reason": "invalid_seed", "count": 2, **fields}
    return FakeFlow(
        host="res.wx.qq.com",
        path=inject.CAPTURE_PATH,
        method="POST",
        body=json.dumps(body).encode(),
        headers={"user-agent": "private-client"},
    )


def test_worker_skip_is_one_event_without_live_or_logged_media(addon):
    lines, events = [], []
    addon.echo = lines.append
    addon.on_event = events.append
    flow = worker_skip_flow()
    addon.request(flow)
    addon.response(flow)
    assert flow.response.status_code == 204
    assert addon.stats.events == 1
    assert addon.stats.captures == 0
    assert lines == ["[worker_skip] reason=invalid_seed count=2"]
    (event,) = events
    assert event.captures == ()
    assert event.received_at
    record = json.loads(addon.capture_log.path.read_text(encoding="utf-8"))
    assert record == {
        "received_at": event.received_at,
        "kind": "worker_skip",
        "payload": {"reason": "invalid_seed", "count": 2},
    }
    assert media_from_log([record], only_valid=False) == []
    assert not addon.traffic_log.path.exists()


@pytest.mark.parametrize(
    "fields",
    [
        {"reason": "private-message"},
        {"count": 0},
        {"count": True},
        {"count": "2"},
        {"media": json.loads(CAPTURE_BODY)["media"]},
    ],
)
def test_bad_worker_skip_is_never_logged_or_echoed(addon, fields):
    lines, events = [], []
    addon.echo = lines.append
    addon.on_event = events.append
    flow = worker_skip_flow(**fields)
    addon.request(flow)
    addon.response(flow)
    assert flow.response.status_code == 400
    assert flow.response.content == "invalid worker_skip payload\n"
    assert lines == ["!! bad capture payload from res.wx.qq.com: invalid worker_skip payload"]
    assert addon.stats.events == addon.stats.captures == 0
    assert events == []
    assert not addon.capture_log.path.exists()
    assert not addon.traffic_log.path.exists()


def test_a_capture_preflight_is_answered_without_parsing(addon):
    flow = FakeFlow(host="channels.weixin.qq.com", path=inject.CAPTURE_PATH, method="OPTIONS")
    addon.request(flow)
    assert flow.response.status_code == 204
    assert addon.stats.events == 0


def test_a_malformed_capture_is_rejected_not_crashed(addon):
    lines = []
    addon.echo = lines.append
    flow = FakeFlow(
        host="channels.weixin.qq.com", path=inject.CAPTURE_PATH, method="POST", body=b"{oops"
    )
    addon.request(flow)
    assert flow.response.status_code == 400
    assert addon.stats.events == 0
    assert any("bad capture payload" in line for line in lines)


def test_a_key_that_lost_precision_is_called_out(addon):
    lines = []
    addon.echo = lines.append
    body = json.dumps({"kind": "capture", "media": [{"url": "u", "decode_key": "1.38e+19"}]})
    flow = FakeFlow(
        host="channels.weixin.qq.com",
        path=inject.CAPTURE_PATH,
        method="POST",
        body=body.encode(),
    )
    addon.request(flow)
    assert any("not a plain digit string" in line for line in lines)


def test_other_requests_are_left_alone(addon):
    flow = FakeFlow(host="channels.weixin.qq.com", path="/web/pages/feed")
    addon.request(flow)
    assert flow.response is None


def test_injects_into_channels_html_and_drops_the_csp(addon):
    flow = html_flow(headers={"content-security-policy": "script-src 'none'"})
    addon.response(flow)
    assert inject.MARKER in flow.response.text
    assert "content-security-policy" not in flow.response.headers
    assert addon.stats.injected == 1
    assert addon.stats.html_hosts == {"channels.weixin.qq.com": 1}


def test_saves_the_page_as_it_arrived(addon):
    addon.response(html_flow(html="<body>original</body>"))
    saved = list((addon.page_dir).glob("*.html"))
    assert len(saved) == 1
    assert saved[0].read_text(encoding="utf-8") == "<body>original</body>"


def test_does_not_inject_twice_into_an_already_injected_page(addon):
    flow = html_flow(html=inject.inject_html("<body>page</body>"))
    addon.response(flow)
    assert flow.response.text.count(inject.MARKER) == 1
    assert addon.stats.injected == 0


@pytest.mark.parametrize(
    "flow",
    [
        html_flow(host="res.wx.qq.com"),
        html_flow(headers={"content-type": "application/json"}),
        html_flow(status_code=404),
    ],
)
def test_leaves_everything_else_untouched(addon, flow):
    original = flow.response.text
    addon.response(flow)
    assert flow.response.text == original
    assert addon.stats.injected == 0


def test_every_flow_lands_in_the_traffic_log(addon):
    addon.response(html_flow())
    addon.response(html_flow(host="res.wx.qq.com", path="/a.js"))
    records = [
        json.loads(line) for line in addon.traffic_log.path.read_text(encoding="utf-8").splitlines()
    ]
    assert [r["host"] for r in records] == ["channels.weixin.qq.com", "res.wx.qq.com"]
    assert [r["injected"] for r in records] == [True, False]
    assert addon.stats.flows == 2


def test_a_flow_error_is_recorded(addon):
    flow = FakeFlow(host="long.weixin.qq.com", path="/")
    flow.error = "connection killed"
    addon.error(flow)
    record = json.loads(addon.traffic_log.path.read_text(encoding="utf-8").splitlines()[0])
    assert record["kind"] == "error"
    assert record["error"] == "connection killed"
    assert addon.stats.errors == 1


@pytest.mark.parametrize(
    ("address", "sni", "host"),
    [
        (("res.wx.qq.com", 443), "channels.weixin.qq.com", "res.wx.qq.com"),
        ("channels.weixin.qq.com", "res.wx.qq.com", "channels.weixin.qq.com"),
        (None, "res.wx.qq.com", "res.wx.qq.com"),
        (None, None, "?"),
    ],
)
def test_each_client_handshake_failure_is_logged_and_reported_by_host(addon, address, sni, host):
    lines = []
    addon.echo = lines.append
    context = SimpleNamespace(server=SimpleNamespace(address=address))
    errors = (
        ("connection reset", "connection reset"),
        (None, "client rejected the TLS handshake"),
    )
    for count, (error, expected_error) in enumerate(errors, start=1):
        conn = SimpleNamespace(error=error, sni=sni)
        addon.tls_failed_client(SimpleNamespace(conn=conn, context=context))

        rows = addon.traffic_log.path.read_text(encoding="utf-8").splitlines()
        assert addon.stats.errors == count
        assert len(rows) == len(lines) == count
        record = json.loads(rows[-1])
        assert datetime.fromisoformat(record.pop("at")).tzinfo is not None
        assert record == {"kind": "tls_failed_client", "host": host, "error": expected_error}
        assert lines[-1].startswith(f"!! TLS refused by the client for {host}: {expected_error}")
        assert "Ignore only if the same host later recovers" in lines[-1]
        assert "If failures persist, check CA trust" in lines[-1]


@pytest.mark.parametrize(
    "host",
    [
        # what this machine's client actually talks to, observed 2026-09-11
        "sgshort.wechat.com:80",
        "sgminorshort.wechat.com:80",
        "dns.wechat.com:443",
        # and the reference implementation's world
        "short.weixin.qq.com:80",
        "long.weixin.qq.com:443",
        "minorshort.weixin.qq.com:80",
    ],
)
def test_wechat_transport_hosts_are_left_alone_by_default(host):
    """mmtls is not TLS and it carries login; intercepting it buys nothing."""
    assert any(re.search(pattern, host) for pattern in DEFAULT_IGNORE_HOSTS)


@pytest.mark.parametrize(
    "host",
    [
        "channels.weixin.qq.com:443",  # the page we must inject into
        "finder.video.qq.com:443",  # the media we must capture
        "res.wx.qq.com:443",
        "wx.qlogo.cn:443",
        "mmhead.c2c.wechat.com:443",
    ],
)
def test_the_hosts_we_need_are_still_intercepted(host):
    assert not any(re.search(pattern, host) for pattern in DEFAULT_IGNORE_HOSTS)


def test_media_sized_bodies_are_not_buffered(tmp_path):
    """A buffered media response stalls playback; HTML stays small enough to rewrite."""
    options = proxy_options(Settings(ca_dir=tmp_path), save_flows=False)
    assert options["stream_large_bodies"] == DEFAULT_STREAM_LARGE_BODIES
    off = proxy_options(Settings(ca_dir=tmp_path), save_flows=False, stream_large_bodies=None)
    assert off["stream_large_bodies"] is None


def test_options_keep_mitmproxy_from_dialing_out_for_our_own_endpoints(tmp_path):
    settings = Settings(proxy_host="127.0.0.1", proxy_port=8899, ca_dir=tmp_path / "ca")
    options = proxy_options(settings, save_flows=False)
    assert options["connection_strategy"] == "lazy"
    assert options["listen_port"] == 8899
    assert options["confdir"] == str(tmp_path / "ca")
    assert "save_stream_file" not in options
    assert options["ignore_hosts"]


def test_a_capture_is_handed_to_the_event_hook(tmp_path):
    """`wx-dlh capture` hangs its downloader here; it runs on the proxy's event loop."""
    seen = []
    addon = WxDlhAddon(
        script="/* hook */",
        echo=lambda line: None,
        response_factory=make_response,
        on_event=seen.append,
    )
    flow = FakeFlow(
        host="channels.weixin.qq.com",
        path=inject.CAPTURE_PATH,
        method="POST",
        body=CAPTURE_BODY,
    )
    addon.request(flow)
    assert len(seen) == 1
    assert seen[0].captures[0].decode_key == "13835058055282163712"
    assert flow.response.status_code == 204


def test_a_broken_event_hook_does_not_break_the_capture_channel(tmp_path):
    """A download that blows up must still leave the page able to report the next clip."""
    said = []

    def explode(event):
        raise RuntimeError("downloader fell over")

    addon = WxDlhAddon(
        script="/* hook */",
        echo=said.append,
        response_factory=make_response,
        on_event=explode,
    )
    flow = FakeFlow(
        host="channels.weixin.qq.com",
        path=inject.CAPTURE_PATH,
        method="POST",
        body=CAPTURE_BODY,
    )
    addon.request(flow)
    assert flow.response.status_code == 204
    assert any("downloader fell over" in line for line in said)


WORKER_PATH = "/t/wx_fed/cdn_libs/res/decrypt-video-core/1.3.2/worker_release.js"
WORKER_BODY = b"self.onmessage=function(){};\xff"  # not valid UTF-8: has to survive as bytes
WORKER_HEADERS = {
    "content-type": "application/javascript",
    "etag": '"synthetic"',
    "last-modified": "Thu, 01 Jan 2026 00:00:00 GMT",
    "expires": "Fri, 01 Jan 2027 00:00:00 GMT",
    "cache-control": "max-age=31536000",
}


def worker_flow(host="res.wx.qq.com", path=WORKER_PATH, status_code=200, content=WORKER_BODY):
    return FakeFlow(
        host=host,
        path=path,
        headers={"if-none-match": '"synthetic"', "if-modified-since": "x", "accept": "*/*"},
        response=make_response(status_code, content, WORKER_HEADERS),
    )


@pytest.mark.parametrize("path", [WORKER_PATH, WORKER_PATH.replace("1.3.2", "2.0.0-rc1") + "?v=1"])
def test_the_decrypt_worker_is_hooked_and_never_cached(addon, path):
    flow = worker_flow(path=path)
    addon.request(flow)
    assert flow.request.headers == {"accept": "*/*"}
    addon.response(flow)
    assert flow.response.content == b"/* worker hook */;" + WORKER_BODY
    assert flow.response.headers == {
        "content-type": "application/javascript",
        "cache-control": "no-store",
    }
    assert addon.stats.injected == 1
    assert json.loads(addon.traffic_log.path.read_text(encoding="utf-8"))["injected"] is True


@pytest.mark.parametrize(
    "case",
    [
        {"host": "example.res.wx.qq.com"},
        {"host": "channels.weixin.qq.com"},
        {"path": WORKER_PATH.replace("worker_release", "worker_debug")},
        {"path": WORKER_PATH.replace("/1.3.2", "")},
        {"path": WORKER_PATH + ".map"},
        {"path": "/other.js?from=" + WORKER_PATH},
    ],
    ids=["subdomain", "other-host", "other-script", "no-version", "suffix", "query"],
)
def test_other_scripts_pass_through_untouched(addon, case):
    flow = worker_flow(**case)
    addon.request(flow)
    addon.response(flow)
    assert flow.request.headers["if-none-match"] == '"synthetic"'
    assert flow.response.content == WORKER_BODY
    assert flow.response.headers == WORKER_HEADERS
    assert addon.stats.injected == 0


@pytest.mark.parametrize(("status_code", "content"), [(304, b""), (404, b"gone"), (200, None)])
def test_a_worker_response_with_nothing_to_hook_is_left_alone(addon, status_code, content):
    flow = worker_flow(status_code=status_code, content=content)
    addon.response(flow)
    assert flow.response.content == content
    assert flow.response.headers == WORKER_HEADERS
    assert addon.stats.injected == 0


def test_a_compressed_worker_is_hooked_through_real_mitmproxy_messages(tmp_path):
    """The fakes above have no content-encoding and case-sensitive headers; WeChat's CDN
    compresses, and mitmproxy has to undo and redo that around the rewrite."""
    http = pytest.importorskip("mitmproxy.http")
    flow = worker_flow()
    flow.request = http.Request.make(
        "GET", f"https://res.wx.qq.com{WORKER_PATH}", headers={"If-None-Match": '"synthetic"'}
    )
    flow.response = http.Response.make(
        200, WORKER_BODY, {"Content-Encoding": "gzip", "ETag": '"synthetic"'}
    )
    assert gzip.decompress(flow.response.raw_content) == WORKER_BODY
    built = build_addon(Settings(capture_dir=tmp_path), echo=lambda line: None)
    built.request(flow)
    built.response(flow)
    assert "if-none-match" not in flow.request.headers
    assert "etag" not in flow.response.headers
    assert flow.response.headers["cache-control"] == "no-store"
    assert flow.response.headers["content-length"] == str(len(flow.response.raw_content))
    hook = built.worker_hook.encode()
    assert b"__WX_DLH_" not in hook and b"decrypt-worker:CUT" in hook
    assert gzip.decompress(flow.response.raw_content) == hook + WORKER_BODY
