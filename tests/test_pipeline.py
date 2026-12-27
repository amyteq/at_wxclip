"""Choosing what to download out of a capture, and doing it off the proxy's event loop."""

import json
import threading
from contextlib import closing
from pathlib import Path

import pytest

from wx_dlh.capture import Media, parse_event
from wx_dlh.downloader import DownloadResult
from wx_dlh.pipeline import (
    CaptureRunner,
    capture_rows,
    media_from_log,
    newest_capture_log,
    read_capture_log,
)

KEY = "1234567890"


def media_payload(n: int, *, key: str = KEY, size: int | None = 4_000_000) -> dict:
    return {
        "url": f"https://finder.video.qq.com/251/clip{n}",
        "url_token": f"?token={n}",
        "decode_key": key,
        "decode_key_json_type": "string",
        "file_size": size,
    }


def capture_event(count: int = 8, **kw):
    """A capture the way Linux sends it: the whole visible feed, not one clip."""
    return parse_event(
        json.dumps(
            {
                "kind": "capture",
                "api": "finderH5ExtTransfer",
                "err_msg": "H5ExtTransfer:ok",
                "media": [media_payload(n, **kw) for n in range(count)],
            }
        )
    )


def worker_event(media: dict):
    return parse_event(
        json.dumps({"kind": "capture", "api": "decrypt-worker:CUT", "media": [media]})
    )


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
        Path(dest).write_bytes(b"\x00\x00\x00\x20ftypisom")
        return DownloadResult(
            Path(dest), 8, 0, 8, b"\x00\x00\x00\x20ftypisom", 0.1, kw.get("expected_size")
        )


def run_once(tmp_path, event, **kw) -> tuple[CaptureRunner, Recorder]:
    recorder = Recorder(fail=kw.pop("fail", False))
    runner = CaptureRunner(tmp_path / "dl", echo=lambda line: None, download=recorder, **kw)
    runner.on_event(event)
    runner.close()
    return runner, recorder


def test_takes_the_first_media_entry_by_default(tmp_path):
    runner, recorder = run_once(tmp_path, capture_event())
    assert len(recorder.calls) == 1
    assert recorder.calls[0]["url"].endswith("clip0?token=0")
    assert recorder.calls[0]["decode_key"] == KEY
    assert recorder.calls[0]["expected_size"] == 4_000_000
    assert len(runner.results) == 1


def test_index_picks_a_different_entry_of_the_same_capture(tmp_path):
    _, recorder = run_once(tmp_path, capture_event(), index=5)
    assert recorder.calls[0]["url"].endswith("clip5?token=5")


def test_an_index_past_the_end_downloads_nothing_and_says_so(tmp_path):
    said = []
    runner = CaptureRunner(tmp_path, index=99, echo=said.append, download=Recorder())
    runner.on_event(capture_event(count=3))
    runner.close()
    assert runner.results == []
    assert any("--index 99" in line for line in said)


def test_all_takes_every_entry(tmp_path):
    _, recorder = run_once(tmp_path, capture_event(count=8), all_media=True, stop_after=0)
    assert len(recorder.calls) == 8


def test_all_takes_every_entry_even_with_the_default_count(tmp_path):
    _, recorder = run_once(tmp_path, capture_event(count=3), all_media=True)
    assert len(recorder.calls) == 3


@pytest.mark.parametrize(
    ("stop_after", "fail_first", "expected_files"),
    [(1, False, 1), (1, True, 1), (2, False, 2), (0, False, 3)],
)
def test_count_limits_queued_worker_downloads(tmp_path, stop_after, fail_first, expected_files):
    queued = threading.Event()
    recorder = Recorder()

    def download(url, dest, **kw):
        assert queued.wait(timeout=5)
        recorder.fail = fail_first and not recorder.calls
        return recorder(url, dest, **kw)

    runner = CaptureRunner(tmp_path, download=download, stop_after=stop_after)
    for n in range(3):
        event = {"kind": "capture", "api": "decrypt-worker:CUT", "media": [media_payload(n)]}
        runner.on_event(parse_event(json.dumps(event)))
    queued.set()
    runner.close()

    assert len(recorder.calls) == expected_files + int(fail_first)
    assert len(runner.failures) == int(fail_first)
    assert len(runner.results) == expected_files


def test_the_same_clip_is_not_downloaded_twice_across_captures(tmp_path):
    """The feed re-reports the same media as the operator scrolls, with a fresh
    `url_token` each time; deduplication has to be on the bare url."""
    recorder = Recorder()
    runner = CaptureRunner(tmp_path, echo=lambda line: None, download=recorder, stop_after=0)
    runner.on_event(capture_event())
    runner.on_event(capture_event())
    runner.close()
    assert len(recorder.calls) == 1


