"""Finding ffmpeg and ffprobe, and reading what ffprobe says."""

import json
import subprocess

import pytest

from tests.conftest import PROBE_OUTPUT, FakeRunner, frame_output, static_video
from wx_dlh.frames import plan
from wx_dlh.media import (
    FFMPEG,
    FFPROBE,
    MediaError,
    find_tool,
    have_tool,
    probe,
    run_tool,
)


def test_a_missing_binary_names_the_package_to_install(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(MediaError) as exc:
        find_tool(FFMPEG)
    assert "pacman -S ffmpeg" in str(exc.value)
    assert "apt install ffmpeg" in str(exc.value)
    assert not have_tool(FFMPEG)


def test_run_tool_hands_back_stdout(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/ffprobe")
    runner = FakeRunner(default="hello", stderr="partial file")
    assert run_tool(FFPROBE, ["-version"], run=runner) == "hello"
    assert runner.calls == [["/usr/bin/ffprobe", "-version"]]


def test_a_failed_run_quotes_the_tail_of_stderr(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/ffmpeg")
    # ffmpeg is chatty; only the last lines say what went wrong.
    noise = "\n".join(f"line {n}" for n in range(20))
    runner = FakeRunner(returncode=1, stderr=f"{noise}\nInvalid data found")
    with pytest.raises(MediaError) as exc:
        run_tool(FFMPEG, ["-i", "x"], run=runner)
    assert "exited 1" in str(exc.value)
    assert "Invalid data found" in str(exc.value)
    assert "line 0" not in str(exc.value)


def test_a_timeout_is_reported_as_one(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/ffmpeg")

    def slow(argv, timeout=None, **kwargs):
        raise subprocess.TimeoutExpired(argv, timeout or 0)

    with pytest.raises(MediaError, match="did not finish within 5"):
        run_tool(FFMPEG, ["-i", "x"], run=slow, timeout=5)


def test_probe_reads_the_shape_of_the_file(video, ffmpeg):
    info = probe(video, run=ffmpeg)
    assert (info.width, info.height) == (1080, 2344)
    assert info.duration == pytest.approx(7.476009)
    assert (info.video_codec, info.audio_codec) == ("h264", "aac")
    assert info.has_video and info.has_audio
    assert info.is_portrait  # a Channels clip is shot for a phone held upright
    assert info.size == 3873528
    assert info.subtitle_streams == ()
    assert "1080x2344" in info.summary()


@pytest.mark.parametrize(
    ("duration", "expected_start", "timestamps", "last"),
    [("10", 9.5, ("N/A", 11.3, 11.26), 10), ("1", 1.5, (2.3, 2.26), 1)],
)
def test_tail_uses_video_end_and_input_origin(
    video, ffmpeg, duration, expected_start, timestamps, last
):
    metadata = {
        "format": {"duration": "20", "start_time": "1.3"},
        "streams": [{"codec_type": "video", "duration": duration, "start_time": "1.5"}],
    }
    ffmpeg.rules = [
        ("-show_streams", json.dumps(metadata)),
        ("-show_frames", frame_output(*timestamps)),
    ]
    info = probe(video, run=ffmpeg, timeout=1.5)
    assert info.last_frame == last
    assert ffmpeg.timeouts == [1.5, 1.5]
    tail = ffmpeg.calls[1]
    assert float(tail[tail.index("-read_intervals") + 1].split("%")[0]) == expected_start


@pytest.mark.parametrize("duration", [None, "N/A", "0", "-1", "nan", "inf"])
def test_probe_skips_tail_without_usable_video_duration(video, ffmpeg, duration):
    metadata = {
        "format": {"duration": "20"},
        "streams": [{"codec_type": "video", "duration": duration}],
    }
    ffmpeg.rules = [("-show_streams", json.dumps(metadata))]
    assert probe(video, run=ffmpeg).duration == 20
    assert len(ffmpeg.calls) == 1


def timed_out(argv):
    raise subprocess.TimeoutExpired(argv, 5)


@pytest.mark.parametrize(
    "response",
    [
        pytest.param("", id="empty"),
        pytest.param("not json", id="malformed"),
        pytest.param("[]", id="wrong-shape"),
        pytest.param(frame_output(), id="no-frames"),
        pytest.param(frame_output(9.92, "N/A"), id="invalid-final"),
        pytest.param(frame_output("nan"), id="nan"),
        pytest.param(frame_output("inf"), id="infinite"),
        pytest.param(frame_output(-0.2), id="negative"),
        pytest.param(frame_output(9.96, packets=512), id="capped"),
        pytest.param('{"frames":[{"best_effort_timestamp_time":"9.96"}]}', id="missing-count"),
        pytest.param(timed_out, id="timeout"),
        pytest.param(subprocess.CompletedProcess([], 1, "", "bad tail"), id="nonzero"),
        pytest.param(
            subprocess.CompletedProcess(
                [], 0, frame_output(9.96), "[mov,mp4 @ 0x123] stream 0, offset 0x456: partial file"
            ),
            id="partial-file",
        ),
    ],
)
def test_unavailable_tail_keeps_duration_only_plan(video, ffmpeg, response):
    static_video(ffmpeg, 20, 10, 9.96)
    ffmpeg.rules.insert(0, ("-show_frames", response))
    info = probe(video, run=ffmpeg)
    assert info.last_frame is None
    strategy, times = plan(info, run=ffmpeg)
    assert strategy == "even"
    assert [t for t, _ in times] == [0, 1, 2, 11]
    assert len(ffmpeg.calls_matching("-show_frames")) == 1


def test_tail_keeps_last_frame_despite_decoder_warning(video, ffmpeg):
    warning = "[h264 @ 0x123] mmco: unref short failure"
    response = subprocess.CompletedProcess([], 0, frame_output(7.433333), warning)
    ffmpeg.rules.insert(0, ("-show_frames", response))
    assert probe(video, run=ffmpeg).last_frame == 7.433333


def test_a_subtitle_stream_is_recorded_when_there_is_one(video, ffmpeg):
    ffmpeg.rules = [
        (
            "-show_streams",
            PROBE_OUTPUT.replace(
                '{"index": 1, "codec_type": "audio"',
                '{"index": 2, "codec_type": "subtitle", "codec_name": "mov_text"},'
                ' {"index": 1, "codec_type": "audio"',
            ),
        )
    ]
    assert probe(video, run=ffmpeg).subtitle_streams == (2,)


def test_a_file_with_no_streams_is_probably_still_encrypted(video, ffmpeg):
    """The head of a fresh download is 128 KiB of noise, so ffprobe finds nothing.
    Saying "run decrypt first" beats handing back a MediaInfo full of zeroes."""
    ffmpeg.rules = [("-show_streams", '{"streams": [], "format": {}}')]
    with pytest.raises(MediaError, match="still encrypted"):
        probe(video, run=ffmpeg)


def test_probe_refuses_a_path_that_is_not_a_file(tmp_path, ffmpeg):
    with pytest.raises(MediaError, match="is not a file"):
        probe(tmp_path / "nope.mp4", run=ffmpeg)


def test_unparseable_ffprobe_output_is_an_error_not_a_crash(video, ffmpeg):
    ffmpeg.rules = [("-show_streams", "not json at all")]
    with pytest.raises(MediaError, match="could not parse ffprobe output"):
        probe(video, run=ffmpeg)
