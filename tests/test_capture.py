"""Parsing what the hook script posts back, with the decode_key precision guard."""

import json

import pytest

from wx_dlh.capture import (
    KIND_CAPTURE,
    CaptureError,
    CaptureLog,
    Media,
    format_event,
    is_valid_decode_key,
    parse_event,
)

CAPTURE_PAYLOAD = {
    "kind": "capture",
    "api": "getVideoInfo",
    "err_msg": "finderH5ExtTransfer:ok",
    "page_url": "https://channels.weixin.qq.com/web/pages/feed",
    "user_agent": "MicroMessenger/7.0.20",
    "media": [
        {
            "url": "https://finder.video.qq.com/251/abc?token=1",
            "url_token": "&extra=2",
            "decode_key": "13835058055282163712",
            "decode_key_json_type": "number",
            "file_size": "4194304",
            "description": "a clip",
            "nickname": "someone",
        }
    ],
}


def test_parses_a_capture():
    event = parse_event(json.dumps(CAPTURE_PAYLOAD))
    assert event.kind == KIND_CAPTURE
    assert event.err_msg == "finderH5ExtTransfer:ok"
    media = event.captures[0]
    assert media.decode_key == "13835058055282163712"
    assert media.decode_key_json_type == "number"
    assert media.file_size == 4194304
    assert media.download_url == "https://finder.video.qq.com/251/abc?token=1&extra=2"


def test_parses_a_probe_without_media():
    event = parse_event('{"kind": "probe", "has_bridge": true}')
    assert event.kind == "probe"
    assert event.media == ()
    assert event.payload["has_bridge"] is True


@pytest.mark.parametrize(
    "raw", [b"not json", b"[1, 2]", b'{"media": {"not": "a list"}}', b"\xff\xfe"]
)
def test_rejects_bodies_the_hook_script_could_not_have_sent(raw):
    with pytest.raises(CaptureError):
        parse_event(raw)


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("0", True),
        ("13835058055282163712", True),
        ("18446744073709551615", True),  # uint64 ceiling
        ("184467440737095516150", False),  # 21 digits, not a uint64
        ("1.3835058055282164e+19", False),  # went through a float
        ("13835058055282164000", True),  # lost precision but still a digit string
        (13835058055282163712, False),  # not a string at all
        ("", False),
        ("0x1f", False),
    ],
)
def test_decode_key_validation(value, ok):
    assert is_valid_decode_key(value) is ok


def test_media_flags_a_key_that_has_been_through_a_float():
    assert not Media(decode_key="1.3835058055282164e+19").decode_key_ok
    assert Media(decode_key="13835058055282163712").decode_key_ok


def test_file_size_falls_back_to_none_when_it_is_not_a_number():
    assert Media.from_payload({"file_size": "unknown"}).file_size is None
    assert Media.from_payload({}).file_size is None


def test_format_event_shows_the_key_and_flags_a_broken_one():
    good = format_event(parse_event(json.dumps(CAPTURE_PAYLOAD)))
    assert "13835058055282163712" in good
    assert "!!" not in good

    broken = dict(CAPTURE_PAYLOAD)
    broken["media"] = [dict(CAPTURE_PAYLOAD["media"][0], decode_key="1.38e+19")]
    assert "!!" in format_event(parse_event(json.dumps(broken)))


def test_format_event_does_not_say_a_worker_is_missing_its_bridge():
    probe = {"kind": "probe", "worker": True, "page_url": "worker:blob:"}
    line = format_event(parse_event(json.dumps(probe)))
    assert line == "[probe] decrypt worker page=worker:blob:"
    assert "bridge=no" in format_event(parse_event('{"kind": "probe", "has_bridge": false}'))


@pytest.mark.parametrize("reason", ["unencrypted", "invalid_seed"])
def test_worker_skip_keeps_only_the_reason_and_count(tmp_path, reason):
    stamp = "2026-12-28T00:00:00+00:00"
    raw = json.dumps({"kind": "worker_skip", "reason": reason, "count": 3})
    event = parse_event(raw, received_at=stamp)
    assert event.captures == ()
    assert event.payload == {"reason": reason, "count": 3}
    assert format_event(event) == f"[worker_skip] reason={reason} count=3"

    log = CaptureLog(tmp_path)
    log.append_event(event)
    assert json.loads(log.path.read_text(encoding="utf-8")) == {
        "received_at": stamp,
        "kind": "worker_skip",
        "payload": {"reason": reason, "count": 3},
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"count": 1},
        {"reason": "unencrypted"},
        {"reason": ["invalid_seed"], "count": 1},
        {"reason": "invalid_seed", "count": -1},
        {"reason": "invalid_seed", "count": 1.0},
        {"reason": "invalid_seed", "count": 1, "user_agent": "private-client"},
    ],
)
def test_rejects_malformed_worker_skips_with_a_fixed_error(fields):
    with pytest.raises(CaptureError, match="^invalid worker_skip payload$"):
        parse_event(json.dumps({"kind": "worker_skip", **fields}))


def test_capture_log_appends_one_json_object_per_line(tmp_path):
    log = CaptureLog(tmp_path / "captures")
    event = parse_event(json.dumps(CAPTURE_PAYLOAD))
    log.append_event(event)
    log.append_event(event)
    lines = log.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    record = json.loads(lines[0])
    assert record["media"][0]["decode_key"] == "13835058055282163712"
    assert record["media"][0]["download_url"].endswith("&extra=2")
    assert record["kind"] == "capture"


def test_parses_the_shape_linux_actually_sends():
    """One capture event carries the whole visible feed - eight entries on the machine in
    `evals/jsapi-response-linux-20260911.md`, not the one the reference implementation
    reads - and the key arrives quoted and 8-10 digits long, not as a bare 20-digit
    number. Both of those have caught code that assumed otherwise.
    """
    payload = {
        "kind": "capture",
        "api": "finderH5ExtTransfer",
        "err_msg": "H5ExtTransfer:ok",
        "media": [
            {
                "url": f"https://finder.video.qq.com/251/clip{n}",
                "url_token": f"?token={n}&sign=x",
                "decode_key": str(1234567890 + n),
                "decode_key_json_type": "string",
                "file_size": 3873528 + n,
                "description": "",
                "nickname": "",
            }
            for n in range(8)
        ],
    }
    event = parse_event(json.dumps(payload))
    assert len(event.captures) == 8
    assert all(m.decode_key_ok for m in event.captures)
    assert all(m.decode_key_json_type == "string" for m in event.captures)
    assert {len(m.decode_key) for m in event.captures} == {10}
    assert event.captures[7].download_url.endswith("clip7?token=7&sign=x")


def test_the_key_survives_a_round_trip_through_the_capture_log(tmp_path):
    """decode_key is a string from the hook script's regex to the XOR. If any hop parses
    it as a number, 13835058055282163712 comes back as 13835058055282164000 with no error
    at all, so the log has to hand back the exact digits it was given."""
    log = CaptureLog(tmp_path)
    log.append_event(parse_event(json.dumps(CAPTURE_PAYLOAD)))
    record = json.loads(log.path.read_text(encoding="utf-8").splitlines()[0])
    written = record["media"][0]["decode_key"]
    assert isinstance(written, str)
    assert written == "13835058055282163712"
    # and the raw line has it quoted, so re-reading it cannot turn it into a float
    assert '"decode_key": "13835058055282163712"' in log.path.read_text(encoding="utf-8")