def test_the_page_and_the_decrypt_worker_reporting_one_clip_download_it_once(tmp_path):
    """Each names its own CDN host and token for the clip; path and query are the same."""
    query = "/251/20302/stodownload?encfilekey=synthetic&hy=SH"

    def event(api, host, token, query=query):
        media = media_payload(0) | {"url": f"https://{host}{query}", "url_token": token}
        return parse_event(json.dumps({"kind": "capture", "api": api, "media": [media]}))

    recorder = Recorder()
    runner = CaptureRunner(tmp_path, echo=lambda line: None, download=recorder, stop_after=0)
    runner.on_event(event("finderH5ExtTransfer", "findera4.video.qq.com", "&token=page"))
    runner.on_event(event("decrypt-worker:CUT", "finder.video.qq.com", "&token=worker&web=1"))
    other = query.replace("synthetic", "another")
    runner.on_event(event("decrypt-worker:CUT", "finder.video.qq.com", "&token=x", other))
    runner.close()
    assert [call["url"] for call in recorder.calls] == [
        f"https://findera4.video.qq.com{query}&token=page",
        f"https://finder.video.qq.com{other}&token=x",
    ]


def test_a_clip_over_max_size_is_skipped(tmp_path):
    """file_size ran to 585 MB in one capture; --max-size is what keeps that off a laptop."""
    _, recorder = run_once(tmp_path, capture_event(size=600_000_000), max_size=200_000_000)
    assert recorder.calls == []


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "null"])
def test_unknown_size_leaves_the_download_slot_open(tmp_path, missing):
    first = media_payload(0, size=None)
    if missing:
        del first["file_size"]
    recorder = Recorder()
    said = []
    runner = CaptureRunner(
        tmp_path, max_size=200 << 20, stop_after=1, echo=said.append, download=recorder
    )
    with closing(runner):
        runner.on_event(worker_event(first))
        assert not runner._seen
        assert not runner.results and not runner.failures and not runner.wait(0)
        [notice] = said
        assert "skipping" in notice and "unknown size" in notice and "--max-size" in notice
        assert first["url"] not in notice and KEY not in notice
        runner.on_event(worker_event(media_payload(1, size=100 << 20)))

    [call] = recorder.calls
    assert call["url"].endswith("clip1?token=1")
    assert len(runner.results) == 1 and not runner.failures
    assert runner.wait(0)


def test_size_at_the_limit_after_unknown_is_downloaded_once(tmp_path):
    url = "https://first.example/clip?id=1"
    unknown = media_payload(0, size=None) | {"url": url, "url_token": "&token=old"}
    known = media_payload(0, key="987654321", size=200 << 20) | {
        "url": url,
        "url_token": "&token=new",
    }
    other = known | {"url": "https://other.example/clip?id=1", "url_token": "&token=other"}
    recorder = Recorder()
    runner = CaptureRunner(tmp_path, max_size=200 << 20, stop_after=0, download=recorder)
    with closing(runner):
        for payload in (unknown, known, other):
            runner.on_event(worker_event(payload))

    [call] = recorder.calls
    assert call["url"] == url + "&token=new"
    assert call["decode_key"] == "987654321"
    assert call["expected_size"] == 200 << 20
    assert len(runner.results) == 1 and not runner.failures
    assert not runner.wait(0)


def test_oversized_then_unknown_reports_both_skips(tmp_path):
    recorder = Recorder()
    said = []
    runner = CaptureRunner(tmp_path, max_size=200 << 20, echo=said.append, download=recorder)
    with closing(runner):
        runner.on_event(worker_event(media_payload(0, size=585 << 20)))
        runner.on_event(worker_event(media_payload(0, size=None)))

    assert not recorder.calls and not runner._seen
    assert not runner.results and not runner.failures and not runner.wait(0)
    over, unknown = said
    assert "over --max-size" in over and "unknown size" in unknown
    assert all("skipping" in line and "https://" not in line and KEY not in line for line in said)


@pytest.mark.parametrize(("size", "limit"), [(None, None), (0, 200 << 20)])
def test_unlimited_unknown_and_known_zero_are_downloaded(tmp_path, size, limit):
    runner, recorder = run_once(tmp_path, capture_event(count=1, size=size), max_size=limit)
    [call] = recorder.calls
    assert call["expected_size"] == size
    assert len(runner.results) == 1 and not runner.failures and runner.wait(0)


def test_a_key_that_lost_precision_is_refused_before_anything_downloads(tmp_path):
    said = []
    runner = CaptureRunner(tmp_path, echo=said.append, download=Recorder())
    runner.on_event(capture_event(key="1.23e+19"))
    runner.close()
    assert runner.results == []
    assert any("decode_key" in line for line in said)


def test_stop_after_fires_the_finished_hook_once_it_has_enough(tmp_path):
    stopped = []
    recorder = Recorder()
    runner = CaptureRunner(
        tmp_path,
        all_media=True,
        stop_after=2,
        echo=lambda line: None,
        download=recorder,
        on_finished=lambda: stopped.append(True),
    )
    runner.on_event(capture_event(count=8))
    runner.close()
    assert runner.wait(0)
    assert stopped


def test_stop_after_zero_keeps_going(tmp_path):
    runner, recorder = run_once(tmp_path, capture_event(), all_media=True, stop_after=0)
    assert len(recorder.calls) == 8
    assert not runner.wait(0)


def test_a_failed_download_is_recorded_and_does_not_stop_the_proxy(tmp_path):
    runner, _ = run_once(tmp_path, capture_event(), fail=True)
    assert runner.results == []
    assert len(runner.failures) == 1
    assert "the CDN said no" in runner.summary()


def test_a_file_already_on_disk_is_not_fetched_again(tmp_path):
    runner = CaptureRunner(tmp_path / "dl", echo=lambda x: None)
    media = Media.from_payload(media_payload(0))
    dest = runner.destination(media)
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"already here")
    recorder = Recorder()
    runner.download = recorder
    runner.on_event(capture_event(count=1))
    runner.close()
    assert recorder.calls == []


def test_events_without_usable_media_are_ignored(tmp_path):
    runner, recorder = run_once(tmp_path, parse_event('{"kind": "probe", "has_bridge": true}'))
    assert recorder.calls == []


def test_a_clip_gets_the_same_name_every_time_it_is_captured(tmp_path):
    """Names come from the clip, not the clock - otherwise the "already downloaded" skip
    above can never fire and a second capture re-fetches the whole file."""
    runner = CaptureRunner(tmp_path, echo=lambda x: None)
    first = runner.destination(Media.from_payload(media_payload(0))).name
    again = runner.destination(Media.from_payload(media_payload(0))).name
    other = runner.destination(Media.from_payload(media_payload(1))).name
    assert first == again != other
    assert first.endswith(".mp4")


def test_newest_capture_log_wins(tmp_path):
    older = tmp_path / "captures-20260101-000000.jsonl"
    newer = tmp_path / "captures-20260911-120000.jsonl"
    older.write_text("{}\n", encoding="utf-8")
    newer.write_text("{}\n", encoding="utf-8")
    import os

    os.utime(older, (1, 1))
    assert newest_capture_log(tmp_path) == newer
    assert newest_capture_log(tmp_path / "empty") is None


def test_a_half_written_log_line_is_skipped_not_fatal(tmp_path):
    log = tmp_path / "captures-1.jsonl"
    log.write_text(
        json.dumps({"media": [media_payload(0)]}) + "\n{ truncated by a crash\n\n",
        encoding="utf-8",
    )
    assert len(read_capture_log(log)) == 1


def test_capture_log_keeps_the_record_before_a_truncated_utf8_character(tmp_path):
    log = tmp_path / "captures-1.jsonl"
    first = {"media": [media_payload(0)]}
    log.write_bytes(json.dumps(first).encode() + b'\n{"description":"' + "汉".encode()[:2])
    assert read_capture_log(log) == [first]


def test_capture_log_skips_only_damaged_and_non_object_lines(tmp_path):
    log = tmp_path / "captures-1.jsonl"
    first = {"media": [media_payload(0) | {"description": "汉字"}]}
    second = {"media": [media_payload(0) | {"url_token": "?second"}]}
    log.write_bytes(
        json.dumps(first, ensure_ascii=False).encode()
        + b'\n{"description":"bad \xff byte"}\n{broken\n\n[]\n'
        + json.dumps(second).encode()
    )
    assert read_capture_log(log) == [first, second]


def test_media_from_log_keeps_only_entries_that_can_be_downloaded(tmp_path):
    records = [
        {"media": [media_payload(0), media_payload(1, key="1.2e+19")]},
        {"media": [{"url": "", "decode_key": KEY}, "not a dict"]},
        {"kind": "probe"},
    ]
    entries = media_from_log(records)
    assert [e.url for e in entries] == ["https://finder.video.qq.com/251/clip0"]
    assert len(media_from_log(records, only_valid=False)) == 3


@pytest.mark.parametrize(
    ("received_at", "expected"),
    [
        ("2026-01-02T11:04:05+08:00", "2026-01-02 03:04:05 UTC"),
        ("2026-01-02T03:04:05Z", "2026-01-02 03:04:05 UTC"),
        ("2026-01-02T03:04:05", None),  # No time zone to convert from.
        ("2026-02-30T03:04:05+00:00", None),
        (123, None),
    ],
)
def test_capture_time_requires_a_valid_timestamp_with_a_zone(received_at, expected):
    record = {"received_at": received_at, "media": [media_payload(0)]}
    [row] = capture_rows([record])
    assert row.capture_time == expected


@pytest.mark.parametrize("count", [1, 8])
def test_the_download_url_is_url_plus_token(tmp_path, count):
    _, recorder = run_once(tmp_path, capture_event(count=count))
    assert recorder.calls[0]["url"] == "https://finder.video.qq.com/251/clip0?token=0"
