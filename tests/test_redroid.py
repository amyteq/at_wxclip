"""One-card saves from a synthetic cache. No ADB, VM, server or model."""

import builtins
import errno
import hashlib
import io
import json
import os
import random
import shutil
import struct
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import pstdev
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.conftest import PROBE_OUTPUT, SCENE_OUTPUT, FakeRunner, write_still
from wx_dlh import media, pipeline, redroid, redroid_run
from wx_dlh.__main__ import build_parser, main

DATE = "2024-02-29"
OPENED = 1_700_000_000_000_000_001
FILTER = ("--opened-at-ns", str(OPENED))
BAR_CROP = "crop=1168:59:0:1584,format=gray"
LINK = "https://weixin.qq.com/sph/OfflineTest"


def test_redroid_arguments(monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("device access"))
    with pytest.raises(SystemExit) as exit_info:
        main(["redroid-save", "--help"])
    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "--card-date" in help_text and "--opened-at-ns T" in help_text
    assert "--share-link VALUE" in help_text
    for args in [
        [],
        ["--card-date", "2025-02-29"],
        ["--card-date", "2024-2-29"],
        ["--card-date", "20240229"],
        ["--card-date", "2024-W01-1"],
        ["--card-date", DATE, "--vm=--help"],
        ["--card-date", DATE, "--tablet", "../data"],
        ["--card-date", DATE, "--serial", "x;echo"],
        ["--card-date", DATE, "--title", "\udcff"],
        ["--card-date", DATE, "--author", "\udcfe"],
        ["--card-date", DATE, "--share-link", "--title"],
        *[["--card-date", DATE, "--opened-at-ns", t] for t in ("-1", "1.2", "nan", "1_000")],
    ]:
        with pytest.raises(SystemExit) as exit_info:
            main(["redroid-save", *args])
        assert exit_info.value.code == 2
        captured = capsys.readouterr()
        assert not captured.out and "usage:" in captured.err


CACHE = "data/com.tencent.mm/cache/" + "a" * 32 + "/finder"
OTHER_LINK = f"/data/{CACHE}/tmp/odd..name"
PNG = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 1168, 1866)
FULL = "finder_image_full_image_"


def box(kind, data, extended=False):
    if extended:
        return struct.pack(">I4sQ", 1, kind, len(data) + 16) + data
    return struct.pack(">I4s", len(data) + 8, kind) + data


def clip(payload=b"sample", extended=False):
    mvhd = box(b"mvhd", bytes(12) + struct.pack(">II", 1000, 12500))
    return (
        box(b"ftyp", b"isom", extended)
        + box(b"free", b"")
        + box(b"moov", mvhd, extended)
        + box(b"mdat", payload, extended)
    )


def detail(a, b=0, offset=0):
    pattern = bytes(v + offset for v in (110 + a, 146 - a, 110 + b, 146 - b))
    return pattern * (108 * 142 // 4)


class Tablet:
    """Run the actual stdin script against ordinary files. Fake only guest metadata and holes."""

    def __init__(self, tmp_path):
        self.data = tmp_path.resolve() / "data"
        self.finder = self.data / CACHE
        self.video = self.finder / "video"
        self.image = self.finder / "image"
        self.video.mkdir(parents=True)
        self.image.mkdir()
        self.links = []
        self.hole = None
        self.holes = {}
        self.transfers = []
        self.decoded = []
        self.compared = []
        self.screens = []
        self.before_copy = lambda: None
        self.alter = lambda data: data
        self.calls = []
        self.now = 0
        self.frames = [bytes(1168 * 25)]
        self.details = {}
        self.screen_details = {}
        self.frame_details = {}
        self.scores = {}
        self.cells = {}
        self.fine_cells = {}
        self.match_timeouts = []
        self.times = list(range(8))
        self.best_time = 1
        self.on_screen = lambda index: None
        self.hevc = []
        self.tools_langs = "langs\nchi_sim\neng\n"

        def ocr(argv):
            assert "chi_sim+eng" in argv
            return "重复标题\n" + Path(argv[1]).stem + "\n"

        self.tools = FakeRunner(
            [
                ("-show_streams", PROBE_OUTPUT),
                ("metadata=print", SCENE_OUTPUT),
                ("-frames:v", write_still),
                ("tesseract", ocr),
            ]
        )

    def add(self, name="xWT111", data=None):
        path = self.video / name
        path.write_bytes(clip() if data is None else data)
        # Keep preloaded fixtures on the synthetic guest's clock, even after BACK.
        os.utime(path, ns=(OPENED - 1, OPENED - 1))
        self.links.append("/data/" + CACHE + "/video/" + name)
        return path

    def picture(self, i, when=None):
        path = self.image / (FULL + str(100 - i))
        path.write_bytes(PNG + bytes([i]))
        stamp = (when if when is not None else i) * 10**9
        os.utime(path, ns=(stamp, stamp))
        self.links.append("/data/" + CACHE + "/image/" + path.name)
        return path

    def execute(self, script, argv):
        def metadata(args, **kw):
            assert kw["stdin"] == subprocess.DEVNULL and kw["timeout"] > 0
            if args[:2] == ["docker", "inspect"]:
                assert argv[1] in args
                return json.dumps(
                    [dict(Type="bind", Source=str(self.data), Destination="/data")]
                ).encode()
            assert args == ["docker", "top", argv[1], "-eo", "pid"]
            return b"PID\n123\n124\n"

        def command(path, mode):
            assert mode == "rb"
            assert path in ["/proc/123/cmdline", "/proc/124/cmdline"]
            return io.BytesIO(b"com.tencent.mm\0arg" if "123" in path else b"com.tencent.mm:x\0")

        original_list = os.listdir
        original_seek = os.lseek

        def listing(fd):
            if fd == "/proc/123/fd":
                return [str(i) for i in range(len(self.links))]
            assert isinstance(fd, int)
            return original_list(fd)

        def link(path):
            assert path.startswith("/proc/123/fd/")
            return self.links[int(path.rsplit("/", 1)[1])]

        def seek(fd, offset, whence):
            if whence == os.SEEK_HOLE:
                if self.holes and os.fstat(fd).st_ino in self.holes:
                    return self.holes[os.fstat(fd).st_ino]
                if self.hole is not None and offset > self.hole >= 0:
                    return os.fstat(fd).st_size
                if self.hole == -1:
                    raise OSError("no holes support")
                return os.fstat(fd).st_size if self.hole is None else self.hole
            return original_seek(fd, offset, whence)

        stream = io.BytesIO()
        code = 0
        with (
            patch.object(sys, "argv", argv),
            patch.object(sys, "stdout", SimpleNamespace(buffer=stream)),
            patch.object(subprocess, "check_output", metadata),
            patch.object(builtins, "open", command),
            patch.object(os, "listdir", listing),
            patch.object(os, "readlink", link),
            patch.object(os, "lseek", seek),
        ):
            try:
                exec(script, {"__name__": "__main__"})
            except SystemExit as exc:
                code = exc.code
        return code, stream.getvalue()

    def run(self, argv, **kw):
        self.calls.append(argv)
        if kw.get("stdin") == subprocess.DEVNULL or "input" in kw:
            assert kw["timeout"] > 0
        tool = Path(argv[0]).name
        code = 0
        if tool == "limactl":
            assert argv[1:4] == ["shell", "--workdir", "/"]
            assert argv[5:9] == ["sudo", "python3", "-I", "-"]
            copying = argv[10] != "scan"
            if copying:
                self.before_copy()
                self.transfers.append(argv[10])
            code, data = self.execute(kw["input"], argv[8:])
            if copying:
                kw["stdout"].write(self.alter(data))
                data = None
        elif tool == "adb":
            assert kw["stdin"] == subprocess.DEVNULL
            assert argv[1] == "-s" and argv[3:] == ["exec-out", "screencap", "-p"]
            self.screens.append(self.now)
            self.on_screen(len(self.screens))
            data = PNG + bytes([len(self.screens)])
        elif tool == "ffmpeg" and "rawvideo" in argv:
            assert kw["stdin"] == subprocess.DEVNULL
            filters = argv[argv.index("-vf") + 1]
            if filters.startswith("scale="):
                assert filters == "scale=861:1868," + redroid._detail_crop(861, 1140, 0, 286)
                assert argv[argv.index("-ss") : argv.index("-i")] == [
                    "-ss",
                    f"{max(0, self.best_time - 5):.6f}",
                    "-t",
                    "10",
                ]
                assert "-frames:v" not in argv
                data = b"".join(
                    self.frame_details.get(i, detail(i)) for i in range(len(self.times))
                )
            elif filters.startswith("crop=861:"):
                assert filters == redroid._detail_crop(861, 1140, 154, 240)
                index = Path(argv[argv.index("-i") + 1]).read_bytes()[-1] - 1
                frame = (1 + self.screens[index]) % len(self.times)
                data = self.screen_details.get(index, detail(frame))
            elif "convolution=" in filters:
                assert filters == (
                    "crop=1168:1140:0:240:exact=1,scale=146:142:flags=area,format=gray,"
                    "convolution=0m='1 0 -1 0 0 0 -1 0 1':0rdiv=0.5:0bias=128"
                )
                index = Path(argv[argv.index("-i") + 1]).read_bytes()[-1] - 1
                data = self.details[index]
            else:
                assert filters == BAR_CROP
                data = bar_band(self.frames[min(len(self.screens) - 1, len(self.frames) - 1)])
        elif tool in {"ffmpeg", "ffprobe", "tesseract"}:
            assert kw["text"]
            if "--list-langs" in argv:
                return subprocess.CompletedProcess(argv, 0, self.tools_langs, "")
            if tool == "ffmpeg" and argv[-1].endswith(".png"):
                raw = Path(argv[argv.index("-i") + 1]).read_bytes()
                self.decoded.append(raw)
                if "hevc" in argv:
                    self.hevc.append(raw)
                assert argv[argv.index("-frames:v") + 1] == "1"
                Path(argv[-1]).write_bytes(PNG + raw[-1:])
                return subprocess.CompletedProcess(argv, 0, "", "")
            if "-filter_complex" in argv:
                self.match_timeouts.append(kw["timeout"])
                assert kw["stdin"] == subprocess.DEVNULL and "-nostdin" in argv
                filters = argv[argv.index("-filter_complex") + 1]
                source = Path(argv[argv.index("-i") + 1])
                screen = Path(argv[argv.index("-i", argv.index("-i") + 1) + 1])
                index = screen.read_bytes()[-1] - 1
                assert "fps=" not in filters and "trim=" not in filters
                if "untile=" in filters:
                    assert "corr=shortest=1,metadata=print:file=-" in filters
                    assert ("-ss" in argv) == ("-t" in argv) == (source.suffix == ".mp4")
                    frames = len(self.times) if "-ss" in argv else 1
                    if "untile=9x9" in filters:
                        assert filters.count("untile=9x9,drawbox=0:0:1:1:0x888888:fill") == 2
                        values = self.fine_cells.get(index, [0.50] * 81 * frames)
                    else:
                        assert filters.count("untile=3x3,drawbox=0:0:1:1:0x979797:fill") == 2
                        frame = (1 + self.screens[index]) % frames
                        default = [0.49] * (9 * frames)
                        default[9 * frame : 9 * (frame + 1)] = [0.50] * 9
                        values = self.cells.get(index, default)
                    times = [i / 1000 for i in range(len(values))]
                else:
                    assert "corr=eof_action=repeat,metadata=print:file=-" in filters
                    assert filters.count("scale=108:142:flags=area,format=gray,convolution=") == 2
                    data = source.read_bytes()
                    self.compared.append(data)
                    score = self.scores.get(data, 0.90)
                    score = score[index] if isinstance(score, list) else score
                    times = self.times
                    peak = times.index(self.best_time)
                    values = ["nan"] + [0.01] * (len(times) - 1)
                    values[peak : peak + 2] = [score, score]
                stdout = "".join(
                    f"frame:{i} pts:{i} pts_time:{times[i]}\nlavfi.corr.corr_avg={v}\n"
                    for i, v in enumerate(values)
                )
                return subprocess.CompletedProcess(argv, 0, stdout, "")
            return self.tools(argv, **kw)
        else:
            pytest.fail(f"unexpected tool: {argv}")
        return subprocess.CompletedProcess(argv, code, data, b"secret tool output")

    def sleep(self, n):
        self.now += n


def output_dirs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("DOWNLOAD", "CAPTURE", "PROCESS"):
        monkeypatch.setenv(f"WX_DLH_{name}_DIR", str(tmp_path / name.lower()))


@pytest.fixture
def tablet(tmp_path, monkeypatch):
    t = Tablet(tmp_path)
    # Exercise the Linux reader on a Mac too.
    monkeypatch.setattr(os, "O_NOATIME", getattr(os, "O_NOATIME", 0), raising=False)
    output_dirs(tmp_path, monkeypatch)
    monkeypatch.setattr("shutil.which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(subprocess, "run", t.run)
    monkeypatch.setattr(redroid.time, "monotonic", lambda: t.now)
    monkeypatch.setattr(redroid.time, "sleep", t.sleep)
    return t


def invoke(capsys, code=0, *args, date=DATE):
    assert main(["redroid-save", "--card-date", date, *args]) == code
    captured = capsys.readouterr()
    assert len(captured.out.splitlines()) == 1
    assert "secret" not in captured.err and "Traceback" not in captured.err
    result = json.loads(captured.out)
    assert set(result) == {
        "status",
        "kind",
        "have",
        "need",
        "duration_s",
        "path",
        "sha256",
        "reason",
    }
    if code:
        assert result["path"] is result["sha256"] is None
        assert (
            result["status"]
            == {1: "error", 3: "incomplete", 4: "ambiguous", 5: "nothing_playing"}[code]
        )
    if code != 3:
        assert result["have"] is result["need"] is None
    return result


def scan(t):
    code, data = t.execute(redroid.vm_script(), ["-", "tablet", "scan"])
    assert code == 0
    assert b"/" not in data and b"xWT" not in data and b"a" * 32 not in data
    return json.loads(data)


def test_complete(tablet):
    tablet.add()
    [item] = scan(tablet)["videos"]
    assert item["need"] == item["have"] == len(clip())
    assert item["duration_s"] == 12.5


def test_64_bit_box_sizes(tablet):
    data = clip(extended=True)
    tablet.add(data=data)
    [item] = scan(tablet)["videos"]
    assert item["need"] == item["have"] == len(data)


def test_incomplete_by_size(tablet, capsys):
    tablet.add(data=clip()[:-2])
    result = invoke(capsys, 3)
    assert (result["kind"], result["have"], result["need"], result["reason"]) == (
        "video",
        len(clip()) - 2,
        len(clip()),
        "size",
    )
    assert result["duration_s"] == 12.5 and not tablet.transfers


def test_incomplete_by_hole(tablet, capsys):
    data = clip(extended=True)
    tablet.add(data=data)
    tablet.hole = len(data) - 4
    result = invoke(capsys, 3)
    assert (result["have"], result["need"], result["reason"]) == (tablet.hole, len(data), "hole")
    assert not tablet.transfers


@pytest.mark.parametrize("complete", [False, True])
def test_growing_video_between_scans(tablet, capsys, complete):
    path = tablet.add(data=clip()[:-4])
    tablet.picture(1)
    tablet.scores = {PNG + b"\1": 0.1, clip(): 0.1}
    latest = clip() if complete else clip()[:-1]
    tablet.on_screen = lambda n: path.write_bytes(latest) if n == 2 else None
    if complete:
        assert invoke(capsys, 4)["reason"] == "no_match"
        return
    result = invoke(capsys, 3)
    assert (result["reason"], result["have"], result["need"]) == (
        "size",
        len(clip()) - 1,
        len(clip()),
    )
    assert not any(token.startswith("video-") for token in tablet.transfers)


@pytest.mark.parametrize("change", ["write", "replace", "mtime"])
def test_complete_video_changed_between_scans(tablet, capsys, change):
    path = tablet.add()
    tablet.picture(1)
    tablet.scores[PNG + b"\1"] = 0.1

    def mutate(n):
        if n == 2:
            if change == "mtime":
                os.utime(path, (10, 10))
                return
            if change == "replace":
                path.rename(path.with_name("old"))
            path.write_bytes(clip(b"new"))

    tablet.on_screen = mutate
    assert failed_copy(capsys) == "source_changed"


@pytest.mark.parametrize("other_video", [False, True])
def test_growth_during_scan(tablet, capsys, monkeypatch, other_video):
    path = tablet.add(data=clip()[:-4])
    if other_video:
        tablet.add("complete")
    pread = os.pread

    def grow(fd, n, offset):
        data = pread(fd, n, offset)
        if not offset and os.path.samestat(os.fstat(fd), path.stat()):
            with path.open("ab") as stream:
                stream.write(b"m")
        return data

    monkeypatch.setattr(os, "pread", grow)
    if other_video:
        assert invoke(capsys)["kind"] == "video"
    else:
        result = invoke(capsys, 3)
        assert result["reason"] == "size" and result["need"] == len(clip())
        assert len(clip()) - 4 <= result["have"] <= path.stat().st_size
    assert path.stat().st_size > len(clip()) - 4


@pytest.mark.parametrize(
    "data",
    [
        clip() + b"x",
        clip() + bytes(8),
        clip() + b"\0\0\0\x01free",
        clip() + b"\0\0\0\x07free",
        box(b"ftyp", b""),
        clip(),
    ],
)
def test_bad_boundaries_or_no_hole_support(tablet, capsys, data):
    tablet.add(data=data)
    if data == clip():
        tablet.hole = -1
    assert invoke(capsys, 1)["reason"] == "unsupported"
    assert not tablet.transfers


def test_nothing_playing(tablet, capsys):
    tablet.picture(1)
    tablet.links = [OTHER_LINK, "/other/" + CACHE + "/video/secret"]
    assert invoke(capsys, 5)["reason"] == "no_active_media"
    assert not tablet.transfers and not logs() and not list(Path("process").glob("*"))
    assert ["-s", "127.0.0.1:15557", "exec-out", "screencap", "-p"] in [a[1:] for a in tablet.calls]
    assert any(
        a[4] == "redroid-m5-rebuild" and a[9] == "redroid-wechat-galaxy"
        for a in tablet.calls
        if Path(a[0]).name == "limactl"
    )


def test_match_current_video(tablet, capsys):
    for name, num, score in (("xWT111", 1, 0.13), ("xWR111", 2, 0.79), ("anything", 3, 0.07)):
        data = clip(bytes([num]))
        tablet.add(name, data)
        tablet.scores[data] = score
    tablet.add("finder_video_img_bgm_1", b"never parse")
    tablet.add("duplicate", clip(b"\x02"))
    tablet.add("partial", clip()[:-1])
    (tablet.video / "closed").write_bytes(clip())
    result = invoke(capsys)
    assert Path(result["path"]).read_bytes() == clip(b"\x02")
    assert len(tablet.transfers) == 4


def video_moments(tablet, moments):
    tablet.add()
    tablet.on_screen = lambda n: tablet.sleep(1)
    tablet.times = sorted(set(tablet.times).union(*moments))
    for i, hits in enumerate(moments):
        tablet.cells[i] = [0.50 if t in hits else 0.49 for t in tablet.times for _ in range(9)]
        pose = tablet.screen_details[i] = detail(moments.index(hits))
        for t in hits:
            tablet.frame_details[tablet.times.index(t)] = pose


def test_video_observation_spans_eight_seconds(tablet, capsys):
    tablet.add()
    tablet.on_screen = lambda n: tablet.sleep(2)
    assert invoke(capsys)["status"] == "saved"
    assert tablet.screens == [0, 3, 6, 9]


def check_unconfirmed_video(tablet, capsys, partials):
    for i in range(partials):
        tablet.add(f"partial-{i}", clip()[:-2])
    result = invoke(capsys, 3 if partials == 1 else 4)
    assert result["kind"] == "video"
    assert result["reason"] == ("no_match", "size", "multiple_candidates")[partials]
    if partials == 1:
        assert (result["have"], result["need"], result["duration_s"]) == (
            len(clip()) - 2,
            len(clip()),
            12.5,
        )
    assert len(tablet.transfers) == 1
    assert not logs() and not list(Path("download").glob("*"))


@pytest.mark.parametrize("partials", [0, 1, 2])
def test_disconnected_video_moments(tablet, capsys, partials):
    # Each pair works in isolation, but the middle screenshot would need two different poses.
    video_moments(tablet, [{0}, {2}, {1, 4}, {3}, {5}])
    check_unconfirmed_video(tablet, capsys, partials)


@pytest.mark.parametrize("partials", [0, 1, 2])
def test_stalled_video(tablet, capsys, partials):
    video_moments(tablet, [set(range(8))] * 5)
    tablet.frame_details.clear()  # The screenshots freeze while every video frame differs.
    check_unconfirmed_video(tablet, capsys, partials)


@pytest.mark.parametrize(
    "moments,code",
    [
        ([{0}, {1.4, 2.6}, {5.2}, {6.6}, {1.123991}], 0),
        ([{0}, {2.7}, {4.7}, {6.7}, {1.223991}], 4),
        ([{0}, {1.3}, {3.3}, {5.3}, {7.3}], 4),
        ([{3}] * 5, 4),
        ([set(range(8))] * 5, 0),
    ],
    ids=["loop-at-limit", "too-fast", "too-slow", "paused", "still"],
)
def test_video_playback_clock(tablet, capsys, moments, code):
    video_moments(tablet, moments)
    result = invoke(capsys, code)
    assert tablet.screens == [0, 2, 4, 6, 8]
    if code:
        assert result["reason"] == "no_match"
        assert not logs() and not list(Path("download").glob("*"))
    else:
        assert result["status"] == "saved" and Path(result["path"]).read_bytes() == clip()


@pytest.mark.parametrize(
    "frame,screen,code",
    [
        ((0, 0), (3, 0), 4),
        ((0, 0), (0, 0), 0),
        ((3, 0), (3, 0), 0),
        ((3, 0), (0, 3), 4),
        ((3, 0), (7, 12), 0),  # 0.50076
        ((3, 0), (10, 17), 4),  # 0.49967
        ((0, 0), (1, 1), 0),  # Exactly 0.50 with the stabilizer.
    ],
)
def test_video_change(tablet, capsys, frame, screen, code):
    tablet.add()
    tablet.frame_details = dict(enumerate([detail(*frame), detail(0)] * 4))
    tablet.screen_details = dict(enumerate([detail(0), detail(*screen, offset=5)] * 5))
    result = invoke(capsys, code)
    if code:
        assert result["reason"] == "no_match"
        assert not logs() and not list(Path("download").glob("*"))
    else:
        assert result["status"] == "saved" and Path(result["path"]).read_bytes() == clip()
    assert sum("rawvideo" in a and "-ss" in a for a in tablet.calls) == len(tablet.screens)


@pytest.mark.parametrize("args", [(), FILTER])
def test_video_clock_and_change_need_same_pair(tablet, capsys, args):
    video_moments(tablet, [{0, 1}, {2}, {4}, {6}, {0.523991}])
    tablet.frame_details[0] = detail(6)  # Only 0 -> 2 fits the clock, only 1 -> 2 fits the change.
    if args:
        old = tablet.picture(1).read_bytes()
        tablet.scores[old] = 0.1
    assert invoke(capsys, 4, *args)["reason"] == "no_match"
    assert tablet.screens == [0, 2, 4, 6, 8]
    if args:
        assert tablet.compared[:5] == [clip()] * 5
        assert Counter(tablet.compared) == {clip(): 10, old: 5}
        assert sum("rawvideo" in a and "-ss" in a for a in tablet.calls) == 10
    assert not logs() and not list(Path("download").glob("*"))


def test_video_change_keeps_only_reachable_frames(tablet, capsys):
    video_moments(tablet, [{0}, {2, 2.5}, {4}, {6}, {0.523991}])
    # Both middle frames fit the clock. Only 2 s fits the first change, only 2.5 s the next.
    tablet.frame_details[tablet.times.index(2)] = detail(6)
    tablet.frame_details[tablet.times.index(2.5)] = detail(-2)
    check_unconfirmed_video(tablet, capsys, 0)


@pytest.mark.parametrize("empty", [True, False])
def test_invalid_video_frames(tablet, capsys, empty):
    tablet.add()
    if empty:
        tablet.frame_details = dict.fromkeys(range(8), b"")
    else:
        tablet.frame_details[7] = b"x"
    assert invoke(capsys, 1)["reason"] == "tool_error"
    assert not logs() and not list(Path("download").glob("*"))


@pytest.mark.parametrize("code", [0, 4])
def test_video_clock_skips_plain_screen(tablet, capsys, code):
    video_moments(tablet, [{0}, set(), {5}, {6}, {0.523991}])
    tablet.on_screen = lambda n: tablet.sleep([1, 2, 0, 1, 0][n - 1])
    tablet.scores[clip()] = [0.9, 0.01, 0.9, 0.9, 0.9]
    tablet.details[1] = bytes([128]) * (146 * 142)
    if code:
        tablet.screen_details[0] = detail(6)
        assert invoke(capsys, 4)["reason"] == "no_match"
        assert not logs() and not list(Path("download").glob("*"))
    else:
        assert invoke(capsys)["status"] == "saved"
    assert tablet.screens == [0, 2, 5, 6, 8]
    assert sum("rawvideo" in a and "-ss" in a for a in tablet.calls) == 4


def test_video_grids_need_same_frame(tablet, capsys):
    video_moments(tablet, [{0, 2.25}, {2}, {4}, {6}, {0.523991}])
    tablet.fine_cells[1] = [0.50 if t == 2.25 else 0.49 for t in tablet.times for _ in range(81)]
    tablet.details[1] = bytes([124, 132]) * (146 * 142 // 2)
    assert invoke(capsys, 4)["reason"] == "no_match"
    assert sum("rawvideo" in a and "-ss" in a for a in tablet.calls) == 4
    assert not logs() and not list(Path("download").glob("*"))


def test_video_last_frame_clamps_cell_index(tablet, capsys):
    video_moments(tablet, [{1}, {3}, {5}, {7}, {1.523991}])
    for cells, size in ((tablet.cells, 9), (tablet.fine_cells, 81)):
        cells[3] = [0.49] * (len(tablet.times) * size) + [0.50] * size
    assert invoke(capsys)["status"] == "saved"
    assert tablet.screens == [0, 2, 4, 6, 8]


@pytest.mark.parametrize("duration", [7.476009, 150, 1200])
def test_video_sampling_rate(tablet, capsys, duration):
    tablet.add()
    tablet.best_time = 0.1 if duration < 10 else duration / 2
    if duration < 10:
        tablet.times.insert(1, tablet.best_time)
    else:
        tablet.times = [tablet.best_time + i for i in range(-5, 5)]
    tablet.cells[0] = [0.1] * 9 + [0.5] * 9 + [0.1] * 9
    tablet.tools.rules[0] = ("-show_streams", PROBE_OUTPUT.replace("7.476009", str(duration)))
    invoke(capsys)
    calls = [a for a in tablet.calls if "-filter_complex" in a]
    assert len(calls) == 3 * len(tablet.screens)
    assert tablet.match_timeouts == [max(180, duration)] * len(calls)
    for i in range(len(tablet.screens)):
        whole, coarse, fine = [
            a for a in calls if Path(a[a.index("-filter_complex") - 1]).name == f"screen-{i}.png"
        ]
        assert "-ss" not in whole and "-t" not in whole and "-r" not in whole
        for cells, size in ((coarse, 9), (fine, 81)):
            assert "-r" not in cells
            seek = cells[cells.index("-ss") : cells.index("-i")]
            assert seek == ["-ss", f"{max(0, tablet.best_time - 5):.6f}", "-t", "10"]
            assert f"loop=-1:{size}," in cells[cells.index("-filter_complex") + 1]


@pytest.mark.parametrize("case", ["video", "pictures", "conflict", "first-error"])
def test_screen_comparisons_out_of_order(tablet, capsys, monkeypatch, case):
    if case == "pictures":
        first, second, _ = picture_post(tablet, order=(2, 2, 2, 3, 3, 1))
        stamp(first, OPENED)
        stamp(second, OPENED)
    else:
        tablet.add()
        tablet.picture(1)  # Only a miss can bring this old picture into the comparison.
        if case in ("conflict", "first-error"):
            tablet.add("other", clip(b"other"))
            tablet.scores[clip()] = [0.9, 0.1] + [0.9] * 7
            tablet.scores[clip(b"other")] = [0.1, 0.9] + [0.1] * 7

    active = peak = 0
    lock = Lock()
    earlier_started = Event()
    later_done = Event()
    finished = []
    match = redroid.match

    def tracked(screen, **kwargs):
        try:
            return match(screen, **kwargs)
        finally:
            with lock:
                finished.append(screen.stem)
            if screen.stem == "screen-1":
                later_done.set()

    def run(argv, **kw):
        nonlocal active, peak
        if Path(argv[0]).name != "ffmpeg":
            if argv[-1].startswith("image-") and len(tablet.transfers) == 2:
                # Round one is over before the missing page is fetched.
                assert active == 0 and len(finished) == 6
            return tablet.run(argv, **kw)
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            if "-filter_complex" in argv:
                screen = Path(argv[argv.index("-filter_complex") - 1]).stem
                if screen == "screen-1":
                    assert earlier_started.wait(5)
                if screen == "screen-0":
                    earlier_started.set()
                    assert later_done.wait(5)
                    if case == "first-error":
                        raise subprocess.TimeoutExpired(argv, 1)
                if screen == "screen-2" and case == "conflict":
                    # The earlier pair disagrees before this tool failure.
                    raise subprocess.TimeoutExpired(argv, 1)
            return tablet.run(argv, **kw)
        finally:
            with lock:
                active -= 1

    publish = redroid.publish

    def checked_publish(*args, **kwargs):
        assert active == 0 and len(finished) == (12 if case == "pictures" else 9)
        return publish(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(redroid, "match", tracked)
    monkeypatch.setattr(redroid, "publish", checked_publish)
    code = {"first-error": 1, "conflict": 4}.get(case, 0)
    result = invoke(capsys, code, *FILTER)
    assert len(tablet.screens) >= 6 and 2 <= peak <= 5 and active == 0
    assert finished.index("screen-1") < finished.index("screen-0")
    if code:
        assert result["reason"] == ("tool_error" if code == 1 else "multiple_candidates")
        assert not logs() and not list(Path("download").glob("*"))
    elif case == "video":
        assert result["kind"] == "video" and Path(result["path"]).read_bytes() == clip()
    else:
        assert [p.read_bytes() for p in sorted(Path(result["path"]).glob("*.png"))] == [
            PNG + bytes([i]) for i in (1, 2, 3)
        ]
    if case != "pictures":
        assert not tablet.decoded


@pytest.mark.parametrize("clear", [0, 8])
def test_one_clear_frame_confirms_video(tablet, capsys, clear):
    tablet.add()
    tablet.scores[clip()] = [0.8 if i == clear else 0.02 for i in range(9)]
    tablet.details = {i: bytes([128]) * (146 * 142) for i in range(9) if i != clear}
    assert invoke(capsys)["kind"] == "video"


@pytest.mark.parametrize("partials", [0, 1, 2])
def test_shared_intro_does_not_confirm_video(tablet, capsys, partials):
    tablet.add()
    for i in range(partials):
        tablet.add(f"partial-{i}", clip()[:-2])
    tablet.scores[clip()] = [0.9, 0.06, 0.04, 0.05, 0.02] + [0.02] * 4
    tablet.details = {i: bytes([124, 132]) * (146 * 142 // 2) for i in range(1, 9)}
    result = invoke(capsys, 3 if partials == 1 else 4)
    assert result["kind"] == "video"
    assert result["reason"] == ("no_match", "size", "multiple_candidates")[partials]
    if partials == 1:
        assert (result["have"], result["need"]) == (len(clip()) - 2, len(clip()))
    assert not logs() and not list(Path("download").glob("*"))


@pytest.mark.parametrize("partial", [False, True])
def test_video_cell_mismatch(tablet, capsys, partial):
    tablet.add()
    if partial:
        tablet.add("partial", clip()[:-2])
    # Each frame fails a different cell. Combining the best cells would pass.
    tablet.cells[4] = [0.9] * 8 + [0.49, 0.49] + [0.9] * 8
    tablet.details[4] = bytes([124, 132]) * (146 * 142 // 2)
    result = invoke(capsys, 3 if partial else 4)
    assert result["kind"] == "video"
    assert result["reason"] == ("size" if partial else "no_match")
    if partial:
        assert (result["have"], result["need"]) == (len(clip()) - 2, len(clip()))
    assert not logs() and not list(Path("download").glob("*"))


@pytest.mark.parametrize("case", ["old", "bar"])
@pytest.mark.parametrize("partials", [0, 1, 2])
def test_unconfirmed_video_reason(tablet, capsys, case, partials):
    tablet.add()
    for i in range(partials):
        tablet.add(f"partial-{i}", clip()[:-2])
    tablet.scores[clip()] = [0.9] * 8 + [0.05]
    tablet.details[8] = bytes([124, 132]) * (146 * 142 // 2)
    if case == "old":
        tablet.picture(1).write_bytes(b"RIFF")
    else:
        tablet.frames = [unreadable_bar()]
    result = invoke(capsys, 3 if partials == 1 else 4)
    assert result["kind"] == "video"
    assert result["reason"] == ("no_match", "size", "multiple_candidates")[partials]
    if partials == 1:
        assert (result["have"], result["need"]) == (len(clip()) - 2, len(clip()))
    assert not logs() and not list(Path("download").glob("*"))


@pytest.mark.parametrize("delta,code", [(1, 0), (2, 4)])
def test_unmatched_frame_detail_limit(tablet, capsys, delta, code):
    tablet.add()
    tablet.scores[clip()] = [0.8, 0.02, 0.8, 0.8, 0.02] + [0.8] * 4
    tablet.details[1] = bytes([128]) * (146 * 142)
    # Standard deviations of 0.83 and 1.12 around the one-level cutoff.
    tablet.details[4] = bytes([127, 129, 128 - delta, 128]) * (146 * 142 // 4)
    result = invoke(capsys, code)
    if code:
        assert result["reason"] == "no_match" and not logs()
    else:
        assert result["kind"] == "video"


@pytest.mark.parametrize("other", ["video", "picture"])
def test_conflicting_screens_do_not_save_preload(tablet, capsys, other):
    tablet.add()
    second = tablet.add("preload", clip(b"other")) if other == "video" else tablet.picture(1)
    tablet.scores[clip()] = [0.9] + [0.1] * 8
    tablet.scores[second.read_bytes()] = [0.1] * 8 + [0.9]
    assert invoke(capsys, 4)["reason"] == "multiple_candidates"
    assert not logs() and not list(Path("download").glob("*"))


def test_partial_video_competes_with_single_picture(tablet, capsys):
    tablet.add(data=clip()[:-1])
    tablet.picture(1)
    assert invoke(capsys, 4)["reason"] == "multiple_candidates"
    assert not logs() and not list(Path("process").glob("*"))


def test_no_match(tablet, capsys):
    tablet.add()
    tablet.scores[clip()] = 0.41
    assert invoke(capsys, 4)["reason"] == "no_match"
    tablet.add("second", clip()[:-2])
    assert invoke(capsys, 3)["have"] == len(clip()) - 2
    tablet.add("third", clip()[:-1])
    assert invoke(capsys, 4)["reason"] == "multiple_candidates"


def test_two_close_scores(tablet, capsys):
    tablet.add()
    tablet.add("second", clip(b"2"))
    tablet.scores = {clip(): 0.72, clip(b"2"): 0.65}
    assert invoke(capsys, 4)["reason"] == "close_scores"
    tablet.scores = {clip(): 0.5, clip(b"2"): 0.4}
    assert Path(invoke(capsys)["path"]).read_bytes() == clip()


def logs():
    return [
        json.loads(line)
        for log in pipeline.capture_logs(Path("capture"), name="redroid")
        for line in log.read_bytes().splitlines()
    ]


def failed_copy(capsys):
    Path("download").mkdir()
    old = Path("download/old.mp4")
    old.write_bytes(b"keep")
    result = invoke(capsys, 1)
    assert not logs()
    assert list(Path("download").iterdir()) == [old] and old.read_bytes() == b"keep"
    return result["reason"]


def test_file_vanishes_during_copy(tablet, capsys):
    tablet.before_copy = tablet.add().unlink
    assert failed_copy(capsys) == "source_changed"


@pytest.mark.parametrize("short", [True, False])
def test_hash_mismatch(tablet, capsys, short):
    tablet.add()
    tablet.alter = lambda data: data[1:] if short else b"!" + data[1:]
    assert failed_copy(capsys) == "hash_mismatch"


@pytest.mark.parametrize(
    "change", ["replace", "grow", "mtime", "during", "mid-replace", "mid-grow"]
)
def test_source_changes_during_copy(tablet, capsys, change, monkeypatch):
    path = tablet.add()

    def mutate():
        if change in ("replace", "mid-replace"):
            other = path.with_name("replacement")
            other.write_bytes(clip())
            other.replace(path)
        elif change == "mtime":
            os.utime(path, (10, 10))
        elif change == "during":
            path.unlink()
        else:
            with path.open("ab") as stream:
                stream.write(b"extra")

    def during_copy():
        pread = os.pread

        def race(fd, n, offset):
            if n != len(clip()):
                return pread(fd, n, offset)
            data = pread(fd, n // 2, offset)
            mutate()
            return data

        monkeypatch.setattr(os, "pread", race)

    tablet.before_copy = mutate if change in ("replace", "grow", "mtime") else during_copy
    assert failed_copy(capsys) == "source_changed"


def test_already_saved(tablet, capsys):
    tablet.add()
    saved = invoke(capsys, 0, "--title", "合成标题", "--author", "作者")
    [row] = logs()
    assert row["title"] == "合成标题" and row["author"] == "作者" and row["card_date"] == DATE
    assert row["duration_s"] == 7.476009 and row["sha256"] == hashlib.sha256(clip()).hexdigest()
    assert row["kind"] == "video" and row["source"] == "Redroid"
    assert row["name"] == Path(saved["path"]).name
    assert datetime.fromisoformat(row["saved_at"]).utcoffset() == timedelta()
    assert not pipeline.capture_logs(Path("capture")) and CACHE not in json.dumps(row)
    again = invoke(capsys, 0, "--title", "新", date="2026-01-01")
    assert again == saved | {"status": "already_saved"}
    assert logs() == [row] and len(list(Path("download").iterdir())) == 1
    dest = Path(again["path"])
    dest.write_bytes(b"damaged")
    assert invoke(capsys, 1)["reason"] == "conflict"
    assert dest.read_bytes() == b"damaged"
    dest.unlink()
    assert invoke(capsys, 1)["reason"] == "conflict"
    assert logs() == [row]


@pytest.mark.parametrize(
    "value",
    [LINK, None, "secret", "--secret", LINK + "?", LINK + "x" * 54],
    ids=["valid", "omitted", "invalid", "dash", "query", "long"],
)
def test_save_share_link(tablet, capsys, value):
    tablet.add()
    option = [] if value is None else [f"--share-link={value}"]
    assert main(["redroid-save", "--card-date", DATE, *option]) == 0
    out, err = capsys.readouterr()
    assert len(out.splitlines()) == 1 and json.loads(out)["status"] == "saved"
    assert "secret" not in out + err and "weixin" not in out + err
    assert {"share_link", "share_reason"}.isdisjoint(json.loads(out))
    [record] = logs()
    if value is None:
        assert "share_link" not in record and "share_reason" not in record and not err
    elif value == LINK:
        assert record["share_link"] == LINK and record["share_reason"] is None and not err
    else:
        assert record["share_link"] is None and record["share_reason"] == "format"
        assert len(err.splitlines()) == 1 and value not in json.dumps(record)
    assert main(["redroid-save", "--card-date", DATE, "--share-link", LINK + "2"]) == 0
    out, err = capsys.readouterr()
    assert len(out.splitlines()) == 1 and json.loads(out)["status"] == "already_saved"
    assert "weixin" not in out + err and {"share_link", "share_reason"}.isdisjoint(json.loads(out))
    assert len(err.splitlines()) == 1 and "not recorded" in err and logs() == [record]


@pytest.mark.parametrize(
    "title,author,slug",
    [
        ("合成/标题?", "who", "合成-标题"),
        ("", "a / b", "a-b"),
        ("///", "?", "video"),
        ("试" * 70, "", "试" * 60),
    ],
)
def test_redroid_names(tablet, capsys, title, author, slug):
    tablet.add()
    digest = hashlib.sha256(clip()).hexdigest()
    path = Path(invoke(capsys, 0, "--title", title, "--author", author)["path"])
    assert path.name == f"{DATE}-{slug}-{digest[:10]}.mp4"


def test_redroid_result(tablet, capsys):
    tablet.add()
    digest = hashlib.sha256(clip()).hexdigest()
    args = ["--vm", "my-vm", "--tablet", "test", "--serial", "local:123", "--title", "私有"]
    result = invoke(capsys, 0, *args)
    assert result == dict(
        status="saved",
        kind="video",
        duration_s=7.476009,
        sha256=digest,
        path=str(Path("download").absolute() / f"{DATE}-私有-{digest[:10]}.mp4"),
        have=None,
        need=None,
        reason=None,
    )
    for a in tablet.calls:
        if Path(a[0]).name == "limactl":
            assert a[4] == "my-vm" and a[9] == "test" and DATE not in a and "私有" not in a
        elif Path(a[0]).name == "adb":
            assert a[2] == "local:123"


@pytest.mark.parametrize("error", [PermissionError, ValueError, RuntimeError, KeyboardInterrupt])
def test_redroid_conflict_and_failed_log(tablet, capsys, monkeypatch, error):
    tablet.add()
    Path("download").mkdir()
    path = Path("download") / f"{DATE}-video-{hashlib.sha256(clip()).hexdigest()[:10]}.mp4"
    path.write_bytes(b"keep")
    assert invoke(capsys, 1)["reason"] == "conflict"
    assert path.read_bytes() == b"keep" and not logs()

    def fail(*args):
        raise error("secret")

    monkeypatch.setattr("wx_dlh.capture.CaptureLog.append", fail)
    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            invoke(capsys, 1, "--title", "other")
    else:
        assert invoke(capsys, 1, "--title", "other")["reason"] == "tool_error"
    assert list(Path("download").iterdir()) == [path]


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="real frame correlation requires ffmpeg and ffprobe",
)
@pytest.mark.parametrize(
    "case",
    [
        "motion",
        "timestamp",
        "letterbox",
        "white",
        "black",
        "blank",
        "sides-black",
        "sides-white",
        "border-black",
        "border-white",
        "video-half",
        "video-quarter",
        "picture-half",
        "picture-quarter",
        "video-window",
        "picture-window",
        "video-inset",
        "picture-inset",
        "video-soft",
        "picture-soft",
        "video-black",
        "fast-motion",
        "small-motion",
        "slideshow",
        "2fps",
        "first-frame",
    ],
)
def test_redroid_real_ssim(tmp_path, case):
    def render(name, source, *, picture=False, at="1"):
        path = tmp_path / (name + (".png" if picture else ".mp4"))
        screen = tmp_path / f"{name}-screen.png"
        display = "scale=1168:-2,pad=1168:1866:0:888-ih/2"
        encode = ["-frames:v", "1"] if picture else ["-c:v", "mpeg4"]
        if case == "timestamp":
            encode += ["-fps_mode", "passthrough"]
        seek = [] if picture else ["-ss", at]
        for args in [
            ["-f", "lavfi", "-i", source, *encode, str(path)],
            [*seek, "-i", str(path), "-vf", display, "-frames:v", "1", str(screen)],
        ]:
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *args], check=True, timeout=20)
        return path, screen

    overlay = "[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2"
    if case == "timestamp":
        source = "testsrc2=s=584x600:r=4:d=8,select='not(eq(n,12))'"
        video, screen = render("moving", source, at="6.25")
        candidate = redroid.Candidate(media.probe(video), "video")
        moments = {}
        assert redroid.match(screen, videos=[candidate], moments=moments) == candidate
        picture, frames = moments[screen]
        assert 6.25 in dict(frames)
        crop = redroid._detail_crop(1168, 1092, 0, 288)
        assert picture == redroid._gray_crop(screen, crop, 146 * 136)
        # Dropping frame 12 leaves frame 24 at 6.25 s, five seconds into the search.
        filters = "select='eq(n,24)',scale=1168:1200," + redroid._detail_crop(1168, 1092, 0, 0)
        assert dict(frames)[6.25] == redroid._gray_crop(video, filters, 146 * 136)
        return

    if case == "fast-motion":
        source = (
            "color=black:s=584x600:r=30:d=2,drawgrid=w=24:h=24:t=4:c=white[bg];"
            "color=black:s=1320x272:r=30:d=2,drawgrid=w=128:h=48:t=8:c=white,"
            "crop=584:272:12*n:0"
        )
        video, screen = render("fast", source + overlay)
        # At 10 fps the scan skips frame 30 and favors a similar grid at 0.6 s.
        info = replace(media.probe(video), duration=190)
        candidate = redroid.Candidate(info, "video")
        assert redroid.match(screen, videos=[candidate]) == candidate
        return

    if case == "small-motion":
        # The grid favors the first second, but the dot reaches its cell after frame 100.
        background = (
            "color=black:s=584x600:r=30:d=4.2,drawgrid=w=24:h=24:t=4:c=white,"
            "drawbox=0:160:iw:220:black:fill"
        )
        dot = ",drawbox=300:260:24:24:white:fill"
        source = (
            f"{background},drawbox=0:0:iw:160:black@0.6:fill:enable='gte(t,1)',"
            "drawbox=100:260:24:24:white:fill:enable='lt(t,4)'"
            f"{dot}:enable='gte(t,4)'"
        )
        video, _ = render("moving", source)
        _, screen = render("reference", background + dot, picture=True)
        candidate = redroid.Candidate(media.probe(video), "video")
        _, at, _ = redroid.similarity(candidate.info, screen, video=True)
        assert 0.2 < 4 - at <= 5
        assert redroid.match(screen, videos=[candidate]) == candidate
        return

    if case.startswith(("video-", "picture-")):
        picture = case.startswith("picture")
        soft = case.endswith(("-soft", "-black"))
        frame = "568x646" if case.endswith("-inset") else "584x600"
        template = f"color=black:s={frame}:r=4:d=2,drawgrid=w=24:h=24:t=4:c=white[bg];"
        if case.endswith("-inset"):
            # The 16:9 inset spans about 85% of the width and 41% of the visible area.
            content = "testsrc2=s=480x270:r=4:d=2,drawbox=c=gray@0.5:t=fill"
            overlay = "[fg];[bg][fg]overlay=(W-w)/2:106"
        elif case.endswith("-window"):
            # Straddle the lower grid line so every 3x3 cell includes some shared pattern.
            content = "testsrc2=s=584x272:r=4:d=2"
            overlay = "[fg];[bg][fg]overlay=0:228"
        elif soft:
            content = (
                "nullsrc=s=584x272:r=4:d=2,geq=lum='45+4*sin(X/7)*sin(Y/7)':cb=128:cr=128,"
                "format=yuv420p"
            )
        else:
            size = "416x384" if case.endswith("-half") else "292x272"
            template = "testsrc2=s=584x600:r=4:d=2,drawgrid=w=24:h=24:t=4:c=white[bg];"
            content = f"testsrc2=s={size}:r=4:d=2"
        other = content + ",hflip"
        if case == "video-black":
            other = "testsrc2=s=584x272:r=4:d=2,drawbox=c=black:t=fill:enable='eq(n,4)'"
        right, screen = render("right", template + content + overlay, picture=picture)
        wrong, second = render("wrong", template + other + overlay, picture=picture)
        if soft:
            detail = redroid._detail_crop(1168, 1092, 0, 288, grid=3).split(",untile=")[0]
            for shot in (screen, second):
                for x in (0, 49, 98):
                    cell = redroid._gray_crop(shot, f"{detail},crop=49:45:{x}:45", 49 * 45)
                    if shot == second and case == "video-black":
                        assert pstdev(cell) < 1
                    else:
                        assert pstdev(cell) > 1
        for path in (right, wrong):
            candidate = redroid.Candidate(media.probe(path), path.stem)
            pool = {"pictures" if picture else "videos": [candidate]}
            assert redroid.match(screen, **pool) == (candidate if path == right else None)
        return

    if case in {"slideshow", "2fps", "first-frame"}:
        rate, at = {"slideshow": ("1/40", "40"), "2fps": (2, "1"), "first-frame": (30, "0")}[case]
        duration = 80 if case == "slideshow" else 2
        video, screen = render("slow", f"testsrc2=s=584x600:r={rate}:d={duration}", at=at)
        candidate = redroid.Candidate(media.probe(video), "video")
        assert redroid.match(screen, videos=[candidate]) == candidate
        return

    if case.startswith(("sides-", "border-")):
        layout, ink = case.split("-")
        paper = "white" if ink == "black" else "black"
        height = 600 if layout == "sides" else 400
        background = f"color={paper}:s=344x{height}:r=4:d=2"
        pad = f",pad=584:600:120:{(600 - height) // 2}:{ink}"
        clips = []
        for name, boxes in [
            ("left", ("40:80:16:120", "56:184:80:16", "88:264:48:48")),
            ("right", ("168:48:128:32", "192:144:72:72", "240:288:56:48")),
        ]:
            shapes = "".join(f",drawbox={box}:{ink}:fill" for box in boxes)
            video, screen = render(name, background + shapes + pad)
            clips.append((media.probe(video), screen))
        (left, first), (right, second) = clips
        assert redroid.similarity(left, first, video=True)[0] >= 0.50
        assert redroid.similarity(right, second, video=True)[0] >= 0.50
        assert redroid.similarity(left, second, video=True)[0] < 0.50
        assert redroid.similarity(right, first, video=True)[0] < 0.50
        return

    source = "testsrc2=s=584x600:r=4:d=2"
    if case == "letterbox":
        source = "testsrc2=s=584x120:r=4:d=2,pad=584:600:0:240"
    elif case != "motion":
        source = f"color={'white' if case == 'white' else 'black'}:s=584x600:r=4:d=2"
        if case != "blank":
            # A block letter H without a font dependency.
            ink = "black" if case == "white" else "white"
            for box in ("80:220:12:100", "140:220:12:100", "80:264:72:12"):
                source += f",drawbox={box}:{ink}:fill"
    video, screen = render("clip", source)
    info = media.probe(video)
    score, _, _ = redroid.similarity(info, screen, video=True)
    assert redroid.nearly_plain(screen) == (case == "blank")
    if case == "blank":
        assert score < 0.50
        return
    assert score > 0.95
    candidate = redroid.Candidate(info, "clip")
    assert redroid.match(screen, videos=[candidate]) == candidate
    if case != "motion":
        other = tmp_path / "other.png"
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", str(screen), "-vf", "hflip", str(other)],
            check=True,
            timeout=20,
        )
        assert redroid.similarity(info, other, video=True)[0] < 0.50
        return
    for ext in ("png", "jpg"):
        original = tmp_path / ("original." + ext)
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-ss",
                "1",
                "-i",
                str(video),
                "-frames:v",
                "1",
                str(original),
            ],
            check=True,
            timeout=20,
        )
        raw = original.rename(tmp_path / (ext + ".raw"))
        decoded = tmp_path / (ext + ".png")
        redroid.decode_image(raw, decoded)
        info = media.probe(decoded)
        assert (info.width, info.height) == (584, 600)
        assert redroid.similarity(info, screen, video=False)[0] > 0.9


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "parent",
        "symlink",
        "hardlink",
        "swap",
        "directory",
        "fifo",
        "/",
        "..",
        "../secret",
        "bad\\name",
        "/secret",
        "",
    ],
)
def test_vm_reader_scope(tablet, case, monkeypatch):
    sentinel = tablet.finder / "tmp" / "secret"
    sentinel.parent.mkdir()
    sentinel.write_bytes(b"private")
    item = tablet.video / "allowed"
    if case == "parent":
        tablet.video.rmdir()
        tablet.video.symlink_to(sentinel.parent, target_is_directory=True)
        item = tablet.video / "secret"
    elif case == "symlink":
        item.symlink_to(sentinel)
    elif case == "hardlink":
        item = tablet.add("private-name")
        token = scan(tablet)["videos"][0]["token"]
        (sentinel.parent / "second").hardlink_to(item)
        assert item.stat().st_nlink == 2
    elif case == "directory":
        item.mkdir()
    elif case == "fifo":
        os.mkfifo(item)
    elif case in {"valid", "swap"}:
        item.write_bytes(clip())
    else:
        item = None
    tablet.links = [str(tablet.video) + "/" + (item.name if item else case)]
    tablet.links.append(str(sentinel))

    def snapshot():
        return {
            p: (
                p.lstat().st_mtime_ns,
                p.read_bytes() if p.is_file() and not p.is_symlink() else None,
            )
            for p in tablet.data.rglob("*")
        }

    before = snapshot()
    opened = []
    listed = []
    inspected = []
    writes = []
    original = os.open
    original_list = os.listdir
    original_stat = os.stat
    unlink = os.unlink
    symlink = os.symlink

    def record(name, flags, *, dir_fd=None):
        assert flags & os.O_NOFOLLOW
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
            writes.append(name)
        if not flags & os.O_DIRECTORY:
            assert flags & os.O_NONBLOCK
            if os.O_NOATIME:
                assert flags & os.O_NOATIME
            if case == "swap":
                unlink(item)
                symlink(sentinel, item)
        fd = original(name, flags, dir_fd=dir_fd)
        if not flags & os.O_DIRECTORY:
            opened.append(os.fstat(fd).st_ino)
        return fd

    def listing(fd):
        listed.append(os.fstat(fd).st_ino)
        return original_list(fd)

    def record_stat(*args, **kwargs):
        st = original_stat(*args, **kwargs)
        inspected.append(st.st_ino)
        return st

    script = redroid.vm_script()
    with monkeypatch.context() as m:
        m.setattr(os, "open", record)
        m.setattr(os, "listdir", listing)
        m.setattr(os, "stat", record_stat)
        for operation in [
            "rename",
            "replace",
            "remove",
            "unlink",
            "utime",
            "write",
            "mkdir",
            "rmdir",
        ]:
            m.setattr(os, operation, lambda *a, **kw: writes.append(a))
        code, out = tablet.execute(script, ["-", "tablet", "scan"])
        assert b"secret" not in out and b"private" not in out and b"/" not in out
        if case == "valid":
            assert code == 0
            token = json.loads(out)["videos"][0]["token"]
            assert tablet.execute(script, ["-", "tablet", token]) == (
                0,
                clip() + hashlib.sha256(clip()).digest(),
            )
            tablet.links = [str(sentinel)]
            result = scan(tablet)
            assert result["videos"] == result["pictures"] == []
        else:
            assert code != 0 and not out and not opened
            if case == "hardlink":
                assert code == 21
                assert tablet.execute(script, ["-", "tablet", token]) == (21, b"")
                assert not opened
    assert not writes
    assert sentinel.stat().st_ino not in opened + inspected
    if case == "swap":
        assert item.is_symlink() and sentinel.read_bytes() == b"private"
    else:
        assert snapshot() == before
    if case == "valid":
        assert set(listed) == {tablet.video.stat().st_ino, tablet.image.stat().st_ino}
        assert opened == [item.stat().st_ino] * 2


@pytest.mark.parametrize("link", [f"/data/{CACHE}/video/xWT111", OTHER_LINK])
def test_vm_reader_multiple_roots(tablet, capsys, link):
    tablet.add()
    tablet.links.append(link.replace("a" * 32, "B" * 32))
    assert invoke(capsys, 4)["reason"] == "multiple_candidates"
    assert not tablet.transfers


def bar(count, page, fraction=0.25, gap=13):
    strip = bytearray([100]) * (1168 * 25)
    pitch = (1115 + gap) / count
    for i in range(count):
        start = 27 + round(i * pitch)
        end = 27 + round((i + 1) * pitch) - gap
        for x in range(start, end):
            filled = i + 1 < page or (i + 1 == page and x - start < (end - start) * fraction)
            for y in (11, 12, 13):
                strip[y * 1168 + x] = 157 if filled else 116
    return bytes(strip)


def bar_band(strip, top=1618):
    """Keep single-strip fixtures, padding only at the screen/crop boundary."""
    if len(strip) == 1168 * 59:
        return strip
    assert len(strip) == 1168 * 25
    return bytes(1168 * (top - 1584)) + strip + bytes(1168 * (1618 - top))


@pytest.mark.parametrize(
    "top,count,page", [(1618, 10, 10), (1618, 12, 3), (1618, 5, 1), (1610, 9, 5), (1584, 8, 7)]
)
def test_three_position_bar(replay, top, count, page):
    replay.page = PLAYER
    replay.t.frames = [bar_band(bar(count, page), top)] * 2
    with patch.object(redroid, "_gray_crop", wraps=redroid._gray_crop) as crop:
        screen = redroid_run.Screen(SimpleNamespace(serial="test", tablet_date=DATE))
        assert screen.player() == (None, True)
        assert crop.call_count == 1 and crop.call_args.args[1] == "format=gray"
    assert redroid.read_screen_bar(screen.gray[1584 * 1168 : 1643 * 1168]) == (count, page)


def combine_bars(*strips):
    # Only the seven sampled rows carry ink, even in the overlapping windows.
    band = bytearray([100]) * (1168 * 59)
    for offset, strip in zip((0, 26, 34), strips, strict=True):
        if strip:
            band[(offset + 9) * 1168 : (offset + 16) * 1168] = strip[9 * 1168 : 16 * 1168]
    return bytes(band)


@pytest.mark.parametrize(
    "strips,expected",
    [
        ((1, "suspect", None), (4, 1)),
        (("suspect", None, "transition"), (4, None)),
        ((1, None, 1), "suspect"),
        ((None, 2, 3), "suspect"),
        ((1, 2, 3), "suspect"),
        ((None, "suspect", None), "suspect"),
        ((None, None, None), None),
    ],
)
def test_bar_screen_consensus(strips, expected):
    samples = {p: bar(4, p) for p in (1, 2, 3)}
    samples.update(suspect=unreadable_bar(), transition=bar(4, 1, 1))
    band = combine_bars(*(samples.get(key) for key in strips))
    if expected == "suspect":
        with pytest.raises(redroid.Stop, match="order_unconfirmed") as error:
            redroid.read_screen_bar(band)
        assert error.value.kind == "pictures"
    else:
        assert redroid.read_screen_bar(band) == expected


def test_bar_same_prior_at_exactly_three_positions():
    band = bar_band(dark_borders(), 1614)
    with patch.object(redroid, "read_bar", wraps=redroid.read_bar) as read:
        assert redroid.read_screen_bar(band, 8) is None
    assert [call.args for call in read.call_args_list] == [
        (band[y * 1168 : (y + 25) * 1168], 8) for y in (0, 26, 34)
    ]


@pytest.mark.parametrize("count", [2, 4, 6, 15])
def test_bar_position(count):
    for page in (1, 2, count):
        for fraction in (0.15, 0.8):
            assert redroid.read_bar(bar(count, page, fraction)) == (count, page)
    assert redroid.read_bar(bar(count, 1, 0)) == (count, 1)
    assert redroid.read_bar(bar(count, 1, 1)) == (count, None)


def test_bar_skips_page_edges():
    for fraction in (0.06, 0.93):
        assert redroid.read_bar(bar(13, 7, fraction)) == (13, None)


@pytest.mark.parametrize("background", [0, 100, 170, 235, 247, 249])
def test_bar_brightness_follows_background(background):
    # Levels measured on the tablet: 37 % of the way to white when played, 10 % when not.
    levels = {100: background, 157: 0.37, 116: 0.10}
    strip = bytes(
        round(v if v == background else background + v * (255 - background))
        for v in map(levels.get, bar(6, 3))
    )
    assert redroid.read_bar(strip) == (6, 3)


@pytest.mark.parametrize("top", [1584, 1610, 1618])
@pytest.mark.parametrize("background", [150, 153, 160, 171])
def test_bar_light_footer(top, background):
    scale = bytes.maketrans(
        bytes([100, 157, 116]),
        bytes(round(background + a * (255 - background)) for a in (0, 0.37, 0.10)),
    )
    assert redroid.read_screen_bar(bar_band(bar(6, 3).translate(scale), top)) == (6, 3)


@pytest.mark.parametrize(
    "top,played,unplayed,space",
    [
        (
            1618,
            [167, 175, 200, 199, 199, 175, 165],
            [167, 169, 176, 175, 175, 167, 165],
            [167, 167, 167, 166, 166, 165, 165],
        ),
        (1610, [156, 166, 193, 193, 193, 165, 155], [156, 159, 165, 165, 165, 157, 154], [156] * 7),
    ],
)
def test_bar_blended_edges(top, played, unplayed, space):
    strip = bytearray(bar(9, 5))
    for x, ink in enumerate(strip[11 * 1168 : 12 * 1168]):
        for y, value in enumerate({157: played, 116: unplayed, 100: space}[ink], 9):
            strip[y * 1168 + x] = value
    assert redroid.read_screen_bar(bar_band(strip, top)) == (9, 5)


@pytest.mark.parametrize("base,seed", [(247, 24), (250, 2)])
def test_bright_picture_noise_is_not_a_bar(base, seed):
    rng = random.Random(seed)
    strip = bytes(rng.randint(base - 3, base + 3) for _ in range(1168 * 25))
    assert redroid.read_bar(strip) is None


@pytest.mark.parametrize(
    "background,count,page",
    [("white-text", 13, 7), ("photo", 6, 3), ("dark-edges", 4, 2)],
)
def test_bar_over_detail(background, count, page):
    def pixel(x, y):
        if background == "white-text":
            # Upright and slanted strokes cross the strip on light paper.
            return 46 if x % 31 < 3 or (x + y // 3) % 53 < 2 else 235
        if background == "photo":
            return 35 + abs(x % 332 - 166) + (7 * x + 5 * y) % 15
        return 215 if (x - y // 4) % 47 < 3 else 18 + x % 29

    strip = bytearray()
    for index, ink in enumerate(bar(count, page)):
        y, x = divmod(index, 1168)
        base = pixel(x, y)
        alpha = {100: 0, 157: 0.37, 116: 0.10}[ink]
        strip.append(round(base + alpha * (255 - base)))
    assert redroid.read_bar(strip) == (count, page)


def cover(strip, start, end, value=100):
    damaged = bytearray(strip)
    for y in (11, 12, 13):
        damaged[y * 1168 + start : y * 1168 + end] = bytes([value]) * (end - start)
    return bytes(damaged)


def test_bar_half_the_midpoints_under_footer_text():
    strip = bar(8, 1).translate(bytes.maketrans(bytes([100, 157, 116]), bytes([160, 195, 170])))
    for left, right in [(66, 151), (363, 383), (645, 665), (898, 990)]:
        strip = cover(strip, left, right, 180)
    row = strip[12 * 1168 + 27 : 12 * 1168 + 1142]
    assert row.count(180) == 217
    assert all(160 in row[x - 13 : x] for x in range(141, 1115, 141))
    assert sum(row[x] in (195, 170) for x in range(64, 1115, 141)) == 4
    assert redroid.read_bar(strip) == (8, 1)
    for left, right in [(222, 242), (155, 168)]:
        with pytest.raises(redroid.Stop, match="order_unconfirmed"):
            redroid.read_bar(cover(strip, left, right, 180))


@pytest.mark.parametrize("total,multiple,possible", [(4, 2, True), (6, 2, False), (4, 3, True)])
def test_bar_half_threshold_only_for_three_or_more_midpoints(total, multiple, possible):
    levels = [0.1] * 1115
    n = total * multiple
    # Obscure half the extra gaps of just this subdivision.
    extra = [i for i in range(1, n) if i % multiple]
    for i in extra[::2]:
        right = round(i * 1128 / n)
        levels[right - 13 : right] = [-1] * 13
    assert redroid._finer_possible(levels, total, 13, n) is possible


def crossed(strip, start, end):
    # Light paper with black strokes ending on different rows of the bar.
    levels = bytes.maketrans(bytes([100, 157, 116]), bytes([235, 242, 237]))
    paper = bytearray(strip.translate(levels))
    for x in range(start, end):
        for y in range(9, 12 + (x // 31) % 3):
            paper[y * 1168 + x] = 0
    return bytes(paper)


@pytest.mark.parametrize("x,value", [(532, 116), (636, 157)])
def test_bar_ignores_stray_edge_column(x, value):
    strip = cover(bar(13, 7), x, x + 1, value)
    assert redroid.read_bar(strip) == (13, 7)
    assert redroid.read_bar(crossed(strip, 90, 310), count=13) == (13, 7)


@pytest.mark.parametrize("start,x,value", [(230, 238, 116), (840, 839, 157)])
@pytest.mark.parametrize("count", [0, 13])
def test_stroke_on_another_segment(start, x, value, count):
    strip = cover(bar(13, 7, 0.5), x, x + 1, value)
    if count:
        strip = cover(strip, 400, 460, 131)  # Hide a gap so the previous count is needed.
    assert redroid.read_bar(crossed(strip, start, start + 8), count=count) == (13, 7)


def test_bar_uses_best_progress_split():
    # Three misplaced columns fit the tolerance, four make the segment unknown.
    strip = bar(13, 7)
    assert redroid.read_bar(cover(strip, 550, 553, 116)) == (13, 7)
    assert redroid.read_bar(cover(strip, 550, 554, 116)) == (13, None)


@pytest.mark.parametrize("page,split", [(1, 64), (7, 585), (13, 1105)])
@pytest.mark.parametrize("width", [7, 8, 12])
def test_covered_split(page, split, width):
    start = split - width // 2
    strip = crossed(bar(13, page, 0.5), start, start + width)
    assert redroid.read_bar(strip) == (13, page)
    assert redroid.read_bar(strip, count=13) == (13, page)
    # Hide a distant gap so only the previous screenshot supplies the count.
    assert redroid.read_bar(cover(strip, 270, 310, 131), count=13) == (13, page)


@pytest.mark.parametrize("start,value", [(505, 237), (645, 242)])
@pytest.mark.parametrize("count", [0, 13])
def test_covered_split_needs_both_neighbours(start, value, count):
    strip = crossed(bar(13, 7, 0.5), 579, 591)
    with pytest.raises(redroid.Stop, match="order_unconfirmed"):
        redroid.read_bar(cover(strip, start, start + 21, value), count=count)


@pytest.mark.parametrize("fraction,start", [(0.09, 31), (0.91, 85)])
def test_covered_split_near_edge_is_a_page_change(fraction, start):
    # Two of the 58 visible columns remain on the shorter side.
    strip = crossed(bar(13, 1, fraction), start, start + 12)
    assert redroid.read_bar(strip) == (13, None)


@pytest.mark.parametrize("fraction,start,x,value", [(0, 548, 551, 157), (1, 590, 601, 116)])
def test_covered_split_rejects_isolated_columns(fraction, start, x, value):
    strip = cover(bar(13, 7, fraction), start, start + 32, 131)
    for column in range(x, x + 18, 2):
        strip = cover(strip, column, column + 1, value)
    with pytest.raises(redroid.Stop, match="order_unconfirmed"):
        redroid.read_bar(strip)


@pytest.mark.parametrize("start", [90, 830])
def test_crossed_bar_needs_confirmed_count(start):
    strip = crossed(bar(13, 7), start, start + 220)
    with pytest.raises(redroid.Stop, match="order_unconfirmed"):
        redroid.read_bar(strip)
    assert redroid.read_bar(strip, count=13) == (13, 7)


@pytest.mark.parametrize("start,end,clear,short", [(90, 541, 0.16, 0.15), (629, 715, 0.83, 0.84)])
def test_crossed_bar_with_hidden_neighbour(start, end, clear, short):
    # After trimming the edges, the hidden neighbour's side has 10 or 9 columns.
    strip = crossed(bar(13, 7, clear), start, end)
    assert redroid.read_bar(strip, count=13) == (13, 7)
    with pytest.raises(redroid.Stop, match="order_unconfirmed"):
        redroid.read_bar(crossed(bar(13, 7, short), start, end), count=13)


def test_crossed_bar_needs_current_segment():
    strip = crossed(bar(13, 7), 542, 628)
    with pytest.raises(redroid.Stop, match="order_unconfirmed"):
        redroid.read_bar(strip, count=13)


def test_crossed_bar_rejects_contradictory_progress():
    # A later segment has already played.
    strip = cover(crossed(bar(13, 7), 90, 310), 981, 1055, 242)
    with pytest.raises(redroid.Stop, match="order_unconfirmed"):
        redroid.read_bar(strip, count=13)


def test_unbroken_progress_line():
    assert redroid.read_bar(bar(1, 1)) is None


def dark_borders(count=2, noise=None):
    strip = bytearray([160]) * (1168 * 25)
    for x, ink in enumerate(bar(count, 1)[11 * 1168 : 12 * 1168]):
        if ink != 100:
            strip[14 * 1168 + x] = strip[15 * 1168 + x] = 140
    if noise == "pixel":
        strip[12 * 1168 + 100] += 1
    elif noise is not None:
        rng = random.Random(noise)
        return bytes(value + rng.randint(-1, 1) for value in strip)
    return bytes(strip)


@pytest.mark.parametrize(
    "count,noise", [(n, None) for n in range(2, 9)] + [(2, seed) for seed in ("pixel", 0, 1, 2)]
)
def test_bar_dark_borders_are_suspect(count, noise):
    with pytest.raises(redroid.Stop, match="order_unconfirmed") as error:
        redroid.read_bar(dark_borders(count, noise))
    assert error.value.kind == "pictures"


@pytest.mark.parametrize("top", [1584, 1610, 1618])
def test_bar_negative_screens(top):
    rng = random.Random(135)
    video = rng.randbytes(1168 * 25)
    caption = crossed(bytes([100]) * (1168 * 25), 100, 350)
    for strip in (bar(1, 1), caption, video):
        assert redroid.read_screen_bar(bar_band(strip, top)) is None
    with pytest.raises(redroid.Stop, match="order_unconfirmed"):
        redroid.read_screen_bar(bar_band(dark_borders(), top))


@pytest.mark.parametrize("kind", ["pictures", "video"])
def test_text_without_bar(tablet, capsys, kind):
    strip = crossed(bytes([100]) * (1168 * 25), 100, 350)
    tablet.frames = [strip]
    if kind == "pictures":
        original = tablet.picture(1)
        result = invoke(capsys)
        assert result["status"] == "saved"
        assert (Path(result["path"]) / "page-001.png").read_bytes() == original.read_bytes()
    else:
        tablet.add()
        tablet.scores[clip()] = 0.41
        result = invoke(capsys, 4)
        assert result["reason"] == "no_match"
    assert result["kind"] == kind
    assert redroid.read_bar(strip) is None


@pytest.mark.parametrize(
    "strip",
    [
        cover(cover(bar(4, 3), 27, 309), 873, 1142),
        cover(bar(3, 3), 600, 675),
        cover(bar(4, 2), 296, 309, 157),
        cover(bar(3, 1), 27, 43),
        bar(4, 2, gap=9),
        bar(4, 2, gap=29),
        cover(bar(4, 2), 296, 300, 157),
        cover(bar(4, 2), 285, 320),
    ],
    ids=[
        "middle-only",
        "hidden-part",
        "missing-gap",
        "left-end",
        "narrow-gaps",
        "wide-gaps",
        "one-narrow-gap",
        "one-wide-gap",
    ],
)
def test_partial_bar_is_suspect(strip):
    with pytest.raises(redroid.Stop) as error:
        redroid.read_bar(strip)
    assert error.value.reason == "order_unconfirmed"


@pytest.mark.parametrize(
    "strip",
    [
        bar(4, 2, gap=10),
        bar(4, 2, gap=17),
        cover(bar(4, 2), 296, 299, 157),
        cover(bar(4, 2), 294, 311),
    ],
    ids=["narrow-gaps", "wide-gaps", "one-narrow-gap", "one-wide-gap"],
)
def test_bar_tolerates_gap_edges(strip):
    assert redroid.read_bar(strip) == (4, 2)


def test_bar_two_or_four():
    # A level of 6/155 is a gap. Each uninterrupted run rules out two segments.
    strip = cover(cover(bar(4, 1), 296, 309, 106), 860, 873, 106)
    assert redroid.read_bar(strip) == (4, 1)
    # Even with a break in each run, the visible gaps rule out two pages.
    assert redroid.read_bar(cover(cover(strip, 302, 303, 131), 866, 867, 131)) == (4, 1)
    # With both outer gaps hidden, the middle gap alone cannot confirm two pages.
    ambiguous = cover(cover(strip, 296, 309, 131), 860, 873, 131)
    with pytest.raises(redroid.Stop, match="order_unconfirmed"):
        redroid.read_bar(ambiguous)


@pytest.mark.parametrize(
    "count,parts,gap",
    [
        (4, 2, 13),
        (6, 2, 13),
        (6, 3, 13),
        (8, 2, 13),
        (8, 4, 13),
        (18, 2, 13),
        (32, 16, 13),
        (36, 18, 11),
    ],
)
def test_bar_over_card_borders(count, parts, gap):
    # A light line brightens both the gaps and the segments between card boundaries.
    line = {100: 109, 116: 124, 157: 163}
    strip = bytes(
        line[v] if edge != 100 else v
        for v, edge in zip(bar(count, 2, gap=gap), bar(parts, 1, gap=gap), strict=True)
    )
    with pytest.raises(redroid.Stop, match="order_unconfirmed"):
        redroid.read_bar(strip)


@pytest.mark.parametrize("border", [1, 2])
def test_near_white_cards_cannot_confirm_two_pages(border):
    # Unplayed ink rounds to the card colour. The bottom border lowers the background mean.
    strip = bytearray([246]) * (1168 * 25)
    ink = bar(10, 3, 0.5)
    cards = bar(2, 1)
    for x in range(1168):
        if cards[11 * 1168 + x] != 100:
            for y in range(9, 16 - border):
                index = y * 1168 + x
                strip[index] = 252 if ink[index] == 157 else 251
            for y in range(16 - border, 16):
                strip[y * 1168 + x] = 250
    with pytest.raises(redroid.Stop, match="order_unconfirmed"):
        redroid.read_bar(strip)


def test_one_continuous_gap_cannot_rule_out_four_pages():
    strip = cover(cover(bar(4, 2), 296, 309, 157), 860, 873, 109)
    with pytest.raises(redroid.Stop, match="order_unconfirmed"):
        redroid.read_bar(strip)


@pytest.mark.parametrize("count,page,fraction", [(16, 15, 0.5), (13, 5, 0.25)])
def test_shadow_is_not_a_progress_split(count, page, fraction):
    strip = bytearray(bar(count, page, fraction))
    for index, ink in enumerate(strip):
        y, x = divmod(index, 1168)
        base = 35 + abs(x % 332 - 166) + (7 * x + 5 * y) % 15
        if count == 16 and 11 <= y <= 13 and not 576 <= x < 592:
            base = 75
        if count == 13 and y in (12, 13) and all(abs(x - c) >= 8 for c in (302, 584, 866)):
            base = round(base * 0.82)
        strip[index] = round(base + {100: 0, 157: 0.37, 116: 0.10}[ink] * (255 - base))
    with pytest.raises(redroid.Stop, match="order_unconfirmed"):
        redroid.read_bar(strip, count=count)


@pytest.mark.parametrize("gap", [11, 16])
def test_bar_gap_limits(gap):
    assert redroid.read_bar(bar(13, 7, gap=gap)) == (13, 7)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="real bar crop requires ffmpeg")
def test_redroid_real_bar_crop(tmp_path):
    path = tmp_path / "screen.png"
    pixels = bytes(1168 * 1618) + bar(6, 3) + bytes(1168 * (1866 - 1643))
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "-s",
            "1168x1866",
            "-i",
            "-",
            "-frames:v",
            "1",
            str(path),
        ],
        input=pixels,
        check=True,
        timeout=20,
    )
    strip = redroid.bar_crop(path)
    assert len(strip) == 1168 * 59 and redroid.read_screen_bar(strip) == (6, 3)


def picture_scores(t, order):
    t.scores.update(
        {PNG + bytes([i]): [0.85 if p == i else 0.12 for p in order] for i in range(1, 6)}
    )


def picture_post(t, order=(2, 3, 1), times=(1, 2, 3)):
    t.frames = [bar(3, p) for p in order]
    originals = [t.picture(i, stamp) for i, stamp in enumerate(times, 1)]
    picture_scores(t, order)
    t.add("finder_video_img_bgm_audio", b"invalid")
    (t.image / "finder_image_thumb_image_1").write_bytes(b"invalid")
    return originals


def test_picture_bar_moves_between_pages(tablet, capsys):
    originals = picture_post(tablet)
    tablet.frames = [
        bar_band(strip, y) for strip, y in zip(tablet.frames, (1584, 1610, 1618), strict=True)
    ]
    result = invoke(capsys)
    assert result["status"] == "saved" and result["kind"] == "pictures"
    assert sum(BAR_CROP in call for call in tablet.calls) == len(tablet.screens) == 3
    assert [p.read_bytes() for p in sorted(Path(result["path"]).glob("*.png"))] == [
        p.read_bytes() for p in originals
    ]


def test_picture_bar_conflict_counts_as_one_suspect_screen(tablet, capsys):
    tablet.picture(1)
    conflict = combine_bars(bar(4, 2), bar(4, 3), unreadable_bar())
    tablet.frames = [bar(4, 1), conflict, bar(4, 4)]
    assert invoke(capsys, 4)["reason"] == "order_unconfirmed"
    assert len(tablet.screens) == 3 and not tablet.transfers and not logs()


def test_picture_post_without_open_media(tablet, capsys):
    originals = picture_post(tablet)
    tablet.links = [OTHER_LINK]
    result = invoke(capsys)
    assert result["status"] == "saved"
    for page, original in enumerate(originals, 1):
        assert (Path(result["path"]) / f"page-{page:03d}.png").read_bytes() == original.read_bytes()


def test_picture_post_competing_video(tablet, capsys):
    picture_post(tablet)
    tablet.add()
    tablet.scores[clip()] = [0.1, 0.9, 0.1]
    assert invoke(capsys, 4)["reason"] == "multiple_candidates"
    assert not any("rawvideo" in a and "-ss" in a for a in tablet.calls)
    assert not logs() and not list(Path("process").glob("*"))
    assert not list(Path("download").glob("*"))


def test_picture_post_order(tablet, capsys):
    picture_post(tablet, times=(1, 2))
    tablet.picture(4, 100)
    tablet.on_screen = lambda index: tablet.picture(3) if index == 2 else None
    result = invoke(capsys, 0, "--title", "图/文")
    pages = [PNG + bytes([i]) for i in range(1, 4)]
    digest = hashlib.sha256(b"".join(hashlib.sha256(p).digest() for p in pages)).hexdigest()
    assert result["sha256"] == digest and result["duration_s"] is None
    directory = Path(result["path"])
    assert directory == Path("process").absolute() / f"{DATE}-图-文-{digest[:10]}"
    assert [p.read_bytes() for p in sorted(directory.glob("*.png"))] == pages
    assert (directory / "text.txt").read_text() == "重复标题\npage-001\npage-002\npage-003\n"
    [row] = logs()
    assert row["kind"] == "pictures" and row["sha256"] == digest and row["duration_s"] is None
    assert row["pages"] == [
        dict(
            file=f"page-{i:03d}.png",
            sha256=hashlib.sha256(p).hexdigest(),
            png_sha256=hashlib.sha256(p).hexdigest(),
        )
        for i, p in enumerate(pages, 1)
    ]
    assert len(tablet.transfers) == 4 and not list(Path("download").glob("*.mp4"))
    tablet.on_screen = lambda index: None
    tablet.screens.clear()
    assert invoke(capsys, 0, date="2026-01-01") == result | {"status": "already_saved"}
    assert len(logs()) == 1
    tablet.screens.clear()
    (directory / "page-002.png").write_bytes(b"oops")
    assert invoke(capsys, 1)["reason"] == "conflict"


@pytest.mark.parametrize("case", ["reverse", "same", "wrong", "rewrite", "replay"])
def test_picture_post_ignores_times(tablet, capsys, case):
    times = {"reverse": (2, 1, 3), "same": (1, 1, 3), "replay": (4, 5, 3)}.get(case, (1, 2, 3))
    originals = picture_post(tablet, times=times)
    expected = (1, 2, 3)
    if case == "wrong":
        picture_scores(tablet, (1, 3, 2))
        expected = (2, 1, 3)
    elif case == "replay":
        tablet.picture(4, 1)
        tablet.picture(5, 2)
    elif case == "rewrite":

        def rewrite(n):
            if n == 3:  # Pages 2 and 3 have already been shown.
                for stamp, path in enumerate(originals[1:], 10):
                    os.utime(path, (stamp, stamp))

        tablet.on_screen = rewrite
    result = invoke(capsys)
    assert result["status"] == "saved"
    directory = Path(result["path"])
    for page, original in enumerate(expected, 1):
        assert (directory / f"page-{page:03d}.png").read_bytes() == PNG + bytes([original])


def stamp(path, ns):
    os.utime(path, ns=(ns, ns))
    return path.read_bytes()


@pytest.mark.parametrize("args", [FILTER, (), ("--opened-at-ns", "0")])
def test_picture_time_boundary(tablet, capsys, args):
    old, current, newer = [stamp(tablet.picture(i), OPENED + i - 2) for i in (1, 2, 3)]
    tablet.scores = {old: 0.95, current: 0.80, newer: 0.60}
    items = scan(tablet)["pictures"]
    assert sorted(p["st_mtime_ns"] for p in items) == [OPENED - 1, OPENED, OPENED + 1]
    result = invoke(capsys, 0, *args)
    filtered = args == FILTER
    expected = [current, newer] if filtered else [old, current, newer]
    assert sorted(tablet.transfers) == sorted(
        p["token"] for p in items if not filtered or p["st_mtime_ns"] >= OPENED
    )
    assert sorted(tablet.decoded) == expected
    assert Counter(tablet.compared) == Counter({data: 9 for data in expected})
    assert (Path(result["path"]) / "page-001.png").read_bytes() == (current if filtered else old)
    assert str(OPENED) not in json.dumps([result, logs()])


@pytest.mark.parametrize("invalid", [None, False, 1.5, "1"])
def test_picture_scan_requires_integer_time(tablet, capsys, monkeypatch, invalid):
    tablet.picture(1)
    listing = scan(tablet)
    listing["pictures"][0]["st_mtime_ns"] = invalid
    monkeypatch.setattr(redroid, "guest", lambda args: json.dumps(listing))
    assert invoke(capsys, 1, *FILTER)["reason"] == "tool_error"
    assert not tablet.transfers


def test_picture_times_from_last_scan(tablet, capsys):
    first, second = picture_post(tablet, times=(1, 2))
    tablet.picture(4)
    stamp(second, OPENED + 1)

    def refresh(index):
        if index == 2:
            stamp(first, OPENED)
            stamp(tablet.picture(3), OPENED + 2)

    tablet.on_screen = refresh
    result = invoke(capsys, 0, *FILTER)
    expected = [PNG + bytes([i]) for i in (1, 2, 3)]
    assert [p.read_bytes() for p in sorted(Path(result["path"]).glob("*.png"))] == expected
    assert sorted(tablet.decoded) == expected and len(tablet.transfers) == 3
    assert Counter(tablet.compared) == Counter({data: 3 for data in expected})


def test_first_picture_appears_during_observation(tablet, capsys):
    tablet.add()
    tablet.scores[clip()] = 0.1
    tablet.on_screen = lambda n: stamp(tablet.picture(1), OPENED) if n == 2 else None
    assert invoke(capsys, 0, *FILTER)["kind"] == "pictures"
    assert tablet.decoded == [PNG + b"\1"]


@pytest.mark.parametrize("args", [(), FILTER])
def test_listed_picture_replaced_between_scans(tablet, capsys, args):
    page = tablet.picture(1)
    replacement = tablet.image / "replacement"
    replacement.write_bytes(PNG + b"\2")
    tablet.on_screen = lambda n: replacement.replace(page) if n == 2 else None
    assert invoke(capsys, 1, *args)["reason"] == "source_changed"
    assert not logs() and not tablet.transfers


def test_video_skips_sixty_old_originals(tablet, capsys):
    for i in range(60):
        tablet.picture(i)
    tablet.add()
    tablet.add("partial", clip()[:-1])
    result = invoke(capsys, 0, *FILTER)
    assert result["kind"] == "video" and Path(result["path"]).read_bytes() == clip()
    assert len(tablet.transfers) == 1 and tablet.transfers[0].startswith("video-")
    assert not tablet.decoded and tablet.compared == [clip()] * len(tablet.screens)
    assert len(logs()) == 1


@pytest.mark.parametrize(
    "case,code,reason",
    [
        ("old-single", 0, None),
        ("mixed-post", 0, None),
        ("no-match", 4, "no_match"),
        ("missing", 3, "missing_pages"),
        ("partial", 3, "size"),
        ("partials", 4, "multiple_candidates"),
    ],
)
def test_picture_fallback_matches_full_scan(
    tablet, capsys, tmp_path, monkeypatch, case, code, reason
):
    if case in ("mixed-post", "missing"):
        first, second, third = picture_post(tablet)
        recent = [stamp(first, OPENED), stamp(third, OPENED + 1)]
        old = second.read_bytes()
        if case == "missing":
            tablet.scores[old] = 0.1
        expected = [recent[0], old, recent[1]]
        tablet.scores = {p: tablet.scores[p] for p in expected}
        count = 3
    else:
        recent = [stamp(tablet.picture(1), OPENED)]
        old = tablet.picture(2).read_bytes()
        tablet.scores = {recent[0]: 0.1, old: 0.85 if case == "old-single" else 0.2}
        expected = [old]
        count = 9
        if case != "old-single":
            tablet.add()
            tablet.scores[clip()] = 0.1
        if case in ("partial", "partials"):
            tablet.add("partial", clip()[:-2])
        if case == "partials":
            tablet.add("other", clip()[:-1])

    results = []
    for name, args in [("filtered", FILTER), ("full", ())]:
        directory = tmp_path / name
        directory.mkdir()
        output_dirs(directory, monkeypatch)
        tablet.screens.clear()
        tablet.transfers.clear()
        tablet.decoded.clear()
        tablet.compared.clear()
        tablet.now = 0
        result = invoke(capsys, code, *args)
        assert len(tablet.screens) == count and result["reason"] == reason
        assert sorted(tablet.decoded) == sorted([*recent, old])
        assert len(tablet.transfers) == len(set(tablet.transfers)) == len(tablet.scores)
        assert Counter(tablet.compared) == Counter(
            {data: count * (2 if args and data != old else 1) for data in tablet.scores}
        )
        if args:
            assert tablet.decoded[-1] == old
            assert old not in tablet.compared[: count * (len(tablet.scores) - 1)]
        path = result.pop("path")
        if code:
            assert not logs() and not list(Path("process").glob("*"))
            assert not list(Path("download").glob("*"))
        else:
            assert result["status"] == "saved" and len(logs()) == 1
            assert [p.read_bytes() for p in sorted(Path(path).glob("*.png"))] == expected
        results.append(result)
    assert results[0] == results[1]


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("score,code", [(0.59, 4), (0.60, 0)])
def test_picture_score_margin(tablet, capsys, fallback, score, code):
    first = tablet.picture(1)
    second = tablet.picture(2)
    if not fallback:
        stamp(first, OPENED)
        stamp(second, OPENED + 1)
        tablet.picture(3)  # A close score must not trigger fallback.
    tablet.scores = {first.read_bytes(): score, second.read_bytes(): 0.50}
    result = invoke(capsys, code, *FILTER)
    assert len(tablet.transfers) == 2
    if code:
        assert result["reason"] == "close_scores" and not logs()
    else:
        assert (Path(result["path"]) / "page-001.png").read_bytes() == first.read_bytes()


def test_fallback_rechecks_already_matched_pages(tablet, capsys):
    first, second, _ = picture_post(tablet)
    stamp(first, OPENED)
    stamp(second, OPENED)
    # Page 3 is missing in round one. An older picture also contests page 2.
    other = tablet.picture(4).read_bytes()
    tablet.scores[other] = [0.80, 0.1, 0.1]
    assert invoke(capsys, 4, *FILTER)["reason"] == "close_scores"
    assert len(tablet.transfers) == 4
    assert not logs() and not list(Path("process").glob("*"))


@pytest.mark.parametrize("case", ["missing", "count", "unclear", "duplicate"])
def test_picture_post_not_confirmed(tablet, capsys, case):
    picture_post(tablet, times=(1, 2) if case == "missing" else (1, 2, 3))
    if case == "count":
        tablet.frames[1] = bar(4, 3)
    if case == "unclear":
        tablet.frames = [bar(3, 2).replace(bytes([157]), bytes([131]))] * 3
    if case == "duplicate":
        picture_scores(tablet, (2, 2, 1))
    if case == "missing":
        result = invoke(capsys, 3)
        assert (result["reason"], result["kind"], result["have"], result["need"]) == (
            "missing_pages",
            "pictures",
            2,
            3,
        )
    else:
        assert invoke(capsys, 4)["reason"] == "order_unconfirmed"
    assert not logs() and not list(Path("process").glob("*"))
    assert tablet.now <= 25


@pytest.mark.parametrize("seen", [False, True])
def test_missing_page_with_unrelated_originals(tablet, capsys, seen):
    order = (1, 2, 3) if seen else (1, 2)
    picture_post(tablet, order=order, times=(1, 2))
    tablet.picture(4)
    tablet.picture(5)
    if not seen:
        picture_scores(tablet, [1] + [2] * 25)
    result = invoke(capsys, 3)
    assert (result["reason"], result["have"], result["need"]) == ("missing_pages", 2, 3)
    assert not logs() and not list(Path("process").glob("*"))


@pytest.mark.parametrize("unreadable", [False, True])
def test_unseen_page_number(tablet, capsys, unreadable):
    for page in range(1, 5):
        tablet.picture(page)
    tablet.frames = [bar(4, page) for page in (2, 3, 4)]
    if unreadable:
        tablet.frames.append(unreadable_bar())
    picture_scores(tablet, [2, 3, 4] + [1 if unreadable else 4] * 30)
    result = invoke(capsys, 4 if unreadable else 3)
    assert result["kind"] == "pictures"
    if unreadable:
        assert result["reason"] == "order_unconfirmed"
    else:
        assert (result["reason"], result["have"], result["need"]) == ("missing_pages", 3, 4)
    assert not logs() and not list(Path("process").glob("*"))


@pytest.mark.parametrize("round_name", ["full", "recent", "fallback"])
@pytest.mark.parametrize("misses", [10, 11])
def test_fine_cell_limit(tablet, capsys, misses, round_name):
    pictures = picture_post(tablet)
    if round_name == "recent":
        for path in pictures:
            stamp(path, OPENED)
    args = () if round_name == "full" else FILTER
    tablet.fine_cells[1] = [0.50] * (81 - misses) + [0.49] * misses
    result = invoke(capsys, 0 if misses == 10 else 3, *args)
    if misses == 10:
        assert result["status"] == "saved"
    else:
        assert (result["reason"], result["have"], result["need"]) == ("missing_pages", 2, 3)
        assert not logs() and not list(Path("process").glob("*"))


@pytest.mark.parametrize("pages", [False, True])
def test_picture_cell_mismatch(tablet, capsys, pages):
    if pages:
        picture_post(tablet)
    else:
        tablet.picture(1)
    tablet.cells[1] = [0.9] * 4 + [0.49] + [0.9] * 4
    result = invoke(capsys, 3 if pages else 4)
    assert result["kind"] == "pictures"
    if pages:
        assert (result["reason"], result["have"], result["need"]) == ("missing_pages", 2, 3)
    else:
        assert result["reason"] == "order_unconfirmed"
    assert not logs() and not list(Path("process").glob("*"))


@pytest.mark.parametrize("case", ["single", "changed", "video", "language", "corrupt"])
def test_single_picture_without_bar(tablet, capsys, case):
    tablet.picture(1)
    tablet.picture(2)
    picture_scores(tablet, [1] * 8 + [2 if case == "changed" else 1])
    if case == "video":
        tablet.add()
    elif case == "language":
        tablet.tools_langs = "langs\neng\n"
    elif case == "corrupt":
        tablet.alter = lambda data: data[:-1]
    if case == "single":
        result = invoke(capsys)
        assert result["kind"] == "pictures" and tablet.screens[-1] - tablet.screens[0] >= 8
        assert (Path(result["path"]) / "page-001.png").read_bytes() == PNG + b"\1"
    else:
        invoke(capsys, 1 if case in {"language", "corrupt"} else 4)
        assert not logs() and not list(Path("process").glob("*"))


@pytest.mark.parametrize("args", [(), FILTER])
@pytest.mark.parametrize("later", [0, 2])
def test_decode_error_precedes_picture_conflict(tablet, capsys, args, later):
    tablet.add("partial", clip()[:-1])
    tablet.picture(1)
    tablet.picture(2)
    broken = tablet.picture(3)
    broken.write_bytes(b"RIFF")
    stamp(broken, OPENED - 1)
    picture_scores(tablet, [1] * 3 + [later] * 6)
    assert invoke(capsys, 1, *args)["reason"] == "unsupported"
    assert len(tablet.transfers) == 3
    assert not logs() and not list(Path("process").glob("*"))


def test_late_video_conflict_precedes_decode_error(tablet, capsys):
    tablet.add()
    tablet.picture(1)
    tablet.picture(2)
    tablet.picture(3).write_bytes(b"RIFF")
    picture_scores(tablet, [1, 2] + [0] * 7)
    tablet.scores[clip()] = [0.1, 0.1] + [0.9] * 7
    assert invoke(capsys, 4)["reason"] == "multiple_candidates"
    assert not logs()


def test_picture_bar_retry(tablet, capsys):
    picture_post(tablet)
    tablet.frames.insert(0, bytes(1168 * 25))
    tablet.frames.insert(2, unreadable_bar())
    picture_scores(tablet, (2, 2, 3, 3, 1))
    assert invoke(capsys)["kind"] == "pictures"
    assert len(tablet.screens) == 5


@pytest.mark.parametrize("start,end", [(27, 420), (864, 876)])
def test_picture_post_with_crossed_bar(tablet, capsys, start, end):
    originals = picture_post(tablet)
    tablet.frames[1] = crossed(tablet.frames[1], start, end)
    result = invoke(capsys)
    assert result["status"] == "saved"
    pages = sorted(Path(result["path"]).glob("page-*.png"))
    assert [p.read_bytes() for p in pages] == [p.read_bytes() for p in originals]


@pytest.mark.parametrize("recovered", [False, True])
def test_picture_partial_bar(tablet, capsys, recovered):
    originals = picture_post(tablet, order=(2, 3, 3, 1))
    tablet.frames[1] = cover(bar(3, 3), 600, 675)
    if not recovered:
        tablet.frames = tablet.frames[:2]
        assert invoke(capsys, 4)["reason"] == "order_unconfirmed"
        assert not logs() and not list(Path("process").glob("*"))
        return
    # A competing picture on the obscured frame must not enter the page set.
    picture_scores(tablet, (2, 1, 3, 1))
    result = invoke(capsys)
    pages = [p.read_bytes() for p in originals]
    digest = hashlib.sha256(b"".join(hashlib.sha256(p).digest() for p in pages)).hexdigest()
    assert result["sha256"] == digest == logs()[0]["sha256"]
    assert [p.read_bytes() for p in sorted(Path(result["path"]).glob("*.png"))] == pages
    assert len(tablet.screens) == 4


def test_picture_page_change_is_skipped(tablet, capsys):
    picture_post(tablet)
    tablet.frames.insert(1, bar(3, 2, 1))
    picture_scores(tablet, (2, 0, 3, 1))
    assert invoke(capsys)["kind"] == "pictures"


@pytest.mark.parametrize("order", [(1, 0, 3, 4, 1, 2), (4, 0, 0, 3, 4, 1, 2), (1, 0, 3, 4) * 9])
def test_skipped_page_on_next_loop(tablet, capsys, order):
    originals = [tablet.picture(i).read_bytes() for i in range(1, 5)]
    tablet.frames = [bar(4, p) if p else unreadable_bar() for p in order]
    picture_scores(tablet, order)
    if 2 not in order:
        assert invoke(capsys, 4)["reason"] == "order_unconfirmed"
        assert tablet.screens[-1] == 7 * 4 + 4
        assert not logs() and not list(Path("process").glob("*"))
        return
    result = invoke(capsys)
    digest = hashlib.sha256(b"".join(hashlib.sha256(p).digest() for p in originals)).hexdigest()
    assert result["status"] == "saved" and result["sha256"] == digest == logs()[0]["sha256"]
    assert [p.read_bytes() for p in sorted(Path(result["path"]).glob("*.png"))] == originals
    assert len(tablet.screens) == len(order)


@pytest.mark.parametrize(
    "order",
    [(1, 3), (1, 0, 4), (1, None, 3), (1, 0, 2, 4), (1, 0, 1, 3), (3, 2)],
)
def test_skip_needs_one_suspect_per_page(tablet, capsys, order):
    tablet.picture(1)
    frames = {p: bar(4, p) for p in range(1, 5)}
    frames[None] = bar(4, 1, 1)
    frames[0] = unreadable_bar()
    tablet.frames = [frames[p] for p in order]
    assert invoke(capsys, 4)["reason"] == "order_unconfirmed"
    assert len(tablet.screens) == len(order)
    assert not logs() and not tablet.transfers


def test_bar_without_root(tablet, capsys):
    tablet.frames = [bar(3, 1)]
    assert invoke(capsys, 4)["reason"] == "order_unconfirmed"


def wxgf(tablet, capsys, offset):
    raw = b"wxgf" + bytes(offset - 4) + b"\x00\x00\x00\x01\x40\x01hevc"
    tablet.picture(1).write_bytes(raw)
    result = invoke(capsys)
    assert tablet.hevc == [raw[offset:]]
    png = (Path(result["path"]) / "page-001.png").read_bytes()
    assert png == PNG + b"c"
    [row] = logs()
    [page] = row["pages"]
    assert page["sha256"] == hashlib.sha256(raw).hexdigest()
    assert page["png_sha256"] == hashlib.sha256(png).hexdigest()


def test_wxgf_start_at_33(tablet, capsys):
    wxgf(tablet, capsys, 33)


def test_wxgf_start_at_37(tablet, capsys):
    wxgf(tablet, capsys, 37)


def test_wxgf_no_marker(tablet, capsys):
    tablet.picture(1).write_bytes(b"wxgf" + bytes(50))
    assert invoke(capsys, 1)["reason"] == "unsupported"
    assert not logs()


def postprocess(path, monkeypatch, capsys):
    monkeypatch.setattr("wx_dlh.summarize.post_messages", lambda *a, **kw: pytest.fail("API call"))
    assert main(["extract", str(path)]) == 0
    capsys.readouterr()
    assert main(["summarize", str(path), "--max-images", "0", "--dry-run"]) == 0
    output = capsys.readouterr().out
    content = json.loads(output[output.index("{") :])["messages"][0]["content"]
    assert all(block["type"] == "text" for block in content)
    text = "".join(block["text"] for block in content)
    assert text.count("重复标题") == 1
    assert not list(Path("process").rglob("summary.md"))
    return text


def test_video_postprocess(tablet, capsys, monkeypatch):
    tablet.add()
    path = Path(invoke(capsys)["path"])
    assert main(["shots", str(path)]) == 0
    assert "shot-001" in postprocess(path, monkeypatch, capsys)


def test_picture_postprocess(tablet, capsys, monkeypatch):
    picture_post(tablet)
    path = Path(invoke(capsys)["path"])
    manifest = json.loads((path / "shots.json").read_text())
    assert manifest["strategy"] == "redroid-pictures" and manifest["video"] == str(
        path / "page-001.png"
    )
    assert [(s["index"], s["time"], s["file"]) for s in manifest["shots"]] == [
        (1, 0, "page-001.png"),
        (2, 1, "page-002.png"),
        (3, 2, "page-003.png"),
    ]
    assert ".redroid-" not in (path / "text.json").read_text()
    assert not list(path.parent.glob(".redroid-*"))
    text = postprocess(path, monkeypatch, capsys)
    assert "page-001\npage-002\npage-003" in text
    assert len(tablet.tools.calls_matching("tesseract")) == 3


@pytest.mark.parametrize("error", ["crop", "resolution", "timeout", "malformed", "ocr", "language"])
def test_redroid_tool_failures(tablet, capsys, monkeypatch, error):
    tablet.picture(1)

    def fail(argv, **kwargs):
        tool = Path(argv[0]).name
        if error == "timeout" and tool == "adb":
            raise subprocess.TimeoutExpired(argv, 2, stderr="secret")
        if error == "resolution" and tool == "adb":
            return subprocess.CompletedProcess(argv, 0, PNG[:16] + bytes(8), b"secret")
        if error == "malformed" and tool == "limactl":
            return subprocess.CompletedProcess(argv, 0, b'{"secret": "invalid"}', b"secret")
        if error == "crop" and "rawvideo" in argv:
            return subprocess.CompletedProcess(argv, 1, b"", b"secret")
        if tool == "tesseract" and "--list-langs" not in argv:
            return subprocess.CompletedProcess(
                argv, int(error == "ocr"), "partial", "Failed loading language: secret"
            )
        return tablet.run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail)
    assert invoke(capsys, 1)["reason"] == ("unsupported" if error == "resolution" else "tool_error")
    assert not logs() and not list(Path("process").glob("*"))


def test_redroid_private_files(tablet, capsys):
    tablet.add()
    mask = os.umask(0o022)
    try:
        video = Path(invoke(capsys)["path"])
    finally:
        os.umask(mask)
    [log] = pipeline.capture_logs(Path("capture"), name="redroid")
    for path in [video, log]:
        assert not path.stat().st_mode & 0o077


@pytest.mark.parametrize("second", [2, 4])
def test_redroid_repeated_page_contradiction(tablet, capsys, second):
    picture_post(tablet, order=(1, 1, 2, 3))
    tablet.picture(4)
    picture_scores(tablet, (1, second, 2, 3))
    assert invoke(capsys, 4)["reason"] == "order_unconfirmed"
    assert not logs() and not list(Path("process").glob("*"))


def test_page_conflict_releases_queued_matches():
    cancelled = Event()

    def pending(compare, screens):
        try:
            yield from (1, 2, 3)
        finally:
            cancelled.set()

    with pytest.raises(redroid.Stop) as error:
        redroid.choose_pages(SimpleNamespace(map=pending), [], {"a": 1, "b": 1, "c": 2})
    assert error.value.reason == "order_unconfirmed"
    assert cancelled.is_set()


def unreadable_bar():
    damaged = bytearray(bar(4, 1))
    for y in (11, 12, 13):
        damaged[y * 1168 + 100 : y * 1168 + 140] = bytes([100]) * 40
    return bytes(damaged)


@pytest.mark.parametrize("top", [1584, 1610, 1618])
def test_redroid_missed_segments(tablet, capsys, top):
    tablet.picture(1)
    tablet.frames = [bar_band(unreadable_bar(), top)]
    assert invoke(capsys, 4)["reason"] == "order_unconfirmed"
    assert not logs()


@pytest.mark.parametrize(
    "strip",
    [unreadable_bar(), bar_band(dark_borders(), 1610), bar_band(dark_borders(noise=0), 1610)],
    ids=["text", "double_border", "noisy_double_border"],
)
def test_video_with_progress_line_over_text(tablet, capsys, strip):
    tablet.picture(1)
    tablet.scores[PNG + b"\1"] = 0.1
    tablet.add()
    tablet.frames = [strip]
    result = invoke(capsys)
    assert result["kind"] == "video" and result["status"] == "saved"


def test_unreadable_bar_with_matching_original_refuses_video(tablet, capsys):
    tablet.picture(1)
    tablet.add()
    tablet.frames = [unreadable_bar()]
    tablet.scores[clip()] = 0.75
    tablet.scores[PNG + b"\1"] = 1.0
    assert invoke(capsys, 4)["reason"] == "order_unconfirmed"
    assert not logs() and not list(Path("download").glob("*"))


@pytest.mark.parametrize("old", ["similar", "close", "unsupported", "decode"])
def test_video_beats_old_pictures(tablet, capsys, old):
    tablet.add()
    tablet.scores[clip()] = 1.0
    page = tablet.picture(1)
    tablet.scores[PNG + b"\1"] = 0.62
    if old == "close":
        tablet.picture(2)
        tablet.scores[PNG + b"\2"] = 0.60
    elif old == "unsupported":
        page.write_bytes(b"RIFF")
    elif old == "decode":
        with patch.object(redroid, "decode_image", side_effect=media.MediaError("bad image")):
            assert invoke(capsys)["kind"] == "video"
        return
    assert invoke(capsys)["kind"] == "video"


def test_recognised_bar_requires_decodable_originals(tablet, capsys):
    picture_post(tablet)
    tablet.add()
    tablet.picture(4).write_bytes(b"RIFF")
    assert invoke(capsys, 1)["reason"] == "unsupported"
    assert not logs()


@pytest.mark.parametrize("score,code", [(0.59, 4), (0.60, 0)])
def test_video_must_lead_picture_by_tenth(tablet, capsys, score, code):
    tablet.add()
    tablet.picture(1)
    tablet.scores = {clip(): score, PNG + b"\1": 0.50}
    result = invoke(capsys, code)
    if code:
        assert result["reason"] == "close_scores" and not logs()
    else:
        assert result["kind"] == "video"


def test_redroid_late_competing_video(tablet, capsys):
    tablet.picture(1)
    tablet.on_screen = lambda index: tablet.add() if index == 2 else None
    assert invoke(capsys, 4)["reason"] == "multiple_candidates"
    assert not logs()


def test_redroid_mvhd_v1_after_sparse_data(tablet, capsys):
    mvhd = box(b"mvhd", b"\1" + bytes(19) + struct.pack(">IQ", 1000, 61500), True)
    prefix = box(b"ftyp", b"isom") + box(b"mdat", bytes(200))
    data = prefix + box(b"moov", mvhd)
    tablet.add(data=data)
    tablet.hole = 100
    result = invoke(capsys, 3)
    assert result["duration_s"] == 61.5
    assert result["have"] == 100 and not tablet.transfers


def test_redroid_single_picture_competing_original(tablet, capsys):
    tablet.picture(1)
    tablet.picture(2).write_bytes(PNG + b"\1")
    assert invoke(capsys, 4)["reason"] == "multiple_candidates"
    assert not logs()


def test_redroid_reversed_progress_bar(tablet, capsys):
    picture_post(tablet, order=(3, 2, 1))
    assert invoke(capsys, 4)["reason"] == "order_unconfirmed"
    assert not logs()


def test_redroid_single_image_late_video_match(tablet, capsys):
    tablet.picture(1)
    tablet.add()
    tablet.scores[clip()] = [0.11, 0.15, 0.17] + [0.20] * 5 + [0.80]
    assert invoke(capsys, 4)["reason"] == "multiple_candidates"
    assert not logs()


def test_redroid_missing_page_during_listing(tablet, capsys, monkeypatch):
    tablet.add()
    page = tablet.picture(1)
    tablet.links.pop()
    listing = os.listdir

    def vanish(fd):
        names = listing(fd)
        if page.name in names:
            page.unlink()
        return names

    monkeypatch.setattr(os, "listdir", vanish)
    assert invoke(capsys, 1)["reason"] == "source_changed"
    assert not logs()


# Batch playback. Paint whole synthetic screens and label only the expected OCR crops.
CHAT = "LauncherUI"
INFO = "SingleChatInfoUI"
FILTERS = "FTSChattingConvMultiTabUI"
LIST = "MsgHistoryGalleryUI"
PLAYER = "OccupyFinderUI25"
HOME_TITLES = {"home": "WeChat (1)", "home_plain": "WeChat", "home_badge": "WeChat(1)"}
ROUTE = ["tap 1107 74", "tap 150 368", "tap 584 429"]
SWIPE = "swipe 584 1450 584 930 900"
BACK = "keyevent BACK"
SHARE = "tap 989 1676"
COPY = "tap 866 1612"
CLIPBOARD = "service call clipboard 4 s16 com.android.shell i32 0"
BOOK = Path("capture/.redroid-run.jsonl")
RUN = ["redroid-run", "--conversation", "Synthetic", "--until", "2030-01-02T12:00:00+00:00"]


def paint(data, *blocks):
    for x, y, w, h, color in blocks:
        for row in range(y, y + h):
            start = row * 1168 + x
            data[start : start + w] = bytes([color]) * w


def chevron(data, color):
    for dx in range(13):
        paint(data, (26 + dx, 78 - dx, 2, 3, color), (26 + dx, 79 + dx, 2, 3, color))


def player_icons(data, icon, shift):
    share = [(0, 28), (2, 16), (6, 10), (14, 7), (14, 0), (16, 0), (28, 13)]
    shapes = {
        "share": share + [(16, 25), (14, 25), (14, 18), (7, 20), (0, 28)],
        "like": [(0, 28), (0, 10), (8, 10), (15, 0), (18, 0), (18, 9), (28, 9), (24, 28), (0, 28)],
        "heart": [(0, 7), (5, 0), (10, 0), (14, 4), (18, 0), (24, 0), (28, 7), (14, 28), (0, 7)],
    }
    for left, shape in [(907, "like"), (975, icon), (1042, "heart"), (1109, "heart")]:
        paint(data, (left + 10, 1701 - shift, 10, 7, 205))  # Count below the icon.
        if shape == "missing" or (icon == "no_like" and left == 907):
            continue
        color = 132 if icon == "colored_like" and left == 907 else 205
        points = shapes.get(shape, shapes["share"])
        for (x, y), (u, v) in zip(points[:-1], points[1:], strict=True):
            n = max(abs(u - x), abs(v - y))
            for step in range(n + 1):
                dx = round(x + (u - x) * step / n)
                dy = round(y + (v - y) * step / n)
                paint(data, (left + dx, 1662 - shift + dy, 1, 1, color))
    if icon == "merged":
        paint(data, (935, 1676, 48, 1, 205))


def parcel(
    *strings,
    stamp=1,
    exception=0,
    length_error=0,
    terminator=0,
    text_links=None,
    links_terminator=0,
):
    data = struct.pack("<II", exception, int(bool(strings)))
    classified = text_links is not None
    if strings:
        # ClipDescription: null label, one MIME type, null extras, timestamp and classification.
        data += struct.pack("<4i", 1, -1, 1, 10) + "text/plain".encode("utf-16-le") + bytes(4)
        data += struct.pack("<iQii", -1, stamp, 0, 3 if classified else 1)
        if classified:
            data += struct.pack("<i4sii", 24, b"BNDL", 1, 3)
            data += "url\0".encode("utf-16-le") + struct.pack("<if", 7, 1.0)
        else:
            data += bytes(4)
        data += struct.pack("<ii", 0, len(strings))
    for text in strings:
        raw = text.encode("utf-8")
        data += struct.pack("<ii", 1, len(raw) + length_error) + raw + bytes([terminator])
        data += bytes(-len(data) % 4)
        data += struct.pack("<5i", -1, 0, 0, 0, classified)
        if classified:
            raw = text_links.encode("utf-16-le")
            data += struct.pack("<I", len(raw) // 2) + raw + struct.pack("<H", links_terminator)
            data += bytes(-len(data) % 4) + bytes(44)  # Opaque recognition metadata.
    words = [f"{word:08x}" for (word,) in struct.iter_unpack("<I", data)]
    lines = [
        f"  0x{i * 4:08x}: {' '.join(words[i : i + 4]):39} '................'"
        for i in range(0, len(words), 4)
    ]
    return ("Result: Parcel(\n" + "\n".join(lines) + ")\n").encode()


def copy_labels(problem):
    words = [(1, 120, 65, 30, "Save")]
    if problem in ("moved", "two"):
        words.extend([(1, 400, 65, 38, "Copy"), (1, 444, 65, 28, "LINK")])
    if problem not in ("moved", "absent"):
        words.extend([(2, 830, 215, 38, "cOPY"), (2, 874, 215, 28, "Link")])
    if problem == "split":
        words[-1] = (3, 874, 215, 28, "Link")
    if problem == "far":
        words[-1] = (2, 1000, 215, 28, "Link")
    return (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        + "".join(
            f"5\t1\t1\t1\t{line}\t{i}\t{x}\t{y}\t{w}\t15\t96.0\t{text}\n"
            for i, (line, x, y, w, text) in enumerate(words, 1)
        )
    )


def gallery(cards, labels=()):
    data = bytearray([237]) * (1168 * 1866)
    chevron(data, 20)
    paint(data, (440, 44, 288, 60, 255), (492, 60, 130, 24, 40), (1015, 60, 148, 24, 40))
    for dx in range(8):
        paint(data, (630 + dx, 70 + dx, 2, 2, 40), (645 - dx, 70 + dx, 2, 2, 40))
    paint(data, (24, 130, 1120, 65, 255), (17, 223, 115, 18, 130))
    for y in labels:
        paint(data, (17, y, 115, 20, 130))
    for x, y, height, shade in cards:
        b = min(1780, y + height)
        top = max(254, y)
        if b <= top:
            continue
        paint(data, (x, top, 566, b - top, 255))
        h = min(b, y + height - 136) - top
        stripe = 239 if shade == 235 else min(255, shade + 32)
        paint(data, (x, top, 566, h, shade), (x + 130, top, 100, h, stripe))
        if y + height <= 1780:
            line = max(b - 40, top)
            paint(data, (x + 52, line, 100, b - 20 - line, 15))
    return data


class Replay:
    def __init__(self, tablet):
        self.t = tablet
        self.page = CHAT
        self.problem = ""
        self.inputs = []
        self.events = []
        self.scans = []
        self.saves = []
        self.save_times = []
        self.children = []
        self.pages = [gallery([(12, 270, 700, 65)])]
        self.index = 0
        self.month = "2024-02"
        self.inline = "2024-01"
        self.tablet_date = "2029-01-01"
        self.date_reads = []
        self.battery = "AC Power", 5
        self.free = 5_000_000_000
        self.vm_free = 5_000_000_512
        self.df_lines = 1
        self.epoch = datetime(2029, 1, 1, 23, 59).timestamp()
        self.notice = ""
        self.background = 82
        self.arrow_shade = None
        self.moving = False
        self.icon_shift = 0
        self.icon = ""
        self.sheet = False
        self.dimming = 0.6
        self.clips = [parcel("secret"), parcel(LINK)]
        self.clip_reads = []
        self.copy_times = []
        self.before = lambda command: None
        self.on_input = lambda action: None
        self.peak = self.active = 0
        self.lock = Lock()
        self.reads = Counter()

    def popen(self, argv, **kw):
        assert Path(argv[0]).name == "caffeinate" and argv[1:] == ["-i", "-w", str(os.getpid())]
        if self.problem == "awake":
            raise OSError("secret")
        child = SimpleNamespace(done=False, joined=False)
        child.poll = lambda: 0 if child.done else None
        child.terminate = lambda: setattr(child, "done", True)
        child.wait = lambda **kw: setattr(child, "joined", True)
        self.children.append(child)
        return child

    def screen(self):
        self.reads[self.page] += 1
        p = self.problem
        if p == "loading":
            return bytes([237]) * (1168 * 1866)
        if self.page == LIST:
            return bytes(self.pages[self.index])
        data = bytearray([237]) * (1168 * 1866)
        chevron(data, 20)
        paint(data, (520, 60, 125, 24, 20))
        if self.page == CHAT:
            paint(data, (0, 1690, 1168, 90, 250))
            if p in HOME_TITLES:
                paint(data, (20, 52, 65, 50, 237), (1086, 52, 42, 42, 20))
                for x in (146, 438, 730, 1022):
                    paint(data, (x - 20, 1700, 40, 45, 50))
            else:
                paint(data, (100, 1700, 790, 60, 255))
                for x in (1085, 1103, 1121):
                    paint(data, (x, 70, 9, 9, 20))
                if p == "plus":
                    paint(data, (1086, 52, 42, 42, 20))
        elif self.page == INFO:
            paint(data, (0, 118, 1168, 300, 255), (18, 156, 100, 100, 70))
            paint(data, (28, 267, 80, 18, 150), (186, 179, 4, 54, 160), (161, 204, 54, 4, 160))
            if p == "avatars":
                paint(data, (278, 156, 100, 100, 50))
            paint(data, (17, 351, 267, 35, 20), (17, 769, 250, 35, 20))
        elif self.page == FILTERS:
            paint(data, (20, 50, 995, 56, 255), (1045, 60, 90, 25, 60))
            paint(data, (288, 417, 137, 25, 80), (536, 417, 95, 25, 80), (743, 417, 135, 25, 90))
        elif self.page == PLAYER:
            shade = 0 if self.notice else self.background
            data[:] = bytes([shade]) * len(data)
            # A local shadow keeps the white arrow visible even on a white frame.
            beside = shade * 4 // 5 if self.arrow_shade is None else self.arrow_shade
            paint(data, (10, 52, 50, 55, beside))
            chevron(data, round(0.45 * 255 + 0.55 * beside))
            if self.moving:
                paint(data, (320 + 70 * (self.reads[PLAYER] % 7), 730, 60, 60, 180))
            if self.notice:
                paint(data, (540, 277, 87, 88, 145), (430, 436, 310, 22, 110))
            else:
                if len(self.t.frames) > 1:
                    data[1584 * 1168 : 1643 * 1168] = bar_band(self.t.frames[0])
                if self.icon:
                    player_icons(data, self.icon, self.icon_shift)
                else:
                    for x in (921, 988, 1057, 1125):
                        paint(data, (x - 2, 1668 - self.icon_shift, 4, 25, 204 + shade // 5))
                if self.sheet:
                    data = data.translate(bytes(round(v * (1 - self.dimming)) for v in range(256)))
                    top = 1340 if p == "height" else 1258
                    paint(data, (0, top, 1168, 1780 - top, 247))
                    x, y = (400, 1455) if p == "moved" else (830, 1605)
                    paint(data, (530, 1722, 108, 25, 25), (x, y, 72, 15, 32))
                    if p == "no_strip":
                        paint(data, (0, 1275, 1168, 10, 0))
                if p == "overlay":
                    paint(data, (0, 0, 1168, 120, 45), (0, 1480, 1168, 300, 255))
        return bytes(data)

    def read(self, pgm):
        assert pgm.startswith(b"P5\n")
        _, size, _, pixels = pgm.split(b"\n", 3)
        width = int(size.split()[0])
        p = self.problem
        if self.page == CHAT:
            if p in HOME_TITLES:
                assert size == b"408 48"
                return HOME_TITLES[p]
            assert width == (408 if p == "plus" else 928)
            return {
                "group": "Synthetic (2)",
                "blank": "",
                "wrong": "synthetic",
            }.get(p, "Synthetic")
        if self.page == INFO:
            return {
                220: "Chat Info",
                134: "Other" if p == "name" else "Synthetic",
                340: "Clear Chat History" if p == "clear" else "Search Chat History",
            }[width]
        if self.page == FILTERS:
            if width == 175:
                return {80: "Mini Program", 90: "Contact Card"}[min(pixels)]
            return {
                145: "Cancel",
                200: "Suggested" if p == "recommend" else "Channels",
            }[width]
        if self.page == LIST:
            if width == 130:
                assert size == b"130 38" and pixels.count(40) == 130 * 24
                return "Channels"
            return {
                148: "Select",
                170: self.month,
                171: self.inline,
            }.get(width, "Synthetic label")
        if size == b"288 60" and not self.sheet:
            assert self.background == 247
            return ""
        if self.sheet:
            if size == b"288 60":
                assert pixels.count(25) == 108 * 25
                return "Close" if p == "no_cancel" else "Cancel"
            assert size == b"1168 260" and pixels.count(32) == 72 * 15
            return copy_labels(p)
        assert self.page == PLAYER and self.notice
        return self.notice

    def run(self, argv, **kw):
        if Path(argv[0]).name != "ffmpeg":
            return self.tool(argv, **kw)
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            if "format=gray" in argv:
                assert self.active == 1
        try:
            return self.tool(argv, **kw)
        finally:
            with self.lock:
                self.active -= 1

    def tool(self, argv, **kw):
        name = Path(argv[0]).name
        command = " ".join(argv[4:]) if name == "adb" else name
        self.before(command)
        if name == "pmset":
            source, percent = self.battery
            data = f"Now drawing from '{source}'\n -InternalBattery-0\t{percent}%; charging"
        elif name == "adb" and argv[3] == "shell":
            if command.startswith("input "):
                action = command[6:]
                self.inputs.append(action)
                self.events.append(action)
                if self.page == PLAYER and action.startswith("tap"):
                    if self.sheet:
                        self.copy_times.append(self.t.now)
                        self.sheet = self.problem == "stuck"
                    else:
                        self.sheet = self.problem != "no_sheet"
                        if self.problem == "other_activity":
                            self.page = "SecurityUI"
                elif action.startswith("tap"):
                    self.page = {CHAT: INFO, INFO: FILTERS, FILTERS: LIST, LIST: PLAYER}[self.page]
                elif action == BACK:
                    assert self.page == PLAYER
                    if self.sheet:
                        self.sheet = False
                        self.background = 240  # The scene can change behind the sheet.
                    else:
                        self.page = LIST
                else:
                    assert action == SWIPE and self.page == LIST
                    self.index = min(self.index + 1, len(self.pages) - 1)
                self.on_input(action)
                data = ""
            elif command == CLIPBOARD:
                self.clip_reads.append(self.t.now)
                data = self.clips.pop(0) if len(self.clips) > 1 else self.clips[0]
                if data == "timeout" or kw["timeout"] < 1:
                    self.t.sleep(kw["timeout"])
                    raise subprocess.TimeoutExpired(argv, kw["timeout"])
                if data is None:
                    return subprocess.CompletedProcess(argv, 1, b"secret", b"secret")
            elif command == "dumpsys activity activities":
                target = f"com.tencent.mm/.ui.{self.page}"
                if self.page == "other_app":
                    target = "org.example/.Main"
                data = f"mResumedActivity: ActivityRecord{{a u0 {target} t1}}" if self.page else ""
            elif command == "dumpsys package com.tencent.mm":
                data = "versionCode=3200 minSdk=24\nversionName=8.0.79\n"
            elif command == "wm size":
                data = "Physical size: 1752x2800\nOverride size: 1168x1866"
            elif command == "wm density":
                data = "Physical density: 340\nOverride density: 227"
            elif command == "date +%Y-%m-%d":
                self.date_reads.append(self.tablet_date)
                if self.tablet_date is None:
                    return subprocess.CompletedProcess(argv, 1, b"", b"secret")
                data = self.tablet_date + "\n"
            elif command == "df -k /data":
                mount = "/storage/emulated/0/Android/obb"
                data = f"dev 9000000 1000000 {self.vm_free // 1024} 5% {mount}\n" * self.df_lines
            else:
                pytest.fail(command)
        elif name == "adb":
            assert argv[3:] == ["exec-out", "screencap", "-p"]
            data = PNG + bytes([(len(self.t.screens) + 1) % 256])
        elif name == "ffmpeg" and "format=gray" in argv:
            data = self.screen()
        elif name == "tesseract" and argv[1] == "stdin":
            if self.sheet:
                expected = ["6", "tsv"] if b"1168 260" in kw["input"][:20] else ["7"]
                assert argv[argv.index("--psm") + 1 :] == expected
            data = self.read(kw["input"])
        elif name == "limactl" and "time.time_ns()" in argv[-1]:
            self.events.append("stamp")
            data = str(OPENED + len(self.inputs))
        else:
            if name == "ffmpeg" and BAR_CROP in argv:
                self.t.screens.append(int(self.t.now))
                self.t.on_screen(len(self.t.screens))
            if name == "limactl" and argv[10] == "scan":
                self.scans.append(self.t.now)
            return self.t.run(argv, **kw)
        if isinstance(data, str):
            data = data.encode()
        return subprocess.CompletedProcess(argv, 0, data, b"")


@pytest.fixture
def replay(tablet, monkeypatch):
    ui = Replay(tablet)
    save = redroid.save_result

    def record_save(args):
        start = tablet.now
        if ui.copy_times:
            assert start >= ui.copy_times[-1] + 10
        code, result = save(args)
        if hasattr(args, "before_publish"):
            ui.saves.append((code, result["kind"], result["reason"]))
            ui.save_times.append((start, tablet.now))
        return code, result

    monkeypatch.setattr(redroid, "save_result", record_save)
    monkeypatch.delenv("ADB_SERVER_SOCKET", raising=False)
    monkeypatch.delenv("ANDROID_ADB_SERVER_ADDRESS", raising=False)
    monkeypatch.setattr(subprocess, "run", ui.run)
    monkeypatch.setattr(subprocess, "Popen", ui.popen)
    monkeypatch.setattr(redroid.time, "time", lambda: ui.epoch + tablet.now)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: SimpleNamespace(free=ui.free))
    return ui


def batch(ui, capsys, *options, code=0):
    assert main([*RUN, *options]) == code
    captured = capsys.readouterr()
    assert not captured.err and "Synthetic" not in captured.out and "secret" not in captured.out
    assert "weixin" not in captured.out and "Parcel" not in captured.out
    report = json.loads(captured.out)
    assert report["seen"] == sum(report[k] for k in ("saved", "already_saved", "skipped", "failed"))
    assert all(c.done and c.joined for c in ui.children)
    return report


def rows():
    assert "Synthetic" not in BOOK.read_text()
    return [json.loads(line) for line in BOOK.read_text().splitlines()]


def batch_args():
    args = build_parser().parse_args(RUN)
    args.opened_at_ns = OPENED
    args.before_publish = lambda: None
    args.title = args.author = ""
    args.card_date = DATE
    args.recent_only = True
    return args


def closed_clip(t, name="late", data=None, when=OPENED):
    path = t.add(name, data)
    t.links.pop()
    stamp(path, when)
    return path


def assert_video(result, data):
    code, saved = result
    assert code == 0 and saved["status"] == "saved" and saved["kind"] == "video"
    [video] = Path("download").glob("*.mp4")
    [row] = logs()
    assert video == Path(saved["path"]).relative_to(Path.cwd()) and video.read_bytes() == data
    assert row["sha256"] == saved["sha256"] == hashlib.sha256(data).hexdigest()


def assert_no_video():
    assert not logs() and not list(Path("download").glob("*"))


@pytest.mark.parametrize("case", ["partial", "equal", "newer", "preload", "last", "during"])
def test_batch_closed_completion(tablet, case, monkeypatch):
    args = batch_args()
    data = clip(b"current")
    if case == "partial":
        path = tablet.add(data=data[:-2])
    elif case != "during":
        path = closed_clip(tablet, data=data, when=OPENED + int(case == "newer"))
    if case == "last":
        stamp(tablet.picture(1), OPENED - 1)
        tablet.links.pop()
        tablet.add("preload", clip()[:-1])
        args.recent_only = False
    if case == "equal":
        tablet.links.append(OTHER_LINK)

    def finish(n):
        if n != 2:
            return
        if case == "partial":
            path.write_bytes(data)
            stamp(path, OPENED + 1)
        if case in ("partial", "last"):
            tablet.links.clear()
        if case == "preload":
            tablet.add("preload", clip()[:-1])
        if case == "during":
            closed_clip(tablet, data=data)

    listings = []
    scan = redroid.scan

    def record(args):
        result = scan(args)
        listings.append(json.loads(json.dumps(result)))
        return result

    tablet.on_screen = finish
    monkeypatch.setattr(redroid, "scan", record)
    assert_video(redroid.save_result(args), data)
    first, last = listings
    [item] = last["late"]
    if case == "during":
        assert first is None
    elif case == "partial":
        [initial] = first["videos"]
        assert initial["identity"] == item["identity"] and initial["token"] != item["token"]
        assert initial["have"] == len(data) - 2 and "late" not in first
    else:
        assert first["late"] == [item] and first["root"] == last["root"]
    if case == "last":
        assert first["pictures"] and not last["pictures"]
        assert "root_from_dir" not in first and last["root_from_dir"] is True
    assert last["media_open"] == (case == "preload")
    assert len(last["videos"]) == int(case == "preload")
    assert tablet.transfers == [item["token"]] and tablet.compared == [data] * 9
    calls = [a[10:] for a in tablet.calls if Path(a[0]).name == "limactl"]
    assert calls == [["scan", str(OPENED)]] * 2 + [[item["token"], str(OPENED), last["root"]]]


@pytest.mark.parametrize("case", ["null", "root", "missing", "missing_with_late"])
def test_batch_inactive_with_cached_picture(tablet, case):
    page = tablet.picture(1)
    stamp(page, OPENED)
    stamp(tablet.picture(2), OPENED)
    tablet.links = [OTHER_LINK]

    def change(n):
        if n != 2:
            return
        if case == "null":
            tablet.links.clear()
        elif case == "root":
            root = tablet.finder.parent
            root.rename(root.with_name("b" * 32))
            tablet.links = [OTHER_LINK.replace("a" * 32, "b" * 32)]
        else:
            page.unlink()
            if case == "missing_with_late":
                closed_clip(tablet)

    tablet.on_screen = change
    code, result = redroid.save_result(batch_args())
    if case == "missing_with_late":
        assert code == 1 and result["reason"] == "source_changed"
    else:
        assert code == 5 and result["reason"] == "no_active_media"
    assert not tablet.transfers and not tablet.compared
    assert_no_video()


@pytest.mark.parametrize(
    "case",
    ["equal", "one", "two", "old", "miss", "prior", "close", "grid", "no-root", "notice-after"],
)
def test_run_inactive_picture_last_attempt(replay, capsys, case):
    t = replay.t
    opened = OPENED + len(ROUTE)
    page = stamp(t.picture(1), opened - int(case == "old"))
    if case in ("two", "close"):
        other = stamp(t.picture(2), opened + 1)
        if case == "two":
            picture_scores(t, [1, 2, 0] * 12)
        else:
            t.scores[other] = 0.85
    if case == "one":
        t.scores[page] = [0.1] * 35 + [0.9]
    if case == "prior":
        t.scores[page] = [0.9] * 27 + [0.1] * 9
    if case == "miss":
        t.scores[page] = 0.49
    if case == "grid":
        t.fine_cells = dict.fromkeys(range(36), [0.1] * 81)
    if case == "notice-after":

        def appear(command):
            if len(replay.saves) == 4:
                replay.notice = "Expired"

        replay.before = appear
    t.links = [] if case == "no-root" else [OTHER_LINK]
    report = batch(replay, capsys)
    [row] = rows()
    hit = case in ("equal", "one", "two")
    reason = "order_unconfirmed" if hit else "no_active_media"
    assert (row["status"], row["kind"], row["reason"]) == (
        "failed",
        "pictures" if hit else None,
        reason,
    )
    assert report["bottom"] and report["failed"] == 1 and report["reasons"] == {reason: 1}
    assert report["items"] == [dict(card=1, month="2024-02", reason=reason)]
    assert replay.saves == [(5, None, "no_active_media")] * 4
    start = replay.scans[0] - 10
    assert replay.save_times == [(start + s, start + s + 8) for s in (30, 53, 76, 99)]
    assert row["attempts"] == 1 and not list(Path("process").glob("*"))
    if case in ("no-root", "old"):
        assert not t.transfers
    else:
        assert t.compared.count(page) == 36
    assert_no_video()


@pytest.mark.parametrize("case", ["fresh", "old", "opened", "directory"])
def test_inactive_picture_uses_final_listing(tablet, case):
    fresh = case == "fresh"
    page = tablet.picture(1)
    stamp(page, OPENED - int(fresh))
    tablet.links = [OTHER_LINK]
    if case == "directory":
        tablet.links.clear()
        late = closed_clip(tablet)

    def change(n):
        if n != 2:
            return
        if case == "directory":
            late.unlink()
            tablet.links.append(OTHER_LINK)
        elif case == "opened":
            tablet.add()
        else:
            stamp(page, OPENED - int(not fresh))

    tablet.on_screen = change
    args = batch_args()
    args.recent_only = False
    args.picture_hit = True
    code, result = redroid.save_result(args)
    assert code == 5 and result["reason"] == "no_active_media"
    assert args.picture_hit is fresh and len(tablet.transfers) == int(fresh)
    assert not logs()


def test_inactive_picture_single_card(tablet, capsys):
    stamp(tablet.picture(1), OPENED)
    tablet.links = [OTHER_LINK]
    assert invoke(capsys, 5, *FILTER)["reason"] == "no_active_media"
    assert not tablet.transfers and not tablet.compared and not logs()


def test_run_inactive_picture_new_card(replay, capsys):
    replay.pages = [gallery([(12, 270, 700, 65), (590, 270, 700, 95)])]
    stamp(replay.t.picture(1), OPENED + len(ROUTE))
    replay.t.links = [OTHER_LINK]
    report = batch(replay, capsys)
    assert report["failed"] == 2 and report["reasons"] == {
        "order_unconfirmed": 1,
        "no_active_media": 1,
    }
    assert [(row["kind"], row["reason"]) for row in rows()] == [
        ("pictures", "order_unconfirmed"),
        (None, "no_active_media"),
    ]
    assert len(replay.t.transfers) == 4 and not logs()


def test_run_inactive_picture_total_budget(replay, capsys):
    t = replay.t
    stamp(t.picture(1), OPENED + 3)
    t.links = [OTHER_LINK]
    t.before_copy = lambda: t.sleep(270)
    report = batch(replay, capsys)
    start = replay.scans[0] - 10
    assert replay.save_times == [(start + 30, start + 308)]
    assert report["failed"] == 1 and report["reasons"] == {"order_unconfirmed": 1}
    assert not logs()


@pytest.mark.parametrize("failure", ["transfer", "fetch-timeout", "decode", "timeout", "match"])
def test_run_inactive_picture_errors_continue(replay, capsys, failure):
    replay.pages = [gallery([(12, 270, 700, 65), (590, 270, 700, 95)])]
    t = replay.t
    stamp(t.picture(1), OPENED + len(ROUTE))
    t.links = [OTHER_LINK]
    run = t.run
    failures = []

    def fail(argv, **kwargs):
        if failure in ("transfer", "fetch-timeout") and argv[-2].startswith("image-"):
            failures.append(failure)
            if failure == "fetch-timeout":
                raise subprocess.TimeoutExpired(argv, 1)
            return subprocess.CompletedProcess(argv, 22, b"", b"")
        if "-xerror" in argv and argv[-1].endswith(".png") and failure in ("decode", "timeout"):
            failures.append(failure)
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, 1)
            return subprocess.CompletedProcess(argv, 1, "", "")
        if failure == "match" and "-filter_complex" in argv:
            failures.append(failure)
            raise subprocess.TimeoutExpired(argv, 1)
        return run(argv, **kwargs)

    def next_card(action):
        if action == BACK and replay.inputs.count(BACK) == 1:
            t.run = run
            t.add()

    t.run = fail
    replay.on_input = next_card
    report = batch(replay, capsys)
    assert failures and report["bottom"] and report["saved"] == report["failed"] == 1
    assert report["reasons"] == {"no_active_media": 1}
    assert replay.saves == [(5, None, "no_active_media")] * 4 + [(0, "video", None)]
    assert not list(Path("process").glob("*"))


@pytest.mark.parametrize("case", ["wins", "miss", "vanished", "cover"])
def test_run_closed_video_before_inactive_picture(replay, capsys, case):
    t = replay.t
    page = stamp(t.picture(1), OPENED + 3)
    t.links = [OTHER_LINK]
    if case == "cover":

        def load(command):
            if len(replay.saves) == 1 and len(t.links) == 1:
                t.add()

        replay.before = load
    else:
        closed_clip(t, when=OPENED + 3)
    if case == "vanished":
        run = t.run

        def vanish(argv, **kwargs):
            if len(argv) == 13 and argv[10].startswith("video-"):
                return subprocess.CompletedProcess(argv, 22, b"", b"")
            return run(argv, **kwargs)

        t.run = vanish
    t.scores = {page: 0.6, clip(): 0.1 if case == "miss" else 0.9}
    report = batch(replay, capsys)
    [row] = rows()
    start = replay.scans[0] - 10
    assert replay.save_times[0] == (start + 30, start + 38)
    if case in ("wins", "cover"):
        assert report["saved"] == 1 and (row["kind"], row["reason"]) == ("video", None)
        assert replay.saves == [(5, None, "no_active_media")] * int(case == "cover") + [
            (0, "video", None)
        ]
        assert t.compared.count(page) == (18 if case == "cover" else 9)
        assert len(logs()) == 1
    else:
        assert report["failed"] == 1 and report["reasons"] == {"order_unconfirmed": 1}
        assert row["kind"] == "pictures" and replay.saves == [(5, None, "no_active_media")] * 5
        assert t.compared.count(page) == (90 if case == "miss" else 45)
        assert_no_video()
    assert not list(Path("process").glob("*"))


@pytest.mark.parametrize("complete", [True, False])
def test_closed_first_version_priority(tablet, complete):
    data = clip(b"current")
    path = tablet.add(data=data if complete else data[:-2])
    stamp(path, OPENED)

    def finish(n):
        if n == 2:
            if not complete:
                path.write_bytes(data)
                stamp(path, OPENED + 1)
            tablet.links.clear()

    tablet.on_screen = finish
    tablet.scores[data] = 0.1
    code, result = redroid.save_result(batch_args())
    assert tablet.compared == [data] * 9 and len(tablet.transfers) == 1
    if complete:
        assert code == 4 and result["reason"] == "no_match"
    else:
        assert code == 3 and result["reason"] == "size"
        assert (result["have"], result["need"], result["duration_s"]) == (
            len(data) - 2,
            len(data),
            12.5,
        )
    assert_no_video()


def test_closed_account_scope(tablet, monkeypatch):
    cache = tablet.finder.parent.parent
    sentinel = tablet.finder / "sidebranch"
    sentinel.mkdir()
    secret = sentinel / "secret"
    secret.write_bytes(clip(b"secret"))
    (cache / ("b" * 32)).symlink_to(tablet.finder.parent, target_is_directory=True)
    (cache / ("c" * 32)).mkdir()
    (cache / ("c" * 32) / "finder").symlink_to(tablet.finder, target_is_directory=True)
    linked = cache / ("D" * 32) / "finder"
    linked.mkdir(parents=True)
    (linked / "video").symlink_to(sentinel, target_is_directory=True)
    for name in ("abc", "g" * 32, "e" * 33):
        video = cache / name / "finder/video"
        video.mkdir(parents=True)
        (video / "private").write_bytes(clip())
    tablet.picture(1)
    tablet.links.clear()
    script = redroid.vm_script()
    opened = []
    original = os.open

    def track(name, flags, *, dir_fd=None):
        assert flags & os.O_NOFOLLOW and not flags & (os.O_CREAT | os.O_WRONLY | os.O_RDWR)
        fd = original(name, flags, dir_fd=dir_fd)
        opened.append(name)
        return fd

    def read(request="scan"):
        return tablet.execute(script, ["-", "tablet", request, str(OPENED)])

    with monkeypatch.context() as m:
        m.setattr(os, "open", track)
        assert read() == (0, b"null")
        assert read("video-" + "0" * 64) == (22, b"")
        closed_clip(tablet, "current")
        code, raw = read()
        assert code == 0 and all(s not in raw for s in (b"/", b"current", b"a" * 32, b"secret"))
        listing = json.loads(raw)
        assert not listing["media_open"] and listing["pictures"] == listing["videos"] == []
        [item] = listing["late"]
        token = item["token"]
        assert read(token) == (0, clip() + hashlib.sha256(clip()).digest())
        second = cache / ("f" * 32) / "finder/video"
        second.mkdir(parents=True)
        (second / "neighbor").write_bytes(clip(b"another"))
        assert read(token) == (22, b"") and read() == (0, b"null")
        tablet.links.append(OTHER_LINK)
        assert json.loads(read()[1])["late"] == [item]
        assert read(token)[0] == 0
        tablet.links.append(OTHER_LINK.replace("a" * 32, "f" * 32))
        assert read() == read(token) == (24, b"")
    assert {"sidebranch", "secret", "private", "abc", "g" * 32, "e" * 33}.isdisjoint(opened)
    assert opened.count("image") == 1  # Only the active-root scan.


@pytest.mark.parametrize("opened", [False, True])
def test_closed_invalid_neighbors(tablet, monkeypatch, opened):
    current = tablet.add() if opened else closed_clip(tablet)
    closed_clip(tablet, "finder_video_img_bgm_track")
    closed_clip(tablet, "partial", clip()[:-1])
    closed_clip(tablet, "bad", b"bad box")
    closed_clip(tablet, "old", when=OPENED - 1)
    gone = closed_clip(tablet, "gone")
    tablet.holes[closed_clip(tablet, "hole").stat().st_ino] = len(clip()) - 1
    (tablet.video / "dir").mkdir()
    (tablet.video / "link").symlink_to(current)
    (tablet.video / "another").hardlink_to(closed_clip(tablet, "hard"))
    original_list = os.listdir
    original_open = os.open
    reads = []

    def listing(fd):
        names = original_list(fd)
        if gone.name in names:
            gone.unlink()
        return sorted(names, key=lambda n: n == current.name)

    def record(name, flags, *, dir_fd=None):
        if not flags & os.O_DIRECTORY:
            reads.append(name)
        return original_open(name, flags, dir_fd=dir_fd)

    monkeypatch.setattr(os, "listdir", listing)
    execute = tablet.execute

    def tracked(script, argv):
        with patch.object(os, "open", record):
            return execute(script, argv)

    monkeypatch.setattr(tablet, "execute", tracked)
    assert_video(redroid.save_result(batch_args()), clip())
    assert set(reads) == {current.name, "partial", "bad", "hole"}
    assert len(tablet.transfers) == 1


@pytest.mark.parametrize("change", ["gone", "replace", "partial", "during", "hash"])
def test_closed_transfer_changes(tablet, monkeypatch, change):
    path = closed_clip(tablet)
    pread = os.pread

    def vanish(fd, n, offset):
        data = pread(fd, n, offset)
        if n == len(clip()):
            path.unlink()
        return data

    def mutate():
        if change == "gone":
            path.unlink()
        elif change == "replace":
            closed_clip(tablet, "replacement").replace(path)
        elif change == "partial":
            path.write_bytes(clip()[:-1])
        elif change == "during":
            monkeypatch.setattr(os, "pread", vanish)
        else:
            tablet.alter = lambda b: b[:-1] + bytes([b[-1] ^ 1])

    tablet.before_copy = mutate
    code, result = redroid.save_result(batch_args())
    assert (code, result["reason"]) == (
        (1, "hash_mismatch") if change == "hash" else (5, "no_active_media")
    )
    assert len(tablet.transfers) == 1 and not tablet.compared
    assert_no_video()


@pytest.mark.parametrize("failure", ["symlink", "bad", "version", "picture", "root", "copy"])
def test_batch_preserves_source_guards(tablet, failure):
    path = tablet.add()
    neighbor = closed_clip(tablet)
    if failure == "symlink":
        path.unlink()
        path.symlink_to(neighbor)
    elif failure == "bad":
        path.write_bytes(b"invalid")
    elif failure == "version":
        tablet.before_copy = lambda: stamp(path, OPENED + 1)
    elif failure == "picture":
        page = tablet.picture(1)
        tablet.on_screen = lambda n: page.write_bytes(PNG + b"changed") if n == 2 else None
    else:
        other = tablet.finder.parent.parent / ("B" * 32) / "finder/video"
        other.mkdir(parents=True)

        def switch(n):
            if n == 2:
                tablet.links = [OTHER_LINK.replace("a" * 32, "B" * 32)]

        if failure == "copy":
            tablet.links = [OTHER_LINK]
            tablet.before_copy = lambda: switch(2)
        else:
            tablet.on_screen = switch
    code, result = redroid.save_result(batch_args())
    reason = {"symlink": "unsafe_path", "bad": "unsupported"}.get(failure, "source_changed")
    assert code == 1 and result["reason"] == reason
    assert not tablet.compared
    assert_no_video()


@pytest.mark.parametrize("options", [(), FILTER])
def test_closed_single_card_isolation(tablet, capsys, options):
    closed_clip(tablet)
    assert invoke(capsys, 5, *options)["reason"] == "no_active_media"
    assert not tablet.transfers and not tablet.compared
    old = stamp(tablet.picture(1), OPENED - 1)
    recent = stamp(tablet.picture(2), OPENED)
    tablet.scores.update({old: 0.90, recent: 0.10})
    assert invoke(capsys, 0, *options)["kind"] == "pictures"
    assert Counter(tablet.compared) == {recent: 18 if options else 9, old: 9}
    requests = [a[10:] for a in tablet.calls if Path(a[0]).name == "limactl"]
    assert requests == [["scan"]] * 3 + [[token] for token in tablet.transfers]
    assert len(tablet.transfers) == 2 and all(t.startswith("image-") for t in tablet.transfers)


@pytest.mark.parametrize("win", [False, True])
@pytest.mark.parametrize("reason", ["size", "hole", "no_match", "no_active_media", "multiple"])
def test_closed_retry_result(tablet, reason, win):
    data = clip(b"opening video")
    if reason == "no_match":
        tablet.add(data=data)
        tablet.scores[data] = 0.1
    elif reason != "no_active_media":
        opened = tablet.add(data=data if reason == "hole" else data[:-2])
        if reason == "hole":
            tablet.holes[opened.stat().st_ino] = len(data) - 2
        if reason == "multiple":
            tablet.add("another", clip()[:-1])
    args = batch_args()
    original = redroid.save_result(args)
    code, result = original
    assert code == {"size": 3, "hole": 3, "no_active_media": 5}.get(reason, 4)
    assert result["reason"] == ("multiple_candidates" if reason == "multiple" else reason)
    assert_no_video()
    tablet.transfers.clear()
    closed_clip(tablet)
    tablet.scores[clip()] = 0.90 if win else 0.1
    retry = redroid.save_result(args)
    assert len(tablet.transfers) == 1 + int(reason == "no_match")
    assert tablet.compared.count(clip()) == 9 and len(tablet.screens) == 18
    if win:
        assert_video(retry, clip())
    else:
        assert retry == original
        assert_no_video()


def test_closed_before_window(tablet):
    closed_clip(tablet, when=OPENED - 1)
    args = batch_args()
    assert redroid.scan(args) is None
    code, result = redroid.save_result(args)
    assert code == 5 and result["reason"] == "no_active_media"
    assert not tablet.transfers and not tablet.compared
    assert_no_video()


@pytest.mark.parametrize("win", [False, True])
def test_closed_inactive_bad_picture(tablet, win):
    page = tablet.picture(1)
    page.write_bytes(b"broken")
    stamp(page, OPENED)
    tablet.links = [OTHER_LINK]
    args = batch_args()
    original = redroid.save_result(args)
    assert original[0] == 5 and original[1]["reason"] == "no_active_media"
    closed_clip(tablet)
    tablet.scores[clip()] = 0.9 if win else 0.1
    result = redroid.save_result(args)
    assert tablet.compared == [clip()] * 9
    if win:
        assert_video(result, clip())
    else:
        assert result == original
        assert_no_video()


@pytest.mark.parametrize("old_matches", [False, True])
def test_closed_inactive_old_picture(tablet, old_matches):
    old = stamp(tablet.picture(1), OPENED - 1)
    if old_matches:
        recent = stamp(tablet.picture(2), OPENED)
        tablet.scores = {old: 0.9, recent: 0.1, clip(): 0.1}
    else:
        tablet.scores = {old: 0.45, clip(): 0.50}
    tablet.links = [OTHER_LINK]
    closed_clip(tablet)
    args = batch_args()
    args.recent_only = False
    code, result = redroid.save_result(args)
    assert code == 5 and result["reason"] == "no_active_media"
    assert old in tablet.compared and clip() in tablet.compared
    assert not args.picture_hit
    assert_no_video()


def test_closed_inactive_picture_timeout(replay):
    t = replay.t
    broken_picture(t, "timeout-then-png", recent=True)
    t.picture(2)
    t.links = [OTHER_LINK]
    closed_clip(t)
    t.scores[clip()] = 0.1
    args = batch_args()
    args.recent_only = False
    code, result = redroid.save_result(args)
    assert code == 1 and result["reason"] == "tool_error"
    assert_no_video()


def test_closed_neighbor_first(tablet):
    path = tablet.add(data=clip()[:-2])
    neighbor = closed_clip(tablet, data=clip(b"neighbor")).read_bytes()
    tablet.scores[neighbor] = 0.12
    args = batch_args()
    code, result = redroid.save_result(args)
    assert code == 3 and result["reason"] == "size" and len(tablet.transfers) == 1
    assert_no_video()
    path.write_bytes(clip())
    stamp(path, OPENED + 1)
    tablet.links.clear()
    assert_video(redroid.save_result(args), clip())
    assert len(tablet.transfers) == 3 and Counter(tablet.compared) == {neighbor: 18, clip(): 9}


@pytest.mark.parametrize("competitor", ["open", "picture"])
@pytest.mark.parametrize("score", [0.41, 0.40])
def test_closed_competition(tablet, competitor, score):
    closed_clip(tablet)
    if competitor == "picture":
        other = stamp(tablet.picture(1), OPENED)
    else:
        other = tablet.add(data=clip(b"other")).read_bytes()
    tablet.picture(2)
    tablet.scores = {other: score, clip(): 0.50}
    result = redroid.save_result(batch_args())
    # A close score can cancel outstanding comparisons in the second round.
    retries = tablet.compared.count(clip())
    assert 1 <= retries <= 9 and Counter(tablet.compared) == {other: 9 + retries, clip(): retries}
    assert len(tablet.transfers) == 2 and len(tablet.screens) == 9
    if score == 0.40:
        assert retries == 9
        assert_video(result, clip())
    else:
        assert result[0] == 4 and result[1]["reason"] == "no_match"
        assert_no_video()


def test_closed_too_close_preserves_miss(tablet, monkeypatch):
    tablet.add(data=clip()[:-1])
    first = closed_clip(tablet).read_bytes()
    second = closed_clip(tablet, "other", clip(b"other")).read_bytes()
    tablet.scores = {first: 0.72, second: 0.65}
    match = redroid.match_screens
    reasons = []

    def record(*args, **kwargs):
        try:
            return match(*args, **kwargs)
        except redroid.Stop as exc:
            reasons.append(exc.reason)
            raise

    monkeypatch.setattr(redroid, "match_screens", record)
    code, result = redroid.save_result(batch_args())
    assert reasons == ["close_scores"] and code == 3 and result["reason"] == "size"
    assert len(tablet.transfers) == 2
    assert_no_video()


def test_closed_wrong_clock(tablet):
    video_moments(tablet, [{0}, {2.7}, {4.7}, {6.7}, {1.223991}])
    tablet.links.clear()
    stamp(tablet.video / "xWT111", OPENED)
    code, result = redroid.save_result(batch_args())
    assert code == 5 and result["reason"] == "no_active_media"
    assert tablet.screens == [0, 2, 4, 6, 8] and tablet.compared == [clip()] * 5
    assert_no_video()


@pytest.mark.parametrize("case", ["close", "screens", "picture", "pages", "missing"])
def test_closed_skips_conflicts_and_posts(tablet, case):
    data = closed_clip(tablet, data=clip(b"neighbor")).read_bytes()
    if case in ("pages", "missing"):
        for page in picture_post(tablet):
            stamp(page, OPENED)
        if case == "missing":
            tablet.scores[PNG + b"\2"] = 0.1
    else:
        tablet.add()
        if case == "picture":
            stamp(tablet.picture(1), OPENED)
            tablet.scores[clip()] = 0.6
        else:
            other = tablet.add("second", clip(b"second")).read_bytes()
            if case == "screens":
                tablet.scores = {clip(): [0.9] + [0.1] * 8, other: [0.1] + [0.9] * 8}
    code, result = redroid.save_result(batch_args())
    assert data not in tablet.compared
    assert len(tablet.transfers) == (3 if case in ("pages", "missing") else 2)
    if case == "pages":
        assert code == 0 and result["kind"] == "pictures"
        assert [p.read_bytes() for p in sorted(Path(result["path"]).glob("*.png"))] == [
            PNG + bytes([i]) for i in (1, 2, 3)
        ]
    else:
        assert code == (3 if case == "missing" else 4)
        assert result["reason"] == {"close": "close_scores", "missing": "missing_pages"}.get(
            case, "multiple_candidates"
        )
        assert_no_video()


@pytest.mark.parametrize("missing", ["first", "last"])
def test_closed_post_without_open_files(tablet, missing):
    for page in picture_post(tablet):
        stamp(page, OPENED)
    closed_clip(tablet)
    tablet.links = [] if missing == "first" else [OTHER_LINK]

    def change(n):
        if n == 2:
            tablet.links = [OTHER_LINK] if missing == "first" else []

    tablet.on_screen = change
    code, result = redroid.save_result(batch_args())
    if missing == "first":
        assert code == 4 and result["reason"] == "order_unconfirmed"
    else:
        assert code == 1 and result["reason"] == "source_changed"
    assert not tablet.transfers and not tablet.compared
    assert_no_video()


def test_run_closed_post_retries(replay, capsys):
    t = replay.t
    pages = picture_post(t, order=(1, 2, 3) * 2)
    t.links.clear()
    closed_clip(t, when=OPENED + 3)

    def restore(n):
        if len(replay.saves) == 2:
            t.links = [OTHER_LINK]

    t.on_screen = restore
    assert batch(replay, capsys)["saved"] == 1
    assert replay.saves == [(4, "pictures", "order_unconfirmed")] * 2 + [(0, "pictures", None)]
    assert len(t.transfers) == 3 and clip() not in t.compared
    [bundle] = Path("process").iterdir()
    assert [p.read_bytes() for p in sorted(bundle.glob("*.png"))] == [p.read_bytes() for p in pages]


def test_closed_optional_tail(tablet):
    closed_clip(tablet)
    tablet.tools.rules.append(("-show_frames", subprocess.CompletedProcess([], 1, "", "")))
    assert_video(redroid.save_result(batch_args()), clip())
    assert len(tablet.tools.calls_matching("-show_frames")) == 1


@pytest.mark.parametrize("failure", ["probe", "empty", "decode", "timeout", "missing", "launch"])
def test_closed_decoder_failure(tablet, monkeypatch, failure):
    data = closed_clip(tablet, data=clip(b"bad")).read_bytes()
    closed_clip(tablet, "good")
    if failure == "missing":
        monkeypatch.setattr(shutil, "which", lambda name: None if name == "ffprobe" else name)

    def reject(argv, **kwargs):
        if "-show_streams" in argv and Path(argv[-1]).read_bytes() == data:
            if failure == "probe":
                return subprocess.CompletedProcess(argv, 1, "", "")
            if failure == "empty":
                return subprocess.CompletedProcess(argv, 0, "{}", "")
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, 1)
            if failure == "launch":
                raise OSError
        if (
            failure == "decode"
            and "-filter_complex" in argv
            and Path(argv[argv.index("-i") + 1]).read_bytes() == data
        ):
            return subprocess.CompletedProcess(argv, 1, "", "")
        return tablet.run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", reject)
    result = redroid.save_result(batch_args())
    if failure in ("timeout", "missing", "launch"):
        assert result[0] == 1 and result[1]["reason"] == "tool_error"
        assert_no_video()
    else:
        assert_video(result, clip())


@pytest.mark.parametrize("neighbors", [0, 1, 2])
@pytest.mark.parametrize("reuse", [False, True])
def test_run_open_first(replay, capsys, neighbors, reuse):
    t = replay.t
    t.add()
    if reuse:
        invoke(capsys)
        replay.scans.clear()
        t.transfers.clear()
        t.compared.clear()
    for i in range(neighbors):
        closed_clip(t, f"late-{i}", clip(bytes([i])), OPENED + 3)
    report = batch(replay, capsys)
    assert report["already_saved" if reuse else "saved"] == 1 and len(logs()) == 1
    assert replay.saves == [(0, "video", None)] and rows()[0]["reason"] is None
    assert len(t.transfers) == 1 and t.compared == [clip()] * 9
    start = replay.scans[0] - 10
    assert replay.save_times == [(start + 30, start + 38)]
    assert replay.scans == [start + i for i in (10, 20, 30, 30, 38)]


def test_run_video_without_bar_no_match(replay, capsys):
    replay.t.add()
    replay.t.scores[clip()] = 0.41
    report = batch(replay, capsys)
    start = replay.scans[0] - 10
    assert replay.save_times == [(start + s, start + s + 8) for s in (30, 53, 76, 99, 122)]
    assert replay.saves == [(4, "video", "no_match")] * 5
    assert report["failed"] == 1 and report["reasons"] == {"no_match": 1}
    assert_no_video()


@pytest.mark.parametrize("case", ["removed", "too_long", "intro"])
def test_run_closed_rejected(replay, capsys, case):
    t = replay.t
    closed_clip(t, when=OPENED + 3)
    if case == "removed":
        replay.notice = "This video has been deleted"
    if case == "too_long":
        t.tools.rules[0] = ("-show_streams", PROBE_OUTPUT.replace("7.476009", "1801"))
        t.times = list(range(64))
    if case == "intro":
        t.add("other", clip(b"other"))
        t.scores = {clip(b"other"): 0.1, clip(): ([0.90] + [0.10] * 8) * 10}
        t.details = dict.fromkeys(range(90), bytes([0, 255]) * (146 * 142 // 2))
    report = batch(replay, capsys)
    [row] = rows()
    if case == "intro":
        assert report["failed"] == 1 and row["reason"] == "no_match"
        assert len(replay.saves) > 1 and set(replay.saves) == {(4, "video", "no_match")}
        assert t.compared.count(clip()) == len(replay.saves) * 9
    else:
        assert report["skipped"] == 1 and row["reason"] == case
        if case == "removed":
            assert replay.saves == [(5, None, "no_active_media")] and not t.transfers
            assert len(replay.scans) == 4
        else:
            assert row["duration_s"] == 1801 and len(t.transfers) == 1
    assert_no_video()


def test_run_closed_notice_with_partial(replay, capsys):
    replay.notice = "Removed"
    replay.t.add(data=clip()[:-1])
    closed_clip(replay.t, when=OPENED + 3)
    report = batch(replay, capsys)
    assert report["stop"] == "bottom" and report["reasons"] == {"size": 1}
    assert not replay.t.transfers
    assert_no_video()


def test_closed_inactive_picture_same_pool(replay, monkeypatch):
    t = replay.t
    stamp(t.picture(1), OPENED)
    t.links = [OTHER_LINK]
    closed_clip(t)
    t.scores[clip()] = 0.7  # The picture competes with video on every screen.
    completed, checked = [], []
    synchronize = Barrier(5, timeout=5)
    match, tool = redroid.match, replay.tool

    def compare(screen, **kwargs):
        if kwargs.get("videos"):
            try:
                return match(screen, **kwargs)
            finally:
                completed.append(screen)
        assert len(completed) == 9
        result = match(screen, **kwargs)
        assert screen.is_file() and result.info.path.is_file()
        checked.append(screen)
        return result

    def count(argv, **kwargs):
        if "-filter_complex" in argv and len(completed) == 9 and len(t.compared) == 18:
            synchronize.wait()
        return tool(argv, **kwargs)

    replay.tool = count
    monkeypatch.setattr(redroid, "match", compare)
    args = batch_args()
    with patch.object(redroid, "ThreadPoolExecutor", wraps=redroid.ThreadPoolExecutor) as pools:
        code, result = redroid.save_result(args)
    assert (code, result["status"], result["reason"]) == (5, "nothing_playing", "no_active_media")
    assert args.picture_hit and Counter(checked) == Counter(completed)
    assert pools.call_count == 1 and replay.peak == 5 and replay.active == 0
    assert len(t.transfers) == 2 and len(t.screens) == 9 and not any(p.exists() for p in checked)
    assert not list(Path("process").glob("*"))
    assert_no_video()


def test_run_closed_same_pool(replay, capsys, monkeypatch):
    t = replay.t
    t.add("open", clip(b"open"))
    t.scores[clip(b"open")] = 0.10
    closed_clip(t, when=OPENED + 3)
    pools, completed = [], []
    synchronize = Barrier(5, timeout=5)
    match = redroid.match_screens
    tool = replay.tool

    def compare(pool, *args, **kwargs):
        assert replay.active == 0 and len(completed) == len(pools)
        pools.append(pool)
        result = match(pool, *args, **kwargs)
        assert replay.active == 0
        completed.append(len(t.compared))
        return result

    def count(argv, **kwargs):
        if "-filter_complex" in argv and len(t.compared) in (0, 9):
            synchronize.wait()
        if Path(argv[0]).name == "limactl" and len(argv) == 13:
            assert completed == [9] and replay.active == 0
        return tool(argv, **kwargs)

    monkeypatch.setattr(redroid, "match_screens", compare)
    replay.tool = count
    assert batch(replay, capsys)["saved"] == 1
    assert completed == [9, 27] and pools[0] is pools[1]
    assert replay.peak == 5 and replay.active == 0
    assert len(t.screens) == 9 and len(set(t.transfers)) == len(t.transfers) == 2


def growing_preload(replay):
    data = clip(b"").replace(struct.pack(">I", 12500), struct.pack(">I", 2_460_000))
    path = replay.t.add("long", data[:-8] + struct.pack(">I4s", 40_000_000, b"mdat"))

    def grow(command):
        if command == "limactl" and replay.page == PLAYER:
            os.truncate(path, 6_000_000 + len(replay.scans) * 1000)

    replay.before = grow


@pytest.mark.parametrize("case", ["first", "retry", "moving", "still"])
def test_run_closed_with_growing_preload(replay, capsys, case):
    t = replay.t
    replay.moving = case != "still"
    growing_preload(replay)
    closed_clip(t, when=OPENED + 3)
    if case == "retry":
        t.scores[clip()] = [0.1] * 9 + [0.9] * 9
    elif case != "first":
        t.scores[clip()] = 0.1
    report = batch(replay, capsys)
    start = replay.scans[0] - 10
    assert replay.save_times[0] == (start + 30, start + 38)
    if case != "first":
        assert replay.save_times[1] == (start + 53, start + 61)
    assert len(t.transfers) == len(replay.saves)
    if case in ("first", "retry"):
        assert report["saved"] == 1 and len(replay.saves) == (1 if case == "first" else 2)
        assert replay.saves[-1] == (0, "video", None) and rows()[0]["reason"] is None
        assert next(Path("download").glob("*.mp4")).read_bytes() == clip()
    else:
        assert set(replay.saves) == {(3, "video", "size")}
        if case == "moving":
            assert len(replay.saves) == 2 and report["reasons"] == {"possible_long": 1}
        else:
            assert report["failed"] == 1 and report["reasons"] == {"size": 1}
            assert replay.save_times[-1][1] >= start + 285
        assert_no_video()


@pytest.mark.parametrize("seconds,budget", [(600, 1260), (2460, 300)])
def test_run_closed_budget(replay, monkeypatch, capsys, seconds, budget):
    progress = redroid_run.Progress()
    monkeypatch.setattr(redroid_run, "Progress", lambda: progress)
    growth_replay(replay, monkeypatch, [1, 2, 3, 4], seconds=seconds)
    scan = redroid.scan

    def listing(args):
        return dict(scan(args), late=[dict(identity="late", have=200, need=200)])

    monkeypatch.setattr(redroid, "scan", listing)
    assert batch(replay, capsys)["reasons"] == {"size": 1}
    assert progress.budget == budget and progress.seen_late == {"late"}


def test_closed_progress_thresholds(replay):
    progress = redroid_run.Progress()
    replay.page, replay.moving = PLAYER, True
    tablet = SimpleNamespace(
        args=None, player=lambda: (SimpleNamespace(gray=replay.screen()), None, False)
    )
    late = dict(identity="late", have=100, need=100)
    video = dict(identity="long", have=4_000_000, need=30_000_000, duration_s=2460)
    with patch.object(redroid, "scan", return_value=dict(videos=[video], late=[late])):
        for _ in range(3):
            progress.observe(tablet)
    assert progress.moving()
    miss = dict(reason="size", need=30_000_000, duration_s=2460)
    for gap, have, expected in [
        (0, 5_000_000, None),
        (15, 5_000_001, None),
        (14, 5_000_002, None),
        (15, 5_000_003, 2460),
    ]:
        replay.t.sleep(gap)
        assert progress.unfinished(dict(miss, have=have)) == expected
    progress.note_late([dict(late, identity="another")])
    replay.t.sleep(15)
    assert progress.unfinished(dict(miss, have=6_000_000)) is None


def test_closed_idle_once(replay):
    progress = redroid_run.Progress()
    args = batch_args()
    tablet = SimpleNamespace(args=args, player=lambda: (None, None, False))
    replay.t.sleep(60)
    path = closed_clip(replay.t)
    progress.observe(tablet)
    assert progress.left() == 90
    replay.t.sleep(30)
    stamp(path, OPENED + 1)
    progress.observe(tablet)
    assert progress.left() == 60
    replay.t.sleep(60)
    progress.observe(tablet)
    assert progress.left() == 0


def test_run_closed_reopen(replay, capsys):
    t = replay.t
    path = t.add("open", clip(b"opening"))
    t.holes[path.stat().st_ino] = len(clip()) - 1
    first = closed_clip(t, when=OPENED + 3)
    t.scores[clip()] = [0.10] * 18 + [0.90] * 9
    current = clip(b"new")
    windows = []

    def opened(action):
        if replay.page == PLAYER:
            windows.append(OPENED + len(replay.inputs) - 1)
            if len(windows) == 2:
                assert first.stat().st_mtime_ns < windows[-1]
                closed_clip(t, "current", current, windows[-1])

    replay.on_input = opened
    assert batch(replay, capsys, "--min-pause", "20", "--max-pause", "20")["saved"] == 1
    assert replay.saves == [(3, "video", "hole")] * 2 + [(0, "video", None)]
    assert rows()[0]["attempts"] == len(windows) == 2
    copied = [int(a[11]) for a in t.calls if Path(a[0]).name == "limactl" and len(a) == 13]
    assert copied == [windows[0], *windows]
    assert Counter(t.compared) == {clip(): 18, current: 9}
    assert next(Path("download").glob("*.mp4")).read_bytes() == current


def test_run_closed_reopen_long(replay, capsys):
    t = replay.t
    path = t.add()
    t.holes[path.stat().st_ino] = len(clip()) - 1
    closed_clip(t, when=OPENED + 3)
    t.scores[clip()] = 0.1

    def reopen(action):
        if action == BACK and replay.events.count("stamp") == 1:
            t.links.clear()
            growing_preload(replay)

    replay.on_input = reopen
    report = batch(replay, capsys)
    assert report["reasons"] == {"possible_long": 1} and rows()[0]["attempts"] == 2
    assert replay.saves == [(3, "video", "hole")] * 2 and len(t.transfers) == 2
    assert_no_video()


def test_run_five_closed_then_sixth(replay, capsys):
    t = replay.t
    replay.pages = six_cards()
    clips = [clip(bytes([i])) for i in range(5)]
    actions = []

    def play(action):
        if action == BACK:
            t.links.clear()
            replay.before = lambda command: None
        if replay.page != PLAYER:
            return
        n = len(actions)
        actions.append(action)
        if n == 5:
            replay.notice = "Removed"
            return
        closed_clip(t, f"current-{n}", clips[n], OPENED + len(replay.inputs) - 1)
        if n == 1:
            growing_preload(replay)
        elif n > 1:
            t.links.append(OTHER_LINK)

    replay.on_input = play
    report = batch(replay, capsys, "--min-pause", "0", "--max-pause", "0")
    assert report["bottom"] and report["saved"] == 5 and report["failed"] == 0
    assert report["seen"] == 6 and report["reasons"] == {"removed": 1}
    assert len(actions) == 6 and actions[-1] == "tap 873 836"
    assert replay.saves == [(0, "video", None)] * 5 + [(5, None, "no_active_media")]
    records = {r["sha256"]: r for r in logs()}
    assert len(records) == len(list(Path("download").glob("*.mp4"))) == 5
    for row, data in zip(rows()[:5], clips, strict=True):
        assert row["status"] == "saved" and row["sha256"] == hashlib.sha256(data).hexdigest()
        assert (Path("download") / records[row["sha256"]]["name"]).read_bytes() == data
    assert len(t.transfers) == 5 and replay.active == 0 and replay.peak <= 5


@pytest.mark.parametrize(
    "case",
    ["normal", "higher", "timestamp", "slow", "pictures", "moved", "text_links"]
    + ["light_after", "white_strip", "light_first", "stale_screen", "late_close"],
)
def test_run_share(replay, capsys, case):
    replay.icon, replay.problem = "share", case
    if case == "pictures":
        for page in picture_post(replay.t, order=(2, 3, 1) * 2):
            stamp(page, OPENED + 100)
    else:
        replay.t.add()
    if case == "higher":
        replay.icon_shift = 18
    if case == "timestamp":
        replay.clips = [parcel(LINK + "2"), parcel(LINK + "2", stamp=2), parcel(LINK)]
    if case == "text_links":
        replay.clips[-1] = parcel(LINK, text_links=LINK)
    if case == "moved":
        replay.clips = [b"Result: Parcel(00000000 00000000 '........')", parcel(LINK, LINK)]
    retry = case in ("light_first", "stale_screen")
    if retry:
        replay.clips.insert(0, parcel())
    if case == "light_first":
        replay.background = 240

    def change(command):
        if case == "slow" and command == "limactl" and replay.page == PLAYER and not replay.scans:
            replay.t.sleep(13)
        if case == "light_first" and command == CLIPBOARD and replay.clip_reads:
            replay.background = 160
        if case == "stale_screen" and command == "pmset" and replay.clip_reads == [replay.t.now]:
            replay.t.sleep(6)
        if replay.copy_times:
            if case in ("light_after", "white_strip"):
                replay.background = 240 if case == "light_after" else 247
            if case == "late_close":
                replay.sheet = replay.t.now - replay.copy_times[0] < 4

    replay.before = change
    report = batch(replay, capsys)
    tap = "tap 989 1658" if case == "higher" else SHARE
    copy = "tap 436 1462" if case == "moved" else COPY
    assert replay.inputs == ROUTE + ["tap 295 552", tap, copy, BACK] + [SWIPE] * 3
    assert report["saved"] == 1 and report["links"] == {"copied": 1}
    assert len(replay.clip_reads) == (3 if retry or case == "timestamp" else 2)
    attempt = 1 if retry else 0
    assert replay.clip_reads[: attempt + 1] == replay.scans[: attempt + 1]
    assert replay.scans[attempt] <= replay.copy_times[0] < replay.scans[attempt + 1]
    assert replay.save_times[0][0] >= replay.copy_times[0] + 10
    if case == "normal":
        assert replay.save_times[0][0] == replay.scans[0] + 20
    for entry in [*rows(), *logs()]:
        assert entry["share_link"] == LINK and entry["share_reason"] is None
        assert "secret" not in json.dumps(entry)


INVALID_CLIPS = {
    "http": parcel(LINK.replace("https", "http")),
    "host": parcel(LINK.replace("weixin.qq.com", "example.org")),
    "no_code": parcel(LINK.rsplit("/", 1)[0] + "/"),
    "extra": parcel(LINK + "/a"),
    "query": parcel(LINK + "?x"),
    "fragment": parcel(LINK + "#x"),
    "text": parcel("secret " + LINK),
    "space": parcel(LINK + " "),
    "multiple": parcel(LINK, LINK + "2"),
    "other_url": parcel(LINK, "http://example.org"),
    "count": parcel(LINK, length_error=1),
    "nul": parcel(LINK, terminator=1),
    "copies_differ": parcel(LINK, text_links=LINK + "2"),
    "text_links_nul": parcel(LINK, text_links=LINK, links_terminator=256),
    "long": parcel(LINK + "x" * 54),
    "not_url": parcel("secret text"),
}


@pytest.mark.parametrize(
    "case,reason,actions",
    [
        *(
            (case, "icon", [])
            for case in ("heart", "like", "missing", "no_like", "colored_like", "merged", "bright")
        ),
        *((case, "denied", []) for case in ("error", "exception", "malformed")),
        ("no_sheet", "menu", [SHARE]),
        *((case, "menu", [SHARE, BACK]) for case in ("absent", "two", "split", "far")),
        ("stale", "stale", [SHARE, COPY]),
        ("same_link", "stale", [SHARE, COPY]),
        ("stuck", "stale", [SHARE, COPY, BACK]),
        ("empty", "empty", [SHARE, COPY]),
        ("refused", "denied", [SHARE, COPY]),
        *((case, "format", [SHARE, COPY]) for case in INVALID_CLIPS),
    ],
)
def test_run_share_refusal(replay, capsys, case, reason, actions):
    replay.t.add()
    replay.problem = case
    replay.icon = case if reason == "icon" else "share"
    if case == "bright":
        replay.background = 240
    if reason == "denied" and not actions:
        replay.clips = [
            {"error": None, "exception": parcel(exception=1), "malformed": b"secret"}[case]
        ]
    elif case == "stale":
        replay.clips = [parcel(LINK)]
    elif case == "same_link":
        replay.clips = [parcel(LINK), parcel(LINK, text_links=LINK)]
    elif case in ("empty", "refused"):
        replay.clips[-1] = parcel() if case == "empty" else None
    elif reason == "format":
        replay.clips[-1] = INVALID_CLIPS[case]
    report = batch(replay, capsys)
    assert replay.inputs == ROUTE + ["tap 295 552", *actions, BACK] + [SWIPE] * 3
    assert report["saved"] == 1 and report["links"] == {reason: 1}
    assert next(Path("download").glob("*.mp4")).read_bytes() == clip()
    if case in ("no_sheet", "stuck"):
        assert replay.scans[1] - replay.scans[0] == (11 if case == "no_sheet" else 13)
    if case in ("stale", "same_link"):
        assert 4 <= replay.clip_reads[-1] - replay.clip_reads[0] <= 7
    else:
        assert len(replay.clip_reads) == (2 if reason == "icon" or COPY in actions else 1)
    for entry in [rows()[0], logs()[0]]:
        assert entry["share_link"] is None and entry["share_reason"] == reason
        assert "weixin" not in json.dumps(entry) and "secret" not in json.dumps(entry)


@pytest.mark.parametrize("seconds", [1, 3])
@pytest.mark.parametrize("point", ["card", "share", "copy", "back", "observe", "save", "return"])
def test_run_share_transition(replay, capsys, point, seconds):
    replay.icon, replay.dimming = "share", 0.3
    if point == "back":
        replay.problem = "absent"
    replay.t.add()
    screen = replay.screen
    frames = []

    def transition():
        if replay.page != PLAYER:
            return screen()
        at_point = {
            "card": not replay.scans,
            "share": replay.inputs[-1] == SHARE,
            "copy": replay.inputs[-1] == COPY,
            "back": replay.inputs[-1] == BACK,
            "observe": len(replay.scans) == 2,
            "save": len(replay.scans) == 3,
            "return": replay.saves,
        }[point]
        if not at_point or (frames and replay.t.now >= frames[0] + seconds):
            return screen()
        frames.append(replay.t.now)
        if point == "card":
            return bytes(1168 * 1866)
        with patch.object(replay, "sheet", True), patch.object(replay, "problem", "height"):
            return screen()

    replay.screen = transition
    report = batch(replay, capsys)
    assert len(frames) == seconds and frames[-1] - frames[0] == seconds - 1
    action, reason = (BACK, "menu") if point == "back" else (COPY, "copied")
    assert replay.inputs == ROUTE + ["tap 295 552", SHARE, action, BACK] + [SWIPE] * 3
    assert report["saved"] == 1 and report["links"] == {reason: 1}


@pytest.mark.parametrize("dimming", [0.6, 0.3])
@pytest.mark.parametrize("shade", [20, 210])
@pytest.mark.parametrize(
    "case",
    ["height", "no_strip", "no_cancel", "after_copy", "after_back"]
    + ["observe", "save", "publish", "back"],
)
def test_run_share_unknown(replay, capsys, case, shade, dimming):
    replay.icon, replay.dimming = "share", dimming
    replay.problem = "absent" if case == "after_back" else case
    replay.t.add()
    panels = []

    def cover(command):
        if command != "screencap -p" or replay.page != PLAYER or SHARE not in replay.inputs:
            return
        replay.background = shade
        if {
            "after_copy": replay.copy_times,
            "after_back": BACK in replay.inputs,
            "observe": len(replay.scans) == 2,
            "save": len(replay.scans) == 3,
            "publish": replay.t.compared,
            "back": replay.saves,
        }.get(case, True):
            panels.append(replay.t.now)
            replay.sheet = True
            if case not in ("no_strip", "no_cancel"):
                replay.problem = "height"

    replay.before = cover
    assert batch(replay, capsys, code=1)["stop"] == "unexpected_page"
    actions = [] if case in ("height", "no_strip", "no_cancel") else [COPY]
    if case == "after_back":
        actions = [BACK]
    assert replay.inputs == ROUTE + ["tap 295 552", SHARE, *actions]
    assert len(panels) == 12 and panels[-1] - panels[0] == 11
    assert len(replay.saves) == len(logs()) == int(case == "back")


def test_run_share_other_activity(replay, capsys):
    replay.icon, replay.problem = "share", "other_activity"
    replay.t.add()
    assert batch(replay, capsys, code=1)["stop"] == "foreground"
    assert replay.inputs == ROUTE + ["tap 295 552", SHARE]
    assert not replay.saves and not logs()


@pytest.mark.parametrize(
    "case", ["ocr", "copy", "back", "twice", "closed", "after_copy", "moving", "slow_retry"]
)
def test_run_share_stale_menu(replay, capsys, case):
    t = replay.t
    replay.icon = "share"
    if case in ("back", "closed"):
        replay.problem = "absent"
    if case == "after_copy":
        replay.problem = "stuck"
    t.add()
    reads = 0
    delays = []
    twice = case in ("twice", "slow_retry")

    def slow(command):
        nonlocal reads
        if case == "moving" and delays and command == "screencap -p":
            replay.problem = "height" if t.now == delays[0] else ""
        if not replay.sheet or len(delays) >= (2 if twice else 1):
            return
        if case == "after_copy" and (not replay.copy_times or t.now < replay.copy_times[0] + 11):
            return
        if command == "tesseract":
            reads += 1
        if case == "slow_retry" and delays:
            if command != "tesseract":
                return
        elif case == "ocr":
            if command != "tesseract" or reads != 2:
                return
        elif command != "pmset" or reads < (1 if case == "after_copy" else 2):
            return
        t.sleep(6)
        delays.append(t.now)
        reads = 0
        if case == "copy":
            replay.problem = "moved"
        if case == "closed":
            replay.sheet = False

    replay.before = slow
    report = batch(replay, capsys, code=int(twice))
    first = ROUTE + ["tap 295 552", SHARE]
    if twice:
        assert len(delays) == 2 and report["stop"] == "stale_screen"
        assert replay.inputs == first and not replay.saves and not logs()
        return
    if case == "moving":
        assert replay.copy_times == [delays[0] + 1]
    actions = {"back": [BACK], "closed": [], "copy": ["tap 436 1462"], "after_copy": [COPY, BACK]}
    reason = {"back": "menu", "closed": "menu", "after_copy": "stale"}.get(case, "copied")
    assert len(delays) == report["saved"] == 1 and report["links"] == {reason: 1}
    assert replay.inputs == first + actions.get(case, [COPY]) + [BACK] + [SWIPE] * 3


@pytest.mark.parametrize("seconds", [6, 7, 8, 9])
@pytest.mark.parametrize("case", ["stuck", "no_sheet"])
def test_run_share_slow_read(replay, capsys, case, seconds):
    replay.icon, replay.problem = "share", case
    replay.t.add()
    times = {}
    delayed = []
    action, tool = (COPY, "tesseract") if case == "stuck" else (SHARE, "ffmpeg")

    def record(event):
        times[event] = replay.t.now

    def slow(command):
        if command == tool and action in times and replay.t.now == times[action] + seconds:
            delayed.append(replay.t.now)
            replay.t.sleep(6)

    replay.on_input, replay.before = record, slow
    report = batch(replay, capsys)
    assert delayed == [times[action] + seconds]
    actions, reason = ([COPY, BACK], "stale") if case == "stuck" else ([], "menu")
    assert replay.inputs == ROUTE + ["tap 295 552", SHARE, *actions, BACK] + [SWIPE] * 3
    assert report["saved"] == 1 and report["links"] == {reason: 1}
    assert times[BACK] - times["tap 295 552"] < 90


@pytest.mark.parametrize("point,seconds", [("clipboard", 1), ("back", 12), ("back", 15)])
def test_run_share_bright_page(replay, capsys, point, seconds):
    replay.icon = "share"
    replay.t.add()
    if point == "clipboard":
        replay.clips[-1] = "timeout"
    screen = replay.screen
    bright = []

    def frame():
        data = screen()
        if replay.page != PLAYER:
            return data
        if point == "clipboard" and len(replay.clip_reads) == 2:
            start = replay.clip_reads[1] + 30
        elif point == "back" and replay.saves:
            start = replay.save_times[0][1]
        else:
            return data
        if start <= replay.t.now < start + seconds:
            bright.append(replay.t.now)
            data = bytearray(data)
            paint(data, (10, 52, 50, 55, 250))
            if seconds == 15:
                paint(data, (890, 1570, 278, 140, 90))
        return bytes(data)

    replay.screen = frame
    report = batch(replay, capsys)
    assert replay.inputs == ROUTE + ["tap 295 552", SHARE, COPY, BACK] + [SWIPE] * 3
    assert report["bottom"] and report["saved"] == 1 and replay.t.now < 90
    if point == "clipboard":
        assert bright == [replay.clip_reads[1] + 30]
        assert replay.scans[1] == bright[0] + 1 and report["links"] == {"denied": 1}
    else:
        assert bright == [replay.save_times[0][1]] and report["links"] == {"copied": 1}


@pytest.mark.parametrize("shade", [215, 230])
def test_run_bright_retry(replay, capsys, shade):
    replay.pages = [gallery([(12, 270, 700, 65), (590, 270, 700, 120)])]
    first, second = "tap 295 552", "tap 873 552"
    t = replay.t
    entered = []

    def change(action):
        if action == first:
            entered.append(t.now)
            replay.arrow_shade = shade if len(entered) < 3 else 190
            replay.icon = "share"
        if action == second:
            assert not replay.saves and not replay.clip_reads and not logs()
            replay.arrow_shade, replay.icon = 190, ""
            t.add("second", clip(b"second"))
        if action == BACK and replay.inputs[-2] == first:
            assert t.now - entered[-1] == 12
            assert not replay.scans and not replay.clip_reads
            assert rows()[0]["reason"] == "bright_player"

    replay.on_input = change
    for attempt in (1, 2, 3):
        replay.page = CHAT
        replay.inputs.clear()
        replay.scans.clear()
        replay.clip_reads.clear()
        if attempt == 3:
            t.links.clear()
            t.add()
            replay.clips = [parcel(), parcel(LINK)]
        report = batch(replay, capsys)
        actions = [SHARE, COPY] if attempt == 3 else []
        later = [second, BACK] if attempt == 1 else []
        assert replay.inputs == ROUTE + [first, *actions, BACK, *later] + [SWIPE] * 3
        row, older = rows()
        assert older["status"] == "saved" and older["attempts"] == 1
        assert row["attempts"] == row["night_count"] == attempt
        assert report["bottom"] and report["seen"] == 2
        if attempt < 3:
            assert report["items"] == [dict(card=1, month="2024-02", reason="bright_player")]
            assert report["failed"] == 1 and report["links"] == {"icon": 2}
            assert (row["status"], row["reason"], row["share_reason"]) == (
                "failed",
                "bright_player",
                "icon",
            )
            assert row["sha256"] is None and len(replay.saves) == len(logs()) == 1
            [video] = Path("download").glob("*.mp4")
            assert video.read_bytes() == clip(b"second")
        else:
            assert report["saved"] == report["already_saved"] == 1 and not report["failed"]
            assert row["status"] == "saved" and len(logs()) == 2


def check_bright_pair(replay, capsys):
    replay.pages = [gallery([(12, 270, 700, 65), (590, 270, 700, 120)])]
    replay.icon = "share"
    first, second = "tap 295 552", "tap 873 552"

    def open_card(action):
        if action == second:
            assert not replay.clip_reads and not replay.saves and not logs()
            replay.arrow_shade, replay.icon = 190, ""
            replay.t.add("second")

    replay.on_input = open_card
    report = batch(replay, capsys)
    assert replay.inputs == ROUTE + [first, BACK, second, BACK] + [SWIPE] * 3
    row, older = rows()
    assert (row["status"], row["reason"], row["attempts"]) == ("failed", "bright_player", 1)
    assert report["reasons"] == {"bright_player": 1} and older["status"] == "saved"
    assert report["saved"] == len(replay.saves) == len(logs()) == 1


def bright_opening(replay, shade, case, second=PLAYER):
    looks = 0
    stale = {"first_stale": 1, "later_stale": 5, "last_stale": 12}.get(case)
    notice = {"read": 1, "last_read": 12}.get(case)

    def change(command):
        nonlocal looks
        if replay.inputs[-1:] != ["tap 295 552"]:
            return
        if second != PLAYER:
            assert not command.startswith("input ")
        if command == "dumpsys activity activities":
            looks += 1
            replay.page = LIST if case == "list" and looks == 1 else PLAYER
            if looks == 2:
                replay.page = second
            replay.problem = "loading" if case == "loading" and looks == 1 else ""
            replay.notice = "Expired" if looks == notice else ""
            replay.arrow_shade = None if replay.notice else shade
        if command == "ffmpeg" and looks == stale:
            replay.t.sleep(2.5)
        if command == "tesseract" and (replay.notice or case == "stale_takeover"):
            replay.t.sleep(5.1)

    replay.before = change


@pytest.mark.parametrize("shade", [215, 230])
@pytest.mark.parametrize("case", ["list", "first_stale", "later_stale", "loading", "read"])
def test_run_bright_transition(replay, capsys, shade, case):
    bright_opening(replay, shade, case)
    check_bright_pair(replay, capsys)


@pytest.mark.parametrize("split", [484, 584])
def test_run_bright_split(replay, capsys, split):
    replay.background, replay.arrow_shade = 60, 230
    screen = replay.screen

    def frame():
        data = bytearray(screen())
        if replay.page == PLAYER:
            paint(data, (split, 100, 1168 - split, 1470, 210))
        return bytes(data)

    replay.screen = frame
    check_bright_pair(replay, capsys)


@pytest.mark.parametrize(
    "case,second,stop",
    [
        ("away", "SecurityUI", "unexpected_page"),
        ("away", "other_app", "unexpected_page"),
        ("away", None, "unexpected_page"),
        ("first_stale", "SecurityUI", "unexpected_page"),
        ("first_stale", "other_app", "unexpected_page"),
        ("stale_takeover", CHAT, "unexpected_page"),
        ("last_stale", PLAYER, "stale_screen"),
        ("last_read", PLAYER, "stale_screen"),
        ("takeover", CHAT, "count"),
    ],
)
def test_run_bright_interrupted(replay, capsys, case, second, stop):
    replay.icon = "share"
    bright_opening(replay, 230, case, second)
    report = batch(replay, capsys, "--count", "1", code=int(case != "takeover"))
    assert report["stop"] == stop and report["reasons"] == {"interrupted": 1}
    assert replay.inputs == ROUTE + ["tap 295 552"]
    assert not replay.clip_reads and not replay.saves and not logs()
    if case == "takeover":
        assert replay.t.now >= 120


def test_run_bright_reopen(replay, capsys):
    replay.icon = "share"
    replay.t.add()
    replay.t.hole = len(clip()) - 2

    def reopen(action):
        if action == "tap 295 552" and BACK in replay.inputs:
            replay.arrow_shade = 230

    replay.on_input = reopen
    report = batch(replay, capsys, code=1)
    assert replay.saves == [(3, "video", "hole")] * 2 and not logs()
    assert replay.inputs == ROUTE + ["tap 295 552", SHARE, COPY, BACK, "tap 295 552"]
    assert report["stop"] == "unexpected_page" and report["reasons"] == {"interrupted": 1}
    [row] = rows()
    assert (row["status"], row["reason"], row["attempts"]) == ("opening", None, 2)


@pytest.mark.parametrize("shade", [190, 215, 230])
def test_run_bright_recovers(replay, capsys, shade):
    replay.icon = "share"
    replay.t.add()
    frames = []

    def recover(command):
        if replay.page == PLAYER and command == "screencap -p" and not replay.clip_reads:
            frames.append(replay.t.now)
            replay.arrow_shade = shade if replay.t.now - frames[0] < 5 else 190
            assert replay.inputs == ROUTE + ["tap 295 552"]

    replay.before = recover
    assert batch(replay, capsys)["saved"] == 1
    assert replay.scans[0] - frames[0] == (10 if shade == 190 else 15)
    assert replay.inputs == ROUTE + ["tap 295 552", SHARE, COPY, BACK] + [SWIPE] * 3


def test_run_bright_fifth_failure(replay, capsys):
    replay.pages = six_cards()
    replay.icon, replay.arrow_shade = "share", 230
    report = batch(replay, capsys, code=1)
    assert report["stop"] == "failures" and report["failed"] == 5
    assert replay.inputs.count(BACK) == 4 and replay.inputs[-1] == "tap 295 836"
    assert [row["reason"] for row in rows()] == ["bright_player"] * 5
    assert not replay.saves and not replay.clip_reads and not logs()


def test_run_bright_keeps_link(replay, capsys):
    replay.icon = "share"
    assert batch(replay, capsys)["failed"] == 1
    assert rows()[0]["share_link"] == LINK
    replay.page, replay.arrow_shade = CHAT, 215
    replay.inputs.clear()
    replay.clip_reads.clear()
    replay.saves.clear()
    report = batch(replay, capsys)
    assert report["reasons"] == {"bright_player": 1} and report["links"] == {"copied": 1}
    assert replay.inputs == ROUTE + ["tap 295 552", BACK] + [SWIPE] * 3
    assert rows()[0]["share_link"] == LINK and not replay.clip_reads and not replay.saves


@pytest.mark.parametrize(
    "case",
    [
        "overlay",
        "dim",
        "black",
        "white",
        "sheet",
        "activity",
        "last_activity",
        "last_frame",
        "missing",
        "merged",
        "heart",
        "dim_icon",
        "no_arrow",
        "notice",
    ],
)
def test_run_bright_unsafe(replay, capsys, case):
    replay.icon, replay.arrow_shade = "share", 230
    if case == "notice":
        replay.notice = "Expired"
    if case in ("missing", "merged", "heart"):
        replay.icon = case
    screen = replay.screen

    def change(action):
        if replay.page == PLAYER:
            replay.sheet = case == "sheet"
            if case == "activity":
                replay.page = "SecurityUI"
            if case == "overlay":
                replay.problem = case

    def frame():
        pixels = screen()
        if replay.page != PLAYER:
            return pixels
        if case == "dim":
            return pixels.translate(bytes(round(v * 0.7) for v in range(256)))
        if case in ("black", "white") or case == "last_frame" and replay.reads[PLAYER] > 12:
            return bytes([250 if case == "white" else 0]) * len(pixels)
        if case == "last_activity" and replay.reads[PLAYER] == 13:
            replay.page = "SecurityUI"
        data = bytearray(pixels)
        if case == "dim_icon":
            for y in range(1658, 1696):
                i = y * 1168 + 903
                data[i : i + 34] = data[i : i + 34].replace(b"\xcd", b"\xc3")
        if case == "no_arrow":
            paint(data, (10, 52, 50, 55, 230))
        if case == "notice":
            player_icons(data, "share", 0)
        return bytes(data)

    replay.screen, replay.on_input = frame, change
    report = batch(replay, capsys, code=1)
    expected = "foreground" if case in ("activity", "last_activity") else "unexpected_page"
    assert report["stop"] == expected
    assert replay.inputs == ROUTE + ["tap 295 552"]
    assert not replay.clip_reads and not replay.saves and not logs()
    if case.startswith("last_"):
        assert replay.reads[PLAYER] == 13
    else:
        assert rows()[0]["status"] == "opening" and report["reasons"] == {"interrupted": 1}


@pytest.mark.parametrize("case", ["list", "position", "app"])
def test_run_bright_return_guard(replay, capsys, case):
    replay.icon, replay.arrow_shade = "share", 215

    def change(action):
        if action == BACK:
            if case == "app":
                replay.page = "SecurityUI"
            else:
                replay.pages = [gallery([(12, 271 if case == "position" else 270, 700, 130)])]

    replay.on_input = change
    report = batch(replay, capsys, code=1)
    assert report["stop"] == ("foreground" if case == "app" else "lost_overlap")
    assert report["reasons"] == {"bright_player": 1} and report["failed"] == 1
    assert replay.inputs == ROUTE + ["tap 295 552", BACK]
    assert not replay.clip_reads and not replay.saves and not logs()


@pytest.mark.parametrize("transition", ["open", "close"])
@pytest.mark.parametrize("seconds", [6, 8])
def test_run_share_slow_menu(replay, capsys, transition, seconds):
    replay.icon = "share"
    replay.t.add()
    start = None

    def delay(action):
        nonlocal start
        if action == (SHARE if transition == "open" else COPY):
            start = replay.t.now
            replay.sheet = transition == "close"

    def refresh(command):
        nonlocal start
        if start is not None and replay.t.now >= start + seconds:
            replay.sheet = transition == "open"
            start = None

    replay.on_input, replay.before = delay, refresh
    report = batch(replay, capsys)
    assert replay.inputs == ROUTE + ["tap 295 552", SHARE, COPY, BACK] + [SWIPE] * 3
    assert report["links"] == {"copied": 1} and report["saved"] == 1
    assert replay.save_times[0][0] >= replay.copy_times[0] + 10


@pytest.mark.parametrize("pictures", [False, True])
def test_run_share_late_icon_long_video(replay, capsys, pictures):
    replay.icon, replay.background = "share", 240
    replay.moving = True
    t = replay.t
    header = clip(b"")[:-8] + struct.pack(">I4s", 40_000_000, b"mdat")
    long = t.add(data=header.replace(struct.pack(">I", 12500), struct.pack(">I", 2_460_000)))
    t.add("preload", header)
    replay.clips.insert(0, parcel())
    if pictures:
        for page in picture_post(t):
            stamp(page, OPENED + 100)
        frames, t.frames = t.frames, []
        masked = bytearray(frames[0])
        paint(masked, (0, 0, 250, 25, 210))

    def grow(command):
        if replay.page != PLAYER:
            return
        t.sleep(0.25)
        if command == CLIPBOARD and replay.clip_reads:
            replay.background = 100
        if pictures and replay.copy_times and command == "screencap -p":
            t.frames = [masked] * 2 if t.now - replay.copy_times[0] < 6 else frames
        if command == "limactl" and len(replay.scans) < 3:
            if pictures and len(replay.scans) == 2:
                assert t.frames[0] == masked
            os.truncate(long, (4 + len(replay.scans)) * 1_000_000)

    replay.before = grow
    report = batch(replay, capsys)
    if pictures:
        assert report["saved"] == 1 and len(logs()[0]["pages"]) == 3
        assert replay.save_times[0][0] >= replay.copy_times[0] + 10
    else:
        assert report["skipped"] == 1 and report["reasons"] == {"possible_long": 1}
        assert not replay.saves and not logs()
    assert report["links"] == {"copied": 1}
    assert replay.scans[1] < replay.copy_times[0] < replay.scans[2]
    assert replay.scans[2] - replay.scans[0] == 20
    assert replay.inputs == ROUTE + ["tap 295 552", SHARE, COPY, BACK] + [SWIPE] * 3


@pytest.mark.parametrize("case", ["two", "reset", "denied", "timeout", "duplicate"])
def test_run_share_cards(replay, capsys, case):
    replay.pages = [gallery([(12, 270, 700, 60), (590, 270, 700, 140)])]
    replay.icon = "share"
    video = replay.t.add()
    replay.clips = [parcel(), parcel(LINK), parcel(LINK), parcel(LINK + "2")]
    if case == "denied":
        replay.clips[0] = parcel(exception=1)
    if case == "timeout":
        replay.clips[1] = "timeout"

    def switch(action):
        if action == "tap 873 552":
            if case != "duplicate":
                video.write_bytes(clip(b"other"))
            if case == "reset":
                replay.icon = "heart"

    replay.on_input = switch
    report = batch(replay, capsys)
    first = [] if case == "denied" else [SHARE, COPY]
    second = [] if case == "reset" else first
    assert (
        replay.inputs
        == ROUTE + ["tap 295 552", *first, BACK, "tap 873 552", *second, BACK] + [SWIPE] * 3
    )
    expected = {
        "denied": [(None, "denied"), (None, "denied")],
        "timeout": [(None, "denied"), (LINK + "2", None)],
        "reset": [(LINK, None), (None, "icon")],
    }.get(case, [(LINK, None), (LINK + "2", None)])
    assert report["links"] == Counter(reason or "copied" for _, reason in expected)
    cards = rows()
    assert [(r["share_link"], r["share_reason"]) for r in cards] == expected
    assert len(replay.clip_reads) == (1 if case == "denied" else 4)
    stored = logs()
    by_hash = {hashlib.sha256(clip()).hexdigest(): expected[0]}
    if case != "duplicate":
        by_hash[hashlib.sha256(clip(b"other")).hexdigest()] = expected[1]
    assert {r["sha256"]: (r["share_link"], r["share_reason"]) for r in stored} == by_hash
    assert report["saved"] == len(stored) and report["already_saved"] == (case == "duplicate")


@pytest.mark.parametrize("case", ["link", "retry", "reopen", "notice"])
def test_run_share_resume(replay, capsys, case):
    replay.icon = "share"
    taps = [SHARE, COPY]
    if case == "notice":
        replay.notice = "Expired"
        assert batch(replay, capsys)["skipped"] == 1
        assert not replay.clip_reads and rows()[0]["share_reason"] == "icon"
        return
    if case == "reopen":
        replay.t.add()
        replay.t.hole = len(clip()) - 2
        replay.clips = [parcel(LINK)]

        def finish(action):
            if action == BACK:
                replay.t.hole = None

        replay.on_input = finish
        assert batch(replay, capsys)["saved"] == 1
        assert (
            replay.inputs == ROUTE + ["tap 295 552", *taps, BACK, "tap 295 552", BACK] + [SWIPE] * 3
        )
        assert logs()[0]["share_reason"] == rows()[0]["share_reason"] == "stale"
        return
    if case == "retry":
        replay.icon = "like"
    assert batch(replay, capsys)["failed"] == 1
    assert rows()[0]["share_link"] == (LINK if case == "link" else None)
    replay.page, replay.icon = CHAT, "share"
    replay.inputs.clear()
    replay.clip_reads.clear()
    replay.clips = [parcel(), parcel(LINK)]
    replay.t.add()
    assert batch(replay, capsys)["links"] == {"copied": 1}
    assert len(replay.clip_reads) == (2 if case == "retry" else 0)
    assert (
        replay.inputs
        == ROUTE + ["tap 295 552", *(taps if case == "retry" else []), BACK] + [SWIPE] * 3
    )
    assert rows()[0]["share_link"] == logs()[0]["share_link"] == LINK


@pytest.mark.parametrize("target", ["row", "record"])
def test_run_share_records(replay, capsys, target):
    replay.t.add()
    assert batch(replay, capsys)["saved"] == 1
    log = next(BOOK.parent.glob("redroid-*.jsonl"))
    for path in (BOOK, log):
        old = json.loads(path.read_bytes())
        del old["share_link"], old["share_reason"]
        path.write_text(json.dumps(old) + "\n")
    replay.page = CHAT
    assert batch(replay, capsys)["already_saved"] == 1
    replay.inputs.clear()
    path = BOOK if target == "row" else log
    old = json.loads(path.read_bytes())
    for pair in [
        {"share_link": LINK},
        {"share_reason": "icon"},
        {"share_link": None, "share_reason": None},
        {"share_link": LINK, "share_reason": "stale"},
        {"share_link": LINK + "/", "share_reason": None},
        {"share_link": None, "share_reason": "secret"},
        {"share_link": None, "share_reason": []},
    ]:
        path.write_text(json.dumps(old | pair) + "\n")
        assert batch(replay, capsys, code=1)["stop"] == "conflict" and not replay.inputs


def test_run_actions_and_resume(replay, capsys):
    replay.t.add()
    report = batch(replay, capsys)
    assert report["saved"] == report["seen"] == 1 and report["bottom"]
    assert replay.events == ROUTE + ["stamp", "tap 295 552", BACK] + [SWIPE] * 3
    assert len(replay.scans) == 5
    [row] = rows()
    assert row["sha256"] == logs()[0]["sha256"]
    assert row["date_precision"] == "month" and row["card_date"] == "2024-02-01"
    assert row["attempts"] == row["night_count"] == 1
    assert BOOK.stat().st_mode & 0o777 == 0o600
    assert BOOK.parent.stat().st_mode & 0o777 == 0o700
    replay.page = CHAT
    replay.t.links.clear()
    replay.inputs.clear()
    assert batch(replay, capsys)["already_saved"] == 1
    assert replay.inputs == ROUTE + [SWIPE] * 3
    assert rows() == [row]


def test_run_opening(replay, capsys):
    replay.t.add()
    pending = {}

    def tapped(action):
        if action.startswith("tap"):
            previous = {INFO: CHAT, FILTERS: INFO, LIST: FILTERS, PLAYER: LIST}[replay.page]
            pending[replay.t.now + 1] = previous, ""
            pending[replay.t.now + 2] = replay.page, "loading"
            pending[replay.t.now + 3] = replay.page, ""

    def refresh(command):
        if replay.t.now in pending:
            replay.page, replay.problem = pending.pop(replay.t.now)

    replay.on_input = tapped
    replay.before = refresh
    assert batch(replay, capsys, "--count", "1")["saved"] == 1
    assert not pending and replay.inputs == ROUTE + ["tap 295 552", BACK]


@pytest.mark.parametrize(
    "problem,allowed",
    [
        *((page, 0) for page in HOME_TITLES),
        ("group", 0),
        ("wrong", 0),
        ("blank", 0),
        ("plus", 0),
        ("avatars", 1),
        ("clear", 1),
        ("name", 1),
        ("recommend", 2),
    ],
)
def test_run_actions_refuse(replay, capsys, problem, allowed):
    replay.problem = problem
    assert not batch(replay, capsys, code=1)["bottom"]
    assert replay.inputs == ROUTE[:allowed]
    if problem in HOME_TITLES:
        assert replay.reads[CHAT] == 1


@pytest.mark.parametrize("extra", [["--count", "0"], ["--until", "now"], ["--conv", "bad"]])
def test_run_cli(capsys, extra):
    with pytest.raises(SystemExit) as exc:
        main([*RUN, *extra])
    assert exc.value.code == 2 and not capsys.readouterr().out


@pytest.mark.parametrize("seconds", [1800, 1801])
def test_run_card_duration(replay, capsys, seconds):
    replay.t.add()
    replay.t.times = list(range(64))
    replay.t.tools.rules[0] = ("-show_streams", PROBE_OUTPUT.replace("7.476009", str(seconds)))
    report = batch(replay, capsys)
    assert rows()[0]["duration_s"] == seconds
    if seconds == 1800:
        assert report["saved"] == len(logs()) == 1
    else:
        assert report["skipped"] == 1 and not logs() and not list(Path("download").glob("*"))
        assert rows()[0]["reason"] == "too_long"
        replay.page = CHAT
        assert batch(replay, capsys, "--max-seconds", "1801")["saved"] == 1


@pytest.mark.parametrize("source", ["pictures", "partial", "preloaded", "slow"])
def test_run_card(replay, capsys, source):
    t = replay.t
    if source == "pictures":
        picture_post(t, order=(2, 3, 1) * 2)
    elif source == "slow":

        def appear(command):
            if t.now >= 60 and not t.links:
                t.add()

        replay.before = appear
    else:
        t.add()
        other = clip(b"other").replace(struct.pack(">I", 12500), struct.pack(">I", 1810000))
        t.add("other", other[:-2] if source == "partial" else other)
        t.scores[other] = 0.1
    assert batch(replay, capsys)["saved"] == 1
    assert replay.events.count("stamp") == replay.inputs.count(BACK) == 1
    if source == "pictures":
        assert len(t.screens) == 6 and len(t.transfers) == 3
        [bundle] = Path("process").iterdir()
        assert (bundle / "text.txt").read_text() == "重复标题\npage-001\npage-002\npage-003\n"
        assert [x.read_bytes() for x in sorted(bundle.glob("*.png"))] == [
            PNG + bytes([i]) for i in (1, 2, 3)
        ]
    else:
        [video] = Path("download").glob("*.mp4")
        assert video.read_bytes() == clip()


@pytest.mark.parametrize("delay", [0, 2.5])
def test_run_old_picture_after_video_misses(replay, capsys, delay):
    t = replay.t
    old = t.picture(1).read_bytes()
    t.add()
    t.scores[clip()] = 0.1
    delayed = []

    def overhead(command):
        if command == "pmset" and len(replay.saves) > len(delayed) and replay.saves[-1][0]:
            delayed.append(len(t.transfers))
            t.sleep(delay)

    replay.before = overhead
    assert batch(replay, capsys)["saved"] == 1
    assert replay.saves == [(4, "video", "no_match")] * 3 + [(0, "pictures", None)]
    start = replay.scans[0] - 10
    elapsed = [s - start - i * 8 for i, (s, _) in enumerate(replay.save_times)]
    assert elapsed == [30 + i * (15 + delay) for i in range(4)]
    assert delayed == [1, 2, 3]
    assert [token.split("-")[0] for token in t.transfers] == ["video"] * 4 + ["image"]
    assert t.decoded == [old] and t.compared.count(old) == 9
    [bundle] = Path("process").iterdir()
    [page] = bundle.glob("*.png")
    assert page.read_bytes() == old and not list(Path("download").glob("*"))
    [log] = logs()
    assert log["kind"] == "pictures" and log["sha256"] == rows()[0]["sha256"]


def test_run_old_picture_after_empty(replay, capsys):
    t = replay.t

    def load(command):
        if len(t.screens) == 9 and not t.links and command == "pmset":
            t.picture(1)

    replay.before = load
    assert batch(replay, capsys)["saved"] == 1
    assert replay.saves == [(5, None, "no_active_media"), (0, "pictures", None)]
    assert len(t.screens) == 18 and len(t.decoded) == 1


def broken_picture(t, failure, *, recent):
    source = t.picture(1)
    header = b"wxgf\0\0\0\1\x40\1" if failure == "wxgf" else PNG
    source.write_bytes(header + b"truncated")
    stamp(source, OPENED + 100 if recent else OPENED - 1)
    run = t.run

    def fail(argv, **kw):
        nonlocal failure
        flag = "-show_streams" if failure == "probe" else "-xerror"
        if flag in argv and argv[-1].endswith(".png"):
            if failure in ("timeout", "timeout-then-png"):
                if failure == "timeout-then-png":
                    failure = "png"
                raise subprocess.TimeoutExpired(argv, kw["timeout"])
            if failure == "wxgf":
                assert "hevc" in argv
            return subprocess.CompletedProcess(argv, 183, "", "secret")
        return run(argv, **kw)

    t.run = fail


@pytest.mark.parametrize("failure", ["png", "wxgf", "probe"])
@pytest.mark.parametrize("recent", [False, True])
def test_run_bad_picture(replay, capsys, failure, recent):
    replay.pages = [gallery([(12, 270, 700, 65), (590, 270, 700, 95)])]
    t = replay.t
    broken_picture(t, failure, recent=recent)
    if recent:
        t.add()
        t.scores[clip()] = 0.1
    assert invoke(capsys, 1)["reason"] == "tool_error"
    reason = "no_match" if recent else "unsupported"
    for night in (1, 2):
        replay.page = CHAT
        replay.inputs.clear()
        t.transfers.clear()
        report = batch(replay, capsys)
        assert report["bottom"] and report["failed"] == 2 and not logs()
        assert report["reasons"] == {reason: 2}
        assert replay.inputs == ROUTE + ["tap 295 552", BACK, "tap 873 552", BACK] + [SWIPE] * 3
        assert sum(token.startswith("image-") for token in t.transfers) == (10 if recent else 4)
        assert [(r["status"], r["reason"], r["attempts"]) for r in rows()] == [
            ("failed", reason, night)
        ] * 2
        t.sleep(24 * 3600)


@pytest.mark.parametrize("failure", ["png", "timeout"])
def test_run_picture_with_video_match(replay, capsys, failure):
    replay.t.add()
    broken_picture(replay.t, failure, recent=True)
    report = batch(replay, capsys)
    assert report["bottom"] and report["saved"] == 1 and logs()[0]["kind"] == "video"
    assert invoke(capsys)["status"] == "already_saved"


def probe_size(t, suffix, width, height):
    probe = json.loads(PROBE_OUTPUT)
    probe["streams"][0].update(width=width, height=height)

    def dimensions(argv):
        return json.dumps(probe) if argv[-1].endswith(suffix) else PROBE_OUTPUT

    t.tools.rules[0] = ("-show_streams", dimensions)


@pytest.mark.parametrize("width,height", [(5000, 200), (60, 4000), (10000, 90), (0, 200)])
@pytest.mark.parametrize("source", ["old", "recent-with-video", "video"])
def test_run_picture_size(replay, capsys, width, height, source):
    t = replay.t
    probe_size(t, ".mp4" if source == "video" else ".png", width, height)
    if source != "old":
        t.add()
    if source != "video":
        stamp(t.picture(1), OPENED - 1 if source == "old" else OPENED + 100)
    single = invoke(capsys, 1)
    assert single["reason"] == "unsupported" and single["kind"] is None
    if source == "video":
        assert batch(replay, capsys, code=1)["stop"] == "unsupported"
        assert replay.inputs == ROUTE + ["tap 295 552"] and not logs()
    elif source == "old":
        replay.pages = [gallery([(12, 270, 700, 65), (590, 270, 700, 95)])]
        report = batch(replay, capsys)
        assert report["bottom"] and report["failed"] == 2 and not logs()
        assert [(r["kind"], r["reason"]) for r in rows()] == [("pictures", "unsupported")] * 2
        assert replay.inputs.count(BACK) == 2 and len(t.decoded) == 5
    else:
        assert batch(replay, capsys)["saved"] == 1 and logs()[0]["kind"] == "video"
        assert len(t.decoded) == 2


@pytest.mark.parametrize("recent", [False, True], ids=["old", "new"])
@pytest.mark.parametrize("arrive", [0, 45, 60, 70])
def test_run_bad_picture_during_download(replay, capsys, recent, arrive):
    t = replay.t
    broken_picture(t, "png", recent=recent)
    start = path = None

    def appear(command):
        nonlocal start, path
        if replay.page != PLAYER:
            return
        if start is None:
            start = t.now
        age = t.now - start
        if age >= arrive and path is None:
            path = t.add(data=clip()[:-1])
        if age >= 100 and path.stat().st_size < len(clip()):
            path.write_bytes(clip())

    replay.before = appear
    report = batch(replay, capsys)
    if recent and arrive == 70:
        assert report["bottom"] and report["reasons"] == {"unsupported": 1}
        assert len(t.screens) == 18 and not logs()
        return
    assert report["bottom"] and report["saved"] == 1 and not report["failed"]
    assert replay.inputs.count(BACK) == len(rows()) == report["seen"] == 1
    assert logs()[0]["kind"] == "video" and rows()[0]["status"] == "saved"


@pytest.mark.parametrize(
    "good,video,reason",
    [
        ("new", "complete", "order_unconfirmed"),
        ("miss", "complete", "no_match"),
        ("old", "complete", "no_match"),
        ("post", None, "unsupported"),
        ("post", "complete", "unsupported"),
        ("post", "long", "unsupported"),
        ("post", "late-long", "unsupported"),
        ("new", "partial", "order_unconfirmed"),
        ("miss", "partial", "multiple_candidates"),
    ],
)
def test_run_bad_picture_blocks_other_pictures(replay, capsys, good, video, reason):
    t = replay.t
    if video == "partial":
        t.add(data=clip()[:-1])
        t.add("other", clip()[:-2])
    elif video == "complete":
        t.add()
        t.scores[clip()] = 0.1
    elif video in ("long", "late-long"):
        data = clip(bytes(500)).replace(struct.pack(">I", 12500), struct.pack(">I", 1_900_000))
        source = t.add(data=data[:-200])
        start = 2 if video == "long" else 3

        def grow(command):
            if command == "limactl" and len(replay.scans) >= start:
                os.truncate(source, source.stat().st_size + 1)

        replay.before = grow
    if good == "post":
        for page in picture_post(t, order=(1, 2, 3) * 10, times=(1, 2)):
            stamp(page, OPENED + 100)
        t.frames[0] = bytes(1168 * 25)  # Only the save sees the bar.
    else:
        original = stamp(t.picture(1), OPENED - 1 if good == "old" else OPENED + 100)
        if good == "miss":
            t.scores[original] = 0.1
    bad = t.picture(3)
    bad.write_bytes(b"RIFF")
    stamp(bad, OPENED + 100)
    assert invoke(capsys, 1, *FILTER)["reason"] == "unsupported"
    replay.scans.clear()
    t.transfers.clear()
    report = batch(replay, capsys)
    assert report["bottom"] and report["failed"] == 1 and report["reasons"] == {reason: 1}
    assert not logs() and not list(Path("process").glob("*"))
    if good == "post":
        assert rows()[0]["kind"] == "pictures"
        assert set(Counter(t.transfers).values()) == {2}
    if good == "old":
        assert len({token for token in t.transfers if token.startswith("image-")}) == 1
    if good in ("new", "miss"):
        kind = "pictures" if good == "new" else "video"
        [row] = rows()
        assert row["kind"] == kind and row["attempts"] == 1
        assert set(replay.saves) == {(4, kind, reason)}


@pytest.fixture
def suspect_bar(replay, monkeypatch):
    # Only the second frame inside save_result has a damaged strip.
    blank = bytes(1168 * 25)
    replay.t.frames = [blank, unreadable_bar()] + [blank] * 7
    observe = redroid.observe
    stuck = redroid_run.Progress.stuck
    flags = []

    def sample(args, temp):
        result = observe(args, temp)
        if not replay.saves:
            listing, _, count, _, suspect = result
            assert listing["media_open"] and count == 0 and suspect
        return result

    def check(progress, result):
        flags.append(progress.pictures)
        return stuck(progress, result)

    monkeypatch.setattr(redroid, "observe", sample)
    monkeypatch.setattr(redroid_run.Progress, "stuck", check)
    return flags


@pytest.mark.parametrize("state", ["hole", "long"])
def test_run_suspect_bar(replay, capsys, monkeypatch, suspect_bar, state):
    t = replay.t
    t.scores[stamp(t.picture(1), OPENED + 100)] = 0.1
    source = None

    def sleep(seconds):
        nonlocal source
        if seconds == 15 and len(replay.saves) == 1:
            # The first attempt ran from 30s to 38s. The video appears mid-wait.
            t.sleep(7)
            seconds -= 7
            assert t.now - replay.scans[0] == 35 and not logs()
            if state == "hole":
                t.add()
                t.hole = len(clip()) - 2
            else:
                data = clip(bytes(500)).replace(
                    struct.pack(">I", 12500), struct.pack(">I", 2_460_000)
                )
                source = t.add(data=data[:100])
        elif seconds == 15 and source and len(replay.saves) < 5:
            os.truncate(source, source.stat().st_size + 1)
        t.sleep(seconds)

    def finish(action):
        if replay.page == PLAYER and replay.inputs.count(BACK):
            t.hole = None

    monkeypatch.setattr(redroid.time, "sleep", sleep)
    replay.on_input = finish
    report = batch(replay, capsys)
    [row] = rows()
    assert report["bottom"] and report["seen"] == 1
    assert row["attempts"] == replay.inputs.count(BACK) == (2 if state == "hole" else 1)
    assert replay.saves[0] == (4, None, "no_match")
    start = replay.scans[0] - 10
    assert replay.save_times[:3] == [(start + s, start + s + 8) for s in (30, 53, 76)]
    assert suspect_bar and not any(suspect_bar)
    assert not list(Path("process").glob("*"))
    if state == "hole":
        assert replay.saves[1:] == [(3, "video", "hole")] * 2 + [(0, "video", None)]
        assert report["saved"] == len(logs()) == 1
        [video] = Path("download").glob("*.mp4")
        assert video.read_bytes() == clip() and row["kind"] == "video"
    else:
        assert replay.saves[1:] == [(3, "video", "size")] * 2
        assert report["skipped"] == 1 and not logs()
        assert (row["kind"], row["reason"], row["duration_s"]) == ("video", "possible_long", 2460)
        assert not list(Path("download").glob("*"))


@pytest.mark.parametrize("prior_only", [False, True])
def test_run_suspect_bar_with_original(replay, capsys, suspect_bar, prior_only):
    t = replay.t
    original = stamp(t.picture(1), OPENED + 100)
    if prior_only:
        t.frames *= 2
        t.scores[original] = [0.95] * 9 + [0.1] * 90
    else:
        t.frames *= 6
        t.scores[original] = 0.95
        t.add()
        t.scores[clip()] = 0.75
    report = batch(replay, capsys)
    assert report["failed"] == 1 and not logs()
    assert not list(Path("process").glob("*")) and not list(Path("download").glob("*"))
    assert suspect_bar and all(suspect_bar) and rows()[0]["attempts"] == 1
    assert replay.saves[0] == (4, "pictures", "order_unconfirmed")
    if prior_only:
        assert replay.saves[1] == (4, None, "no_match")
    else:
        assert report["reasons"] == {"order_unconfirmed": 1}


def preload_video(replay, preload):
    t = replay.t
    if preload == "hole":
        t.add()
        t.hole = len(clip()) - 2
    else:
        data = clip(bytes(500)).replace(struct.pack(">I", 12500), struct.pack(">I", 2_460_000))
        source = t.add(data=data[:100])

        def grow(command):
            if command == "limactl" and 1 <= len(replay.saves) <= 2:
                os.truncate(source, source.stat().st_size + 1)

        replay.before = grow


@pytest.mark.parametrize(
    "state,check",
    [(state, check) for state in ("hole", "long") for check in ("observe", "before", "after")]
    + [("pictures", "observe")],
)
@pytest.mark.parametrize("top", [1584, 1610, 1618])
def test_run_player_bar(replay, capsys, state, check, top):
    preload_video(replay, "long" if state == "long" else "hole")
    strip = bar(4, 1) if state == "pictures" else unreadable_bar()
    # Arrival, three observations and two extra icon checks before the first save.
    index, scans, saves = {"observe": (6, 2, 0), "before": (7, 3, 0), "after": (8, 5, 1)}[check]
    screen = replay.screen
    shown = []

    def frame():
        pixels = screen()
        if replay.page == PLAYER and replay.reads[PLAYER] == index:
            shown.append((len(replay.scans), len(replay.saves)))
            return pixels[: top * 1168] + strip + pixels[(top + 25) * 1168 :]
        return pixels

    def finish(action):
        if replay.page == PLAYER and BACK in replay.inputs:
            replay.t.hole = None

    replay.screen = frame
    replay.on_input = finish
    report = batch(replay, capsys)
    assert shown == [(scans, saves)]
    [row] = rows()
    assert report["bottom"] and report["seen"] == 1
    assert not list(Path("process").glob("*"))
    assert row["attempts"] == row["night_count"] == (2 if state == "hole" else 1)
    if state == "hole":
        assert replay.saves == [(3, "video", "hole")] * 2 + [(0, "video", None)]
        assert report["saved"] == len(logs()) == 1
        [video] = Path("download").glob("*.mp4")
        assert video.read_bytes() == clip()
        return
    assert not logs() and not list(Path("download").glob("*"))
    if state == "long":
        assert (row["status"], row["kind"], row["reason"]) == ("skipped", "video", "possible_long")
        assert row["duration_s"] == 2460
    else:
        assert report["failed"] == 1 and row["reason"] == "hole"


@pytest.mark.parametrize("preload", ["hole", "long"])
@pytest.mark.parametrize("broken", [True, False], ids=["unsupported", "readable"])
def test_run_bad_page_with_preload(replay, capsys, preload, broken):
    t = replay.t
    pages = [t.picture(i) for i in (1, 2, 3)]
    picture_scores(t, (1, 2, 3) * 40)
    if broken:
        pages[2].write_bytes(b"RIFF")
    for page in pages:
        stamp(page, OPENED + 100)
    preload_video(replay, preload)
    report = batch(replay, capsys)
    assert report["bottom"] and report["failed"] == 1 and not logs()
    assert report["reasons"] == {"order_unconfirmed": 1}
    assert set(replay.saves) == {(4, "pictures", "order_unconfirmed")}
    [row] = rows()
    assert row["status"] == "failed" and row["kind"] == "pictures"
    assert row["reason"] == "order_unconfirmed"
    assert row["attempts"] == row["night_count"] == replay.inputs.count(BACK) == 1
    assert all(page.read_bytes() in t.compared for page in pages[:2])
    assert not list(Path("process").glob("*")) and not list(Path("download").glob("*"))


@pytest.mark.parametrize("failure", ["timeout", "timeout-then-png"])
def test_run_picture_timeout_without_video_match(replay, capsys, failure):
    replay.t.add()
    replay.t.scores[clip()] = 0.1
    if failure == "timeout-then-png":
        stamp(replay.t.picture(2), OPENED + 100)
    broken_picture(replay.t, failure, recent=True)
    assert batch(replay, capsys, code=1)["stop"] == "tool_error"
    assert replay.inputs == ROUTE + ["tap 295 552"] and not logs()


@pytest.mark.parametrize(
    "mode", ["hole", "size", "missing_pages", "unsupported", "no_active_media"]
)
def test_run_card_failures(replay, capsys, mode):
    if mode == "hole":
        replay.t.add()
        replay.t.hole = len(clip()) - 2
    elif mode == "size":
        replay.t.add(data=clip()[:-1])
    elif mode == "missing_pages":
        picture_post(replay.t, times=(1, 2))
        replay.t.scores.clear()
        picture_scores(replay.t, (2, 3, 1) + (1,) * 60)
    elif mode == "unsupported":
        replay.t.picture(1).write_bytes(b"unknown")
    report = batch(replay, capsys)
    assert report["failed"] == 1 and report["bottom"] and not logs()
    assert replay.events.count("stamp") == (2 if mode == "hole" else 1)
    assert rows()[0]["reason"] == mode
    if mode == "hole":
        assert rows()[0]["night_count"] == rows()[0]["attempts"] == 2


@pytest.mark.parametrize(
    "message,reason",
    [
        ("Private video", "private"),
        ("Expired", "expired"),
        ("Removed", "removed"),
        ("This video has been deleted", "removed"),
    ],
)
def test_run_card_notice(replay, capsys, message, reason):
    replay.notice = message
    stamp(replay.t.picture(1), OPENED + 3)
    replay.t.links = [OTHER_LINK]
    assert batch(replay, capsys)["skipped"] == 1
    assert replay.saves == [(5, None, "no_active_media")] and not replay.t.transfers
    assert (rows()[0]["status"], rows()[0]["reason"]) == ("skipped", reason)
    assert replay.inputs == ROUTE + ["tap 295 552", BACK] + [SWIPE] * 3
    before = openings_path().read_bytes()
    assert json.loads(before)["libraries"] == {library_key(): 1}
    replay.page = CHAT
    replay.inputs.clear()
    assert batch(replay, capsys)["skipped"] == 1
    assert replay.inputs == ROUTE + [SWIPE] * 3
    assert openings_path().read_bytes() == before and rows()[0]["night_count"] == 1


@pytest.mark.parametrize("disappears", [True, False])
def test_run_notice_disappears(replay, capsys, disappears):
    replay.notice = "Expired"

    def resume(command):
        if disappears and replay.saves and not replay.t.links:
            replay.notice = ""
            replay.t.add()

    replay.before = resume
    report = batch(replay, capsys)
    assert replay.saves[0] == (5, None, "no_active_media")
    [row] = rows()
    if disappears:
        assert report["saved"] == 1 and not report["skipped"]
        assert replay.saves[1:] == [(0, "video", None)]
        assert row["status"] == "saved" and len(logs()) == 1
    else:
        assert report["skipped"] == 1 and row["reason"] == "expired"
        assert len(replay.saves) == 1 and not logs()


def growth_replay(replay, monkeypatch, amounts, other=(), *, reverse=False, seconds=2460):
    """Advance only on outer observations. A miss costs no time unless using the real save."""
    observed, returned = [], []
    t = replay.t
    current = {}

    def scan(args):
        i = len(observed)
        observed.append(t.now)
        current.update(
            identity="long",
            have=amounts[min(i, len(amounts) - 1)],
            need=40_000_000,
            duration_s=seconds,
            reason="size",
        )
        videos = [current.copy()]
        if other and (size := other[min(i, len(other) - 1)]) is not None:
            videos.append(
                dict(identity="short", have=size, need=3_000_000, duration_s=60, reason="size")
            )
        return {"videos": videos[::-1] if reverse else videos}

    def miss(args, temp):
        if other and other[-1] is not None and other[-1] < 3_000_000:
            raise redroid.Stop("multiple_candidates", "video")
        raise redroid.Stop(
            "size", "video", have=current["have"], need=40_000_000, duration_s=seconds
        )

    def record(action):
        if action == BACK:
            returned.append(t.now)

    replay.on_input = record
    monkeypatch.setattr(redroid, "scan", scan)
    monkeypatch.setattr(redroid, "_save", miss)
    return observed, returned


@pytest.mark.parametrize(
    "amounts,other,decision",
    [
        ([170_000, 340_000, 510_000], [], 30),
        ([170_000, 170_000, 510_000], [], 30),
        ([170_000, 340_000, 340_000], [], 30),
        ([170_000, 170_000, 170_000, 510_000], [], 45),
        ([170_000, 340_000, 340_000, 595_000], [100_000, None], 45),
        ([4_800_000, 4_970_000, 5_140_000], [100_000], 30),
    ],
)
def test_run_slow_long(replay, monkeypatch, capsys, amounts, other, decision):
    replay.moving = bool(other)
    observed, returned = growth_replay(replay, monkeypatch, amounts, other)
    report = batch(replay, capsys)
    start = observed[0] - 10
    assert [s - start for s in observed] == [10, 20, 30, 45][: len(amounts)]
    assert returned == [start + decision]
    assert replay.saves == ([(3, "video", "size")] if decision == 45 else [])
    assert report["skipped"] == 1 and report["failed"] == 0
    assert report["reasons"] == {"possible_long": 1}
    [row] = rows()
    assert (row["status"], row["reason"], row["duration_s"]) == ("skipped", "possible_long", 2460)
    assert not logs() and not list(Path("download").glob("*"))


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("both", [True, False])
def test_run_ambiguous_growth(replay, monkeypatch, capsys, reverse, both):
    replay.moving = True
    amounts = [4_000_000, 5_000_000, 6_000_000] if both else [170_000, 340_000, 510_000]
    other = [100_000, 200_000, 300_000] if both else [100_000]
    observed, returned = growth_replay(replay, monkeypatch, amounts, other, reverse=reverse)
    report = batch(replay, capsys)
    assert returned == [observed[2] + 90]
    assert report["failed"] == 1 and report["reasons"] == {"multiple_candidates": 1}
    assert replay.saves == [(4, "video", "multiple_candidates")] * 6 and not logs()


@pytest.mark.parametrize("noise", [False, True], ids=["still", "noise"])
@pytest.mark.parametrize(
    "amounts",
    [
        [170_000, 340_000, 510_000],
        [170_000, 170_000, 510_000],
        [6_000_000, 6_170_000, 6_340_000, 6_595_000, 6_850_000],
    ],
)
@pytest.mark.parametrize("reason", ["multiple_candidates", "size", "hole"])
def test_run_static_short_match(replay, monkeypatch, capsys, amounts, reason, noise):
    t = replay.t
    complete = reason != "multiple_candidates"
    short = clip(bytes(3_000_000 - len(clip(b"")))).replace(
        struct.pack(">I", 12500), struct.pack(">I", 60_000)
    )
    source = t.add("short", short if complete else short[:100_000])
    t.tools.rules[0] = ("-show_streams", PROBE_OUTPUT.replace("7.476009", "60"))
    t.times = list(range(64))
    t.scores[short] = [0.1] * 18 + [0.9] * 9
    scan = redroid.scan
    outer, inner = [], []
    saving = False
    save = redroid._save
    screen = replay.screen

    def noisy_frame():
        data = bytearray(screen())
        if replay.page == PLAYER:
            for y in range(600, 1200):
                delta = 2 if (y + len(outer)) % 2 else -2
                paint(data, (292, y, 584, 1, replay.background + delta))
        return bytes(data)

    def listing(args):
        if saving:
            inner.append(t.now)
        else:
            outer.append(t.now)
            if len(outer) == 5 and not complete:
                source.write_bytes(short)
        data = scan(args)
        data["videos"].append(
            dict(
                identity="long",
                have=amounts[min(len(outer), len(amounts)) - 1],
                need=40_000_000,
                duration_s=2460,
                reason="hole" if reason == "hole" else "size",
            )
        )
        return data

    def compare(args, temp):
        nonlocal saving
        saving = True
        try:
            return save(args, temp)
        finally:
            saving = False

    monkeypatch.setattr(redroid, "scan", listing)
    monkeypatch.setattr(redroid, "_save", compare)
    if noise:
        replay.screen = noisy_frame
    report = batch(replay, capsys)
    assert report["saved"] == 1 and report["skipped"] == report["failed"] == 0
    assert [s - outer[0] for s in outer] == [0, 10, 20, 43, 66]
    assert inner == [s for pair in replay.save_times for s in pair]
    assert [r for _, _, r in replay.saves] == [reason, reason, None]
    [row] = rows()
    [record] = logs()
    assert row["duration_s"] == record["duration_s"] == 60
    assert next(Path("download").glob("*.mp4")).read_bytes() == short


@pytest.mark.parametrize(
    "contrast,positions,moving",
    [
        (7, (454, 484, 514), False),
        (8, (454, 484, 514), True),
        pytest.param(8, (454, 514, 454), True, id="middle-only"),
    ],
)
def test_run_growth_small_motion(replay, contrast, positions, moving):
    replay.page = PLAYER
    progress = redroid_run.Progress()
    screen = SimpleNamespace()
    tablet = SimpleNamespace(args=None, player=lambda: (screen, None, False))
    with patch.object(redroid, "scan", return_value=None):
        for x in positions:
            screen.gray = bytearray(replay.screen())
            paint(screen.gray, (x, 710, 60, 60, replay.background + contrast))
            progress.observe(tablet)
    assert progress.moving() is moving


@pytest.mark.parametrize("middle,budget", [(340_000, 300), (510_000, 2 * 1799 + 60)])
def test_run_single_budget(replay, monkeypatch, capsys, middle, budget):
    progress = redroid_run.Progress()
    monkeypatch.setattr(redroid_run, "Progress", lambda: progress)
    growth_replay(replay, monkeypatch, [170_000, 340_000, middle, 680_000], seconds=1799)
    assert batch(replay, capsys)["reasons"] == {"size": 1}
    assert progress.budget == budget


@pytest.mark.parametrize("case", ["idle", "unknown", "limit", "identity", "need", "bar", "back"])
def test_run_single_growth_guards(replay, monkeypatch, capsys, case):
    amounts = [170_000, 340_000, 510_000]
    if case == "idle":
        amounts = [170_000]
    if case == "back":
        amounts = [170_000, 340_000, 300_000]
    if case == "bar":
        replay.t.frames = [bar(3, 1)] * 2
    observed, returned = growth_replay(replay, monkeypatch, amounts)
    scan = redroid.scan

    def change(args):
        data = scan(args)
        video = data["videos"][0]
        if case == "unknown":
            video["duration_s"] = None
        if case == "limit":
            video["duration_s"] = 1800
        if case == "identity":
            video["identity"] = str(len(observed))
        if case == "need":
            video["need"] += len(observed)
        return data

    monkeypatch.setattr(redroid, "scan", change)
    report = batch(replay, capsys)
    assert report["failed"] == 1 and report["reasons"] == {"size": 1}
    assert replay.save_times[0][0] == observed[0] + 20 and not logs()
    if case == "idle":
        assert returned == [observed[0] + 90]
        replay.page = CHAT
        assert batch(replay, capsys)["failed"] == 1
        [row] = rows()
        assert row["reason"] == "size" and row["attempts"] == 2


def test_run_possible_long_failure_streak(replay, capsys, monkeypatch):
    replay.pages = six_cards()
    growth_replay(replay, monkeypatch, [170_000, 170_000, 510_000])
    scan = redroid.scan

    def third(args):
        if replay.events.count("stamp") == 3:
            return scan(args)
        return None

    def miss(args, temp):
        raise redroid.Stop("no_active_media")

    monkeypatch.setattr(redroid, "scan", third)
    monkeypatch.setattr(redroid, "_save", miss)
    report = batch(replay, capsys, code=1)
    assert report["stop"] == "failures" and report["failed"] == 5
    assert report["seen"] == 6 and report["skipped"] == 1
    assert rows()[2]["reason"] == "possible_long" and replay.inputs.count(BACK) == 5


@pytest.mark.parametrize(
    "case,cost,expected,link",
    [
        ("normal", 0, [11, 21, 31], "copied"),
        ("timeout", 0, [11, 44, 45], "denied"),
        ("stuck", 0.35, [12.75, 40.05, 42.8], "stale"),
        ("slow", 0.65, [14.25, 36.75, 41], "copied"),
        ("boundary", 0, [11, 21, 46], "copied"),
        ("expired", 0, [11, 21, 46.01], "copied"),
        ("plateau", 0, [11, 21, 31], "copied"),
    ],
)
def test_run_share_growth_window(replay, monkeypatch, capsys, case, cost, expected, link):
    replay.moving, replay.icon, replay.problem = True, "share", case
    if case == "timeout":
        replay.clips[-1] = "timeout"
    amounts = [4_000_000, 6_000_000 if case == "plateau" else 5_000_000, 6_000_000]
    observed, returned = growth_replay(replay, monkeypatch, amounts, [100_000])
    scan = redroid.scan
    t = replay.t
    start = None

    def delay(command):
        nonlocal start
        if replay.page == PLAYER:
            if start is None:
                # Post-tap checks and the initial player read precede playback.
                start = t.now + 5 * cost
            t.sleep(cost)

    def timed(args):
        t.sleep(1)
        if len(observed) == 2:
            t.sleep({"boundary": 15, "expired": 15.01}.get(case, 0))
        return scan(args)

    monkeypatch.setattr(redroid, "scan", timed)
    replay.before = delay
    report = batch(replay, capsys)
    assert [s - start for s in observed[:3]] == pytest.approx(expected)
    actions = [SHARE, COPY, BACK] if case == "stuck" else [SHARE, COPY]
    assert replay.inputs == ROUTE + ["tap 295 552", *actions, BACK] + [SWIPE] * 3
    assert report["links"] == {link: 1} and len(replay.clip_reads) == 2
    assert not logs() and returned[-1] >= replay.copy_times[0] + 10
    if case in ("expired", "plateau"):
        assert report["reasons"] == {"multiple_candidates": 1} and report["failed"] == 1
        assert replay.save_times[0][0] == observed[2]
    else:
        assert report["reasons"] == {"possible_long": 1} and report["skipped"] == 1
        assert report["failed"] == 0 and not replay.saves and len(observed) == 3
        assert returned[-1] == pytest.approx(observed[2] + 14 * cost)


@pytest.mark.parametrize("both", [False, True])
def test_run_two_partials_growing(replay, capsys, monkeypatch, both):
    t = replay.t
    replay.moving = True
    header = clip(b"")[:-8] + struct.pack(">I4s", 40_000_000, b"mdat")
    long = t.add(data=header.replace(struct.pack(">I", 12500), struct.pack(">I", 2_460_000)))
    other = t.add("second", header)
    returned = []

    def grow(command):
        if command == "limactl" and replay.page == PLAYER and len(replay.scans) < 4:
            n = len(replay.scans)
            os.truncate(long, (3 + n) * 1_000_000)
            os.truncate(other, (1 + n if both else 1) * 1_000_000)
        if command == "input " + BACK:
            returned.append(t.now)

    def ambiguous(args, temp):
        raise redroid.Stop("multiple_candidates", "video")

    replay.before = grow
    monkeypatch.setattr(redroid, "_save", ambiguous)
    report = batch(replay, capsys)
    start = replay.scans[0] - 10
    assert [s - start for s in replay.scans[:4]] == [10, 20, 30, 45]
    assert replay.save_times[0] == (start + 30, start + 30)
    assert replay.saves == [(4, "video", "multiple_candidates")] * len(replay.saves)
    assert not logs() and not list(Path("download").glob("*"))
    if both:
        assert returned[0] > start + 45 and report["reasons"] == {"multiple_candidates": 1}
    else:
        assert returned == [start + 45] and len(replay.saves) == 1
        assert report["skipped"] == 1 and report["reasons"] == {"possible_long": 1}
        [row] = rows()
        assert row["kind"] == "video" and row["duration_s"] == 2460


def test_run_notice_before_publish(replay, capsys, monkeypatch):
    replay.t.add()
    check = redroid_run.Tablet.before_publish
    calls = []

    def notice(tablet):
        calls.append(replay.t.now)
        replay.notice = "Expired" if len(calls) == 1 else ""
        try:
            check(tablet)
        finally:
            replay.notice = ""

    monkeypatch.setattr(redroid_run.Tablet, "before_publish", notice)
    code = main(RUN)
    report = json.loads(capsys.readouterr().out)
    assert report["stop"] == "unexpected_page"
    assert code == 1 and report["failed"] == len(calls) == 1
    assert replay.inputs == ROUTE + ["tap 295 552"]
    assert not logs() and not list(Path("download").glob("*"))


def test_run_expiry_before_rename(replay, capsys, monkeypatch):
    for page in picture_post(replay.t):
        stamp(page, OPENED + 100)
    build = redroid.build_bundle
    end = datetime.fromisoformat(RUN[-1]).timestamp()

    def expire(selected, path, row):
        staged = build(selected, path, row)
        assert not path.exists() and not logs()
        assert [p.read_bytes() for p in sorted(staged.glob("*.png"))] == [
            PNG + bytes([i]) for i in (1, 2, 3)
        ]
        assert (staged / "text.txt").is_file()
        replay.t.sleep(end - replay.epoch - replay.t.now)
        return staged

    monkeypatch.setattr(redroid, "build_bundle", expire)
    report = batch(replay, capsys)
    assert report["stop"] == "until" and replay.epoch + replay.t.now == end
    assert not list(Path("process").iterdir()) and not logs()
    assert report["failed"] == 1 and replay.inputs == ROUTE + ["tap 295 552"]


@pytest.mark.parametrize("case", ["mac", "vm", "battery", "awake", "overlay", "unknown"])
def test_run_stop(replay, capsys, case):
    replay.problem = case
    if case == "mac":
        replay.free -= 1
    if case == "vm":
        replay.vm_free -= 1
    if case == "battery":
        replay.battery = "Battery Power", 19
    if case == "unknown":
        replay.page = LIST
    report = batch(replay, capsys, code=1)
    assert not report["bottom"]
    if case == "overlay":
        assert report["stop"] == "unexpected_page" and replay.reads[PLAYER] == 12
        assert not replay.saves and not logs()
    assert replay.inputs == (ROUTE + ["tap 295 552"] if case == "overlay" else [])


@pytest.mark.parametrize("lines", [0, 2])
def test_run_space_unknown(replay, capsys, lines):
    replay.df_lines = lines
    assert batch(replay, capsys, code=1)["stop"] == "space_unknown"
    assert not replay.inputs


@pytest.mark.parametrize("shade,shift", [(255, 0), (0, 18), (128, 85)])
def test_run_player(replay, capsys, shade, shift):
    replay.background = shade
    replay.icon_shift = shift
    replay.t.add()
    assert batch(replay, capsys, "--count", "1")["saved"] == 1
    assert replay.inputs == ROUTE + ["tap 295 552", BACK]


def test_run_limits(replay, capsys):
    replay.battery = "Battery Power", 20
    replay.t.add()
    assert batch(replay, capsys, "--count", "1")["stop"] == "count"
    assert replay.inputs == ROUTE + ["tap 295 552", BACK]
    assert redroid_run.local_time().hour == 23
    assert json.loads(openings_path().read_bytes())["libraries"] == {library_key(): 1}
    replay.t.sleep(120)
    assert redroid_run.local_time().hour == 0
    replay.inputs.clear()
    replay.page = CHAT
    assert batch(replay, capsys, "--count", "1")["stop"] == "count"
    assert not replay.inputs


def openings_path():
    return Path(os.environ["XDG_CONFIG_HOME"]) / "wx-dlh/redroid/openings.json"


def library_key():
    return hashlib.sha256(os.fsencode(BOOK.parent.resolve())).hexdigest()


def seed_openings(libraries, elsewhere=0, night="2029-01-01"):
    path = openings_path()
    path.parent.mkdir(mode=0o700, parents=True)
    path.write_text(json.dumps(dict(night=night, libraries=libraries, elsewhere=elsewhere)))
    path.chmod(0o600)
    return path


def switch_library(replay, directory, monkeypatch):
    directory.mkdir(exist_ok=True)
    output_dirs(directory, monkeypatch)
    replay.page, replay.index = CHAT, 0
    replay.inputs.clear()
    replay.events.clear()


def test_openings_across_libraries(replay, capsys, tmp_path, monkeypatch):
    replay.t.add()
    replay.pages = [gallery([(12, 270, 700, 60), (590, 270, 700, 90)])]
    monkeypatch.setenv("WX_DLH_CAPTURE_DIR", "capture")
    first = library_key()
    assert batch(replay, capsys, "--count", "3")["bottom"]
    assert replay.inputs == ROUTE + ["tap 295 552", BACK, "tap 873 552", BACK] + [SWIPE] * 3
    assert [row["night_count"] for row in rows()] == [1, 1]

    switch_library(replay, tmp_path / "second", monkeypatch)
    second = library_key()
    assert batch(replay, capsys, "--count", "3")["stop"] == "count"
    assert replay.inputs == ROUTE + ["tap 295 552", BACK]
    assert [row["night_count"] for row in rows()] == [1]

    switch_library(replay, tmp_path, monkeypatch)
    assert batch(replay, capsys, "--count", "3")["stop"] == "count"
    assert not replay.inputs
    path = openings_path()
    assert json.loads(path.read_bytes()) == {
        "night": "2029-01-01",
        "libraries": {first: 2, second: 1},
        "elsewhere": 0,
    }
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600 and path.stat().st_nlink == 1


def test_openings_locks(replay, capsys, tmp_path, monkeypatch):
    replay.t.add()
    path = openings_path()
    second = tmp_path / "second"
    second.mkdir()

    def compete(action):
        if action != "tap 295 552":
            return
        before = path.read_bytes()
        with monkeypatch.context() as m:
            output_dirs(second, m)
            assert main([*RUN, "--opened-elsewhere", "160"]) == 1
            assert json.loads(capsys.readouterr().out)["stop"] == "busy"
            assert not BOOK.parent.exists()  # Shared lock comes first.
        assert path.read_bytes() == before and invoke(capsys, 1)["reason"] == "busy"

    replay.on_input = compete
    assert batch(replay, capsys)["saved"] == 1
    assert replay.inputs == ROUTE + ["tap 295 552", BACK] + [SWIPE] * 3
    before = path.read_bytes()
    switch_library(replay, second, monkeypatch)
    with redroid.writer(BOOK.parent):
        assert batch(replay, capsys, "--opened-elsewhere", "160", code=1)["stop"] == "busy"
    assert not replay.inputs and path.read_bytes() == before
    assert batch(replay, capsys, "--count", "1")["stop"] == "count"
    assert not replay.inputs and path.read_bytes() == before


@pytest.mark.parametrize("damaged", [False, True])
def test_openings_single_save(tablet, capsys, damaged):
    tablet.add()
    path = openings_path()
    if damaged:
        seed_openings({}).write_bytes(b"{secret")
    result = invoke(capsys)
    assert result["status"] == "saved" and Path(result["path"]).read_bytes() == clip()
    if damaged:
        assert path.read_bytes() == b"{secret"
    else:
        assert not path.exists()


def test_openings_cumulative(replay, capsys, tmp_path, monkeypatch):
    replay.t.add()
    replay.pages = [gallery([(12, 270, 700, 60), (590, 270, 700, 90)])]
    first = library_key()
    assert batch(replay, capsys, "--count", "2")["stop"] == "count"
    replay.inputs.clear()
    for value, expected in [(3, 3), (3, 3), (1, 3), (4, 4), (0, 4), (None, 4)]:
        options = [] if value is None else ["--opened-elsewhere", str(value)]
        assert batch(replay, capsys, "--count", "5", *options)["stop"] == "count"
        state = json.loads(openings_path().read_bytes())
        assert state["elsewhere"] == expected and state["libraries"] == {first: 2}
        assert not replay.inputs
    switch_library(replay, tmp_path / "second", monkeypatch)
    assert batch(replay, capsys, "--count", "7")["stop"] == "count"
    assert replay.inputs == ROUTE + ["tap 295 552", BACK]
    assert json.loads(openings_path().read_bytes())["libraries"] == {first: 2, library_key(): 1}


def test_openings_no_taps(replay, capsys, tmp_path, monkeypatch):
    assert batch(replay, capsys, "--opened-elsewhere", "160")["stop"] == "count"
    before = openings_path().read_bytes()
    assert json.loads(before) == dict(night="2029-01-01", libraries={}, elsewhere=160)
    assert not replay.inputs and not BOOK.exists()
    switch_library(replay, tmp_path / "second", monkeypatch)
    assert batch(replay, capsys)["stop"] == "count"
    assert main([*RUN[:-1], "2000-02-02T10:00:00Z", "--opened-elsewhere", "200"]) == 0
    assert json.loads(capsys.readouterr().out)["stop"] == "until"
    assert not replay.inputs and openings_path().read_bytes() == before


@pytest.mark.parametrize("failure", ["awake", "environment"])
def test_openings_before_setup(replay, capsys, monkeypatch, failure):
    with monkeypatch.context() as m:
        if failure == "awake":
            replay.problem = "awake"
        else:
            m.setattr(redroid_run.Tablet, "setup", lambda self: redroid_run.require(False, failure))
        report = batch(replay, capsys, "--opened-elsewhere", "2", code=1)
    assert report["stop"] == ("tool_error" if failure == "awake" else failure)
    assert json.loads(openings_path().read_bytes())["elsewhere"] == 2
    replay.problem = ""
    assert batch(replay, capsys, "--count", "2")["stop"] == "count"
    assert not replay.inputs


@pytest.mark.parametrize("xdg", [None, ""])
def test_openings_default_config(replay, capsys, tmp_path, monkeypatch, xdg):
    monkeypatch.setenv("HOME", str(tmp_path))
    if xdg is None:
        monkeypatch.delenv("XDG_CONFIG_HOME")
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", xdg)
    Path(".env").write_text(f"XDG_CONFIG_HOME={tmp_path / 'other'}\n")
    assert batch(replay, capsys, "--opened-elsewhere", "160")["stop"] == "count"
    path = tmp_path / ".config/wx-dlh/redroid/openings.json"
    assert json.loads(path.read_bytes())["elsewhere"] == 160
    assert not (tmp_path / "other").exists() and not replay.inputs


def test_openings_raise_limit(replay, capsys):
    replay.t.add()
    replay.pages = six_cards()
    for limit, extra in [(2, 2), (5, 3)]:
        replay.page, replay.index = CHAT, 0
        replay.inputs.clear()
        assert batch(replay, capsys, "--count", str(limit))["stop"] == "count"
        assert replay.inputs.count(BACK) == extra
        assert sum(row["night_count"] for row in rows()) == limit
        assert json.loads(openings_path().read_bytes())["libraries"] == {library_key(): limit}


@pytest.mark.parametrize("restart", [True, False])
def test_openings_noon(replay, capsys, restart):
    replay.t.add()
    replay.epoch = datetime(2029, 1, 2, 11, 59).timestamp()
    path = seed_openings({library_key(): 2, "b" * 64: 1})
    if restart:
        assert batch(replay, capsys, "--opened-elsewhere", "2", "--count", "5")["stop"] == "count"
        assert not replay.inputs and json.loads(path.read_bytes())["elsewhere"] == 2
        replay.t.sleep(60)
        options = []
    else:
        options = ["--opened-elsewhere", "2"]

        def advance(action):
            if action == ROUTE[-1]:
                assert json.loads(path.read_bytes())["elsewhere"] == 2
                replay.epoch = datetime(2029, 1, 2, 12).timestamp() - replay.t.now

        replay.on_input = advance
    assert batch(replay, capsys, *options)["saved"] == 1
    assert replay.inputs == ROUTE + ["tap 295 552", BACK] + [SWIPE] * 3
    assert json.loads(path.read_bytes()) == dict(
        night="2029-01-02", libraries={library_key(): 1}, elsewhere=0
    )
    assert rows()[0]["night"] == "2029-01-02" and rows()[0]["night_count"] == 1


@pytest.mark.parametrize("opened", [0, 1])
def test_openings_clock_rollback(replay, capsys, monkeypatch, opened):
    replay.t.add()
    replay.pages = [gallery([(12, 270, 700, 60), (590, 270, 700, 90)])]
    replay.epoch = datetime(2029, 1, 2, 11, 59).timestamp()
    path = seed_openings({"b" * 64: 50}, elsewhere=100)
    before = None
    reserve = redroid_run.Journal.reserve

    def advance(action):
        if action == ROUTE[-1]:
            replay.epoch += 60

    def rewind(book, row, limit):
        nonlocal before
        if replay.inputs.count(BACK) == opened:
            assert book.openings.window == "2029-01-02"
            before = path.read_bytes()
            replay.epoch -= 3600
        reserve(book, row, limit)

    replay.on_input = advance
    monkeypatch.setattr(redroid_run.Journal, "reserve", rewind)
    assert batch(replay, capsys, "--count", "153", code=1)["stop"] == "conflict"
    assert replay.inputs == ROUTE + ["tap 295 552", BACK] * opened
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "after,noon", [("shared", False), ("journal", False), ("neither", False), ("journal", True)]
)
def test_openings_write_order(replay, capsys, monkeypatch, after, noon):
    replay.t.add()
    if noon:
        replay.epoch = datetime(2029, 1, 2, 11, 59).timestamp()
    path = openings_path()
    replace_file = os.replace
    events = []

    def record(src, dest):
        replace_file(src, dest)
        if dest == path:
            assert json.loads(path.read_bytes())["libraries"] == {library_key(): 1}
            events.append("shared")
            if noon:
                replay.epoch += 60
        elif dest == BOOK.absolute() and rows()[0]["status"] == "opening":
            events.append("journal")
        else:
            return
        if events[-1] == after:
            raise KeyboardInterrupt

    def tapped(action):
        if action == "tap 295 552":
            events.append("tap")

    replay.on_input = tapped
    monkeypatch.setattr(os, "replace", record)
    interrupted = after != "neither"
    report = batch(replay, capsys, "--count", "1", code=int(interrupted))
    assert report["stop"] == ("interrupted" if interrupted else "count")
    length = {"shared": 1, "journal": 2, "neither": 3}[after]
    assert events == ["shared", "journal", "tap"][:length]
    assert replay.inputs == ROUTE + ([] if interrupted else ["tap 295 552", BACK])
    if after == "shared":
        assert not BOOK.exists()
    else:
        assert rows()[0]["night_count"] == 1
        assert rows()[0]["night"] == json.loads(path.read_bytes())["night"] == "2029-01-01"
    if noon:
        assert redroid_run.night() == "2029-01-02"
        return
    replay.page = CHAT
    replay.inputs.clear()
    assert batch(replay, capsys, "--count", "1")["stop"] == "count"
    assert not replay.inputs and json.loads(path.read_bytes())["libraries"] == {library_key(): 1}


def legacy_journal(*counts):
    BOOK.parent.mkdir(mode=0o700)
    row = dict(
        conversation="a" * 64,
        text="b" * 64,
        cover=[50] * 128,
        card_date="2024-02-01",
        date_precision="month",
        run="0" * 32,
        night="2029-01-01",
        updated_at="2029-01-01T18:00:00+11:00",
        kind=None,
        duration_s=None,
        max_seconds=1800,
        status="failed",
        reason="timeout",
        sha256=None,
        review=None,
    )
    entries = [dict(row, occurrence=i, attempts=n, night_count=n) for i, n in enumerate(counts, 1)]
    old = dict(row, occurrence=len(entries) + 1, attempts=5, night_count=5, night="2028-12-31")
    write_history(*entries, old)
    BOOK.chmod(0o600)
    return BOOK.read_bytes()


def test_openings_legacy_first_use(replay, capsys, tmp_path, monkeypatch):
    original = legacy_journal(1, 2)
    assert not openings_path().exists()
    assert batch(replay, capsys, "--count", "3")["stop"] == "count"
    assert not replay.inputs and BOOK.read_bytes() == original
    assert json.loads(openings_path().read_bytes())["libraries"] == {library_key(): 3}
    switch_library(replay, tmp_path / "second", monkeypatch)
    assert batch(replay, capsys, "--count", "3")["stop"] == "count"
    assert not replay.inputs


@pytest.mark.parametrize("shared,expected", [(1, 3), (3, 3), (4, 4)])
def test_openings_legacy_max(replay, capsys, shared, expected):
    original = legacy_journal(1, 2)
    key = library_key()
    path = seed_openings({key: shared, "c" * 64: 1}, elsewhere=2)
    for _ in range(2):
        assert batch(replay, capsys, "--count", str(expected + 3))["stop"] == "count"
        assert not replay.inputs and BOOK.read_bytes() == original
        assert json.loads(path.read_bytes()) == dict(
            night="2029-01-01", libraries={key: expected, "c" * 64: 1}, elsewhere=2
        )


def test_openings_copied_library(replay, capsys, tmp_path, monkeypatch):
    first = library_key()
    original = legacy_journal(2)
    assert batch(replay, capsys, "--count", "2")["stop"] == "count"
    switch_library(replay, tmp_path / "copy", monkeypatch)
    BOOK.parent.mkdir(mode=0o700)
    shutil.copy(tmp_path / BOOK, BOOK)
    assert batch(replay, capsys, "--count", "4")["stop"] == "count"
    assert not replay.inputs and BOOK.read_bytes() == original
    assert json.loads(openings_path().read_bytes())["libraries"] == {first: 2, library_key(): 2}


@pytest.mark.parametrize(
    "invalid",
    [
        b"{secret",
        b"\xff",
        b"[]",
        b'{"night":"2029-01-01","libraries":{}}',
        b'{"night":"2029-01-01","libraries":{},"elsewhere":5,"elsewhere":0}',
        {"secret": 1},
        {"night": None},
        {"night": "20290101"},
        {"night": "2028-02-31"},
        {"night": "2029-01-02"},
        {"libraries": []},
        *[{"libraries": {k: 1}} for k in ("a" * 63, "A" * 64, "x" * 64, "a" * 65)],
        *[{"libraries": {"a" * 64: n}} for n in (True, 1.5, -1, "1", None)],
        *[{"elsewhere": n} for n in (False, 0.0, -1, "0", [])],
    ],
)
def test_openings_conflict(replay, capsys, invalid):
    # Even expired files must pass the entire schema before rollover.
    path = seed_openings({}, night="2028-12-31")
    if isinstance(invalid, dict):
        invalid = json.dumps(json.loads(path.read_bytes()) | invalid).encode()
    path.write_bytes(invalid)
    report = batch(replay, capsys, "--opened-elsewhere", "2", code=1)
    assert report["stop"] == "conflict" and not replay.inputs
    assert path.read_bytes() == invalid and not BOOK.exists()
    assert str(path) not in json.dumps(report)


@pytest.mark.parametrize("directory", [True, False])
@pytest.mark.parametrize("case", ["owner", "mode", "link", "dangling", "kind"])
def test_openings_unsafe_path(replay, capsys, monkeypatch, directory, case):
    path = seed_openings({}, elsewhere=3)
    original = path.read_bytes()
    target = path.parent if directory else path
    backup = target.with_name("original")
    if case == "owner":
        lstat = Path.lstat

        def wrong_owner(p):
            info = lstat(p)
            if p == target:
                return os.stat_result((*info[:4], info.st_uid + 1, *info[5:]))
            return info

        monkeypatch.setattr(Path, "lstat", wrong_owner)
    elif case == "mode":
        target.chmod(0o755 if directory else 0o644)
    else:
        target.rename(backup)
        if case == "kind":
            if directory:
                target.write_bytes(b"secret")
            else:
                target.mkdir(mode=0o700)
        else:
            link = backup if case == "link" else "missing"
            target.symlink_to(link, target_is_directory=directory)
        path = backup / path.name if directory else backup
    before = target.lstat()
    assert batch(replay, capsys, "--opened-elsewhere", "4", code=1)["stop"] == "unsafe_path"
    assert not replay.inputs and path.read_bytes() == original
    assert target.lstat() == before


def test_openings_hard_link(replay, capsys):
    path = seed_openings({})
    Path("alias").hardlink_to(path)
    before = path.read_bytes()
    assert batch(replay, capsys, "--opened-elsewhere", "2", code=1)["stop"] == "unsafe_path"
    assert not replay.inputs and path.read_bytes() == before and path.stat().st_nlink == 2


@pytest.mark.parametrize(
    "case", ["relative", "same", "inside", "resolved", "config_link", "home_link"]
)
def test_openings_location(replay, capsys, tmp_path, monkeypatch, case):
    target = None
    if case == "relative":
        monkeypatch.setenv("XDG_CONFIG_HOME", "relative")
    elif case == "same":
        monkeypatch.setenv("WX_DLH_CAPTURE_DIR", str(openings_path().parent))
    elif case in ("config_link", "home_link"):
        root = Path(os.environ["XDG_CONFIG_HOME"])
        link = root if case == "config_link" else root / "wx-dlh"
        link.parent.mkdir(exist_ok=True)
        target = tmp_path / "target"
        target.mkdir()
        link.symlink_to(target, target_is_directory=True)
    else:
        root = tmp_path / "store"
        if case == "resolved":
            root.mkdir()
            (tmp_path / "alias").symlink_to(root, target_is_directory=True)
            root = tmp_path / "alias"
        monkeypatch.setenv("WX_DLH_CAPTURE_DIR", str(root / "capture"))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "store/capture/config"))
    assert batch(replay, capsys, "--opened-elsewhere", "2", code=1)["stop"] == "unsafe_path"
    assert not replay.inputs and not openings_path().exists()
    if target is not None:
        assert not list(target.iterdir())


@pytest.mark.parametrize(
    "failure,elsewhere",
    [
        ("directory", None),
        ("write", None),
        ("fsync", None),
        ("write", "2"),
        ("fsync", "2"),
        ("replace", "2"),
    ],
)
def test_openings_startup_io(replay, capsys, monkeypatch, failure, elsewhere):
    path = seed_openings({}, elsewhere=1)
    original = path.read_bytes()
    temporary = redroid_run.NamedTemporaryFile

    def fail(*args):
        raise OSError("secret")

    def faulty_temp(**kwargs):
        assert kwargs["dir"] == path.parent
        if failure == "directory":
            raise PermissionError("secret")
        output = temporary(**kwargs)
        output.write = fail
        return output

    if failure in ("directory", "write"):
        monkeypatch.setattr(redroid_run, "NamedTemporaryFile", faulty_temp)
    else:
        monkeypatch.setattr(os, failure, fail)
    options = ["--opened-elsewhere", elsewhere] if elsewhere else []
    assert batch(replay, capsys, *options, code=1)["stop"] == "tool_error"
    assert not replay.inputs and path.read_bytes() == original
    assert list(path.parent.iterdir()) == [path] and not BOOK.exists()


@pytest.mark.parametrize("shared", [True, False])
def test_openings_reserve_io(replay, capsys, monkeypatch, shared):
    path = seed_openings({}, elsewhere=1)
    original = path.read_bytes()
    replace_file = os.replace

    def fail(src, dest):
        if dest == (path if shared else BOOK.absolute()):
            assert replay.inputs == ROUTE
            raise OSError("secret")
        replace_file(src, dest)

    monkeypatch.setattr(os, "replace", fail)
    assert batch(replay, capsys, code=1)["stop"] == "tool_error"
    assert replay.inputs == ROUTE and not list(BOOK.parent.iterdir())
    assert list(path.parent.iterdir()) == [path]
    if shared:
        assert path.read_bytes() == original
    else:
        assert json.loads(path.read_bytes())["libraries"] == {library_key(): 1}


def test_openings_expired(replay, capsys):
    path = seed_openings({"a" * 64: 160}, elsewhere=40, night="2028-12-31")
    original = path.read_bytes()
    replay.problem = "wrong"
    assert batch(replay, capsys, code=1)["stop"] == "title"
    assert not replay.inputs and path.read_bytes() == original
    replay.problem = ""
    replay.t.add()
    assert batch(replay, capsys, "--count", "1")["stop"] == "count"
    assert replay.inputs == ROUTE + ["tap 295 552", BACK]
    assert json.loads(path.read_bytes()) == dict(
        night="2029-01-01", libraries={library_key(): 1}, elsewhere=0
    )


@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError])
def test_run_awake(replay, capsys, error):
    def interrupt(command):
        if command == "screencap -p":
            raise error("secret")

    replay.before = interrupt
    assert not batch(replay, capsys, code=1)["bottom"]
    assert len(replay.children) == 1 and not replay.inputs


def test_run_gallery_and_report(replay, capsys):
    first = [(12, 270, 700, 60), (590, 270, 700, 65)]
    later = [(12, 1040, 800, 110), (590, 1040, 800, 150)]
    page = gallery(first + later, [1000])
    shifted = gallery([(x, y - 550, h, c) for x, y, h, c in first + later], [450])
    replay.pages = [page, page, page, shifted]
    replay.t.add()

    def switch(action):
        if replay.page == PLAYER and replay.inputs.count(BACK) >= 2:
            replay.t.links.clear()
            replay.notice = "Expired" if replay.inputs.count(BACK) == 2 else ""

    replay.on_input = switch
    report = batch(replay, capsys, "--min-pause", "0", "--max-pause", "0")
    assert report["bottom"] and report["seen"] == 4
    assert [report[k] for k in ("saved", "already_saved", "skipped", "failed")] == [1] * 4
    assert len(logs()) == 1 and replay.inputs.count(SWIPE) == 6
    assert [r["occurrence"] for r in rows()] == [1, 2, 1, 1]
    assert [r["card_date"] for r in rows()] == ["2024-02-01"] * 2 + ["2024-01-01"] * 2
    assert [item["card"] for item in report["items"]] == [2, 3, 4]
    assert report["reasons"]["expired"] == 1


@pytest.mark.parametrize("height,tap_y", [(540, None), (600, 502), (914, 659), (980, None)])
def test_run_pale_cover(replay, capsys, height, tap_y):
    replay.pages = [gallery([(12, 270, height, 235)])]
    if tap_y is not None:
        replay.t.add()
        assert batch(replay, capsys)["saved"] == 1
        assert replay.inputs == ROUTE + [f"tap 295 {tap_y}", BACK] + [SWIPE] * 3
    else:
        report = batch(replay, capsys, code=1)
        assert report["stop"] == "card_layout" and not report["bottom"]
        assert replay.inputs == ROUTE


@pytest.mark.parametrize("issue", ["gap", "half", "edge", "lost", "size", "time", "month", "shape"])
def test_run_pixels(replay, capsys, issue):
    page = replay.pages[0]
    if issue == "gap":
        paint(page, (578, 270, 8, 700, 255))
    elif issue == "half":
        replay.pages = [gallery([(12, 1150, 700, 60)])]
    elif issue == "edge":
        replay.pages = [gallery([(12, 1080, 700, 60)])]
    elif issue == "lost":
        replay.t.add()
        replay.pages.append(gallery([(12, 270, 700, 175)]))
    elif issue == "size":
        page.pop()
    elif issue == "month":
        replay.month = "Yesterday"
    elif issue == "shape":
        replay.month = ""
    elif issue == "time":

        def slow(command):
            if command == "ffmpeg":
                replay.t.sleep(2.1)

        replay.before = slow
    report = batch(replay, capsys, code=1)
    assert not report["bottom"]
    if issue == "gap":
        assert report["stop"] == "column_gap" and replay.reads[LIST] == 46
    if issue in ("half", "edge"):
        assert report["stop"] == "cut_bottom"
        assert report["items"] == [dict(card=1, month="2024-02", reason="cut_bottom")]
    assert replay.inputs == {
        "half": ROUTE + [SWIPE] * 3,
        "edge": ROUTE + [SWIPE] * 3,
        "lost": ROUTE + ["tap 295 552", BACK, SWIPE],
        "time": [],
    }.get(issue, ROUTE)


@pytest.mark.parametrize(
    "invalid",
    [
        [],
        RUN[1:3],
        RUN[3:],
        ["--conversation", " ", *RUN[3:]],
        [*RUN[1:3], "--until", "2029-01-01T19:00"],
        [*RUN[1:], *RUN[1:3]],
        [*RUN[1:], "--count", "3", "--count=1"],
        *[
            [*RUN[1:], "--opened-elsewhere", n]
            for n in ("-1", "+2", "1.5", "nan", "1_0", " 2", "２")
        ],
        [*RUN[1:], "--opened-elsewhere"],
        [*RUN[1:], "--opened-else", "2"],
        [*RUN[1:], "--opened-elsewhere", "0", "--opened-elsewhere=2"],
        [*RUN[1:], "--max-seconds", "-1"],
        [*RUN[1:], "--min-pause", "-0.01"],
        [*RUN[1:], "--max-pause", "4"],
        [*RUN[1:], "--min-pause", "nan"],
        [*RUN[1:], "--max-pause", "inf"],
        [*RUN[1:], "--serial", "device:1234"],
        [*RUN[1:], "--serial", "127.0.0.1:65536"],
    ],
)
def test_run_cli_reject(replay, capsys, invalid):
    with pytest.raises(SystemExit) as exc:
        main(["redroid-run", *invalid])
    assert exc.value.code == 2 and not replay.inputs and not replay.children
    assert "Synthetic" not in capsys.readouterr().err


def test_run_cli_defaults_and_expiry(replay, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["redroid-run", "--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "--opened-elsewhere N" in help_text
    assert "cumulative" in help_text and "omit" in help_text.lower()
    for default in (160, 5, 20, 1800):
        assert f"default: {default}" in help_text
    assert main([*RUN[:-1], "2000-02-02T10:00:00Z"]) == 0
    assert json.loads(capsys.readouterr().out)["stop"] == "until"
    assert not replay.inputs and not replay.children


@pytest.mark.parametrize("point", ["wait", "save", "after", "tap", "swipe"])
def test_run_stop_last_input(replay, capsys, point):
    replay.t.add()
    end = datetime.fromisoformat(RUN[-1]).timestamp()

    def change(command):
        if point == "wait" and replay.page == PLAYER and replay.reads[PLAYER] == 1:
            replay.epoch = end
        if point == "save" and command == "ffprobe":
            replay.epoch = end
        if point == "after" and command == "pmset" and logs():
            replay.page = "LoginUI"
        if point == "tap" and command == "pmset" and replay.reads[LIST] == 4:
            replay.page = "SecurityUI"
        if point == "swipe" and command == "pmset" and replay.reads[LIST] == 8:
            replay.page = "SecurityUI"

    replay.before = change
    expired = point in ("wait", "save")
    result = batch(replay, capsys, code=0 if expired else 1)
    assert result["stop"] == ("until" if expired else "foreground")
    allowed = [] if point == "tap" else ["tap 295 552"]
    assert replay.inputs == ROUTE + allowed + ([BACK] if point == "swipe" else [])
    if expired:
        assert result["failed"] == 1 and not logs()
        assert result["items"] == [dict(card=1, month="2024-02", reason="interrupted")]
    if point == "after":
        assert result["saved"] == 1


@pytest.mark.parametrize("times", [1, 10, 11])
def test_run_stop_takeover(replay, capsys, times):
    replay.t.add()

    def take(action):
        if action == ROUTE[-1] and replay.inputs.count(action) <= times:
            replay.page = CHAT

    replay.on_input = take
    result = batch(replay, capsys, code=int(times == 11))
    assert replay.t.now >= 120 * min(times, 10)
    assert replay.inputs.count(ROUTE[0]) == min(times + 1, 11)
    assert result["bottom"] == (times <= 10)


@pytest.mark.parametrize("break_at", ["open", "publish", "replace"])
def test_run_resume_interrupted(replay, capsys, monkeypatch, break_at):
    replay.t.add()
    original = os.replace

    def crash(src, dest):
        if Path(dest) == BOOK.absolute() and (break_at == "open" or logs()):
            raise KeyboardInterrupt
        return original(src, dest)

    def before(command):
        if command == "input tap 295 552" and break_at == "open":
            raise KeyboardInterrupt

    with monkeypatch.context() as m:
        if break_at == "open":
            replay.before = before
        else:
            m.setattr(os, "replace", crash)
        report = batch(replay, capsys, code=1)
        assert report["stop"] == "interrupted" and rows()[0]["status"] == "opening"
    prior = BOOK.read_bytes()
    replay.page = CHAT
    replay.before = lambda command: None
    if break_at == "replace":
        with monkeypatch.context() as m:
            m.setattr(os, "replace", crash)
            assert batch(replay, capsys, code=1)["stop"] == "interrupted"
            assert BOOK.read_bytes() == prior
        replay.page = CHAT
    report = batch(replay, capsys)
    assert report["saved" if break_at == "open" else "already_saved"] == 1
    assert len(logs()) == len(rows()) == 1 and rows()[0]["attempts"] == 2


@pytest.mark.parametrize("problem", ["record", "mode", "symlink", "artifact", "missing", "lock"])
def test_run_resume_conflict(replay, capsys, problem):
    replay.t.add()
    assert batch(replay, capsys)["saved"] == 1
    replay.page = CHAT
    replay.inputs.clear()
    if problem == "record":
        BOOK.write_bytes(b"{")
    if problem == "mode":
        BOOK.chmod(0o644)
    if problem == "symlink":
        BOOK.rename("backup")
        BOOK.symlink_to(Path("backup").absolute())
    if problem == "artifact":
        next(Path("download").glob("*.mp4")).write_bytes(b"other")
    if problem == "missing":
        next(Path("capture").glob("redroid-*.jsonl")).unlink()
    prior = BOOK.read_bytes()
    if problem == "lock":
        with redroid.writer(BOOK.parent):
            assert batch(replay, capsys, code=1)["stop"] == "busy"
            assert invoke(capsys, 1)["reason"] == "busy"
    else:
        assert not batch(replay, capsys, code=1)["bottom"]
    assert replay.inputs in ([], ROUTE) and prior == BOOK.read_bytes()


@pytest.mark.parametrize("pause", [5, 20, 0.25])
def test_run_limits_random(replay, capsys, monkeypatch, pause):
    replay.pages = [gallery([(12, 270, 700, 60), (590, 270, 700, 60)])]
    replay.t.add()
    draws = []
    waits = []

    def draw(a, b):
        draws.append((a, b))
        return pause

    def sleep(seconds):
        waits.append(seconds)
        replay.t.sleep(seconds)

    monkeypatch.setattr(random, "uniform", draw)
    monkeypatch.setattr(redroid.time, "sleep", sleep)
    options = ["--min-pause", "0", "--max-pause", "0.5"] if pause < 1 else []
    report = batch(replay, capsys, *options)
    assert report["seen"] == 2 and draws == ([(0, 0.5)] if options else [(5, 20)])
    assert pause in waits and replay.inputs.count(BACK) == 2


def test_run_process_limit(replay, capsys):
    replay.t.add()
    assert batch(replay, capsys)["saved"] == 1
    assert replay.active == 0 and 1 <= replay.peak <= 5


@pytest.mark.parametrize("pause", [20, 50, 90], ids=["reopen_20", "reopen_50", "reopen_90"])
def test_run_reopen_pause(replay, capsys, monkeypatch, pause):
    t = replay.t
    t.add()
    t.hole = len(clip()) - 2
    openings = []
    waits = []
    budgets = []
    playback = redroid_run.playback

    def opened(action):
        if replay.page != PLAYER:
            return
        openings.append(t.now)
        [row] = rows()
        assert row["status"] == "opening"
        assert row["attempts"] == row["night_count"] == len(openings)
        state = json.loads(openings_path().read_bytes())
        assert state["libraries"] == {library_key(): len(openings)}
        if len(openings) == 2:
            t.hole = None
            if pause == 20:
                # The first two captures span a scan too (2.8s), then 1.9s per frame.
                t.times = list(range(16))
                first = len(t.screens) + 1

                def frame(n):
                    t.screens[-1] = 0 if n == first else 2 * (n - first) + 1

                t.on_screen = frame

    def delay(command):
        if command in ("limactl", "screencap -p"):
            t.sleep(0.9)
        elif command.startswith(("df ", "dumpsys ", "input ", "wm ")):
            t.sleep(0.3)

    def sleep(seconds):
        if seconds == pause:
            waits.append(t.now)
        t.sleep(seconds)

    def track(tablet, progress, reopened):
        if reopened:
            budgets.append((progress.start, progress.idle, progress.left(), t.now))
        result = playback(tablet, progress, reopened)
        if not reopened:
            budgets.append((progress.start, progress.idle, progress.left(), t.now))
        return result

    if pause == 20:
        replay.before = delay
    replay.on_input = opened
    monkeypatch.setattr(redroid.time, "sleep", sleep)
    monkeypatch.setattr(redroid_run, "playback", track)
    report = batch(replay, capsys, "--min-pause", str(pause), "--max-pause", str(pause))
    assert report["saved"] == report["seen"] == 1 and not report["reasons"]
    assert replay.saves == [(3, "video", "hole")] * 2 + [(0, "video", None)]
    assert replay.inputs == ROUTE + ["tap 295 552", BACK] * 2 + [SWIPE] * 3
    [wait] = waits
    (start, idle, left, before), (again, credited, remaining, after) = budgets
    assert before <= wait < wait + pause <= openings[1] <= after
    assert start == again and credited == pytest.approx(idle + pause)
    assert 0 < left < 90 and remaining == pytest.approx(left - (after - before - pause))
    assert remaining > 30 and after - start < 300
    [row] = rows()
    [log] = logs()
    [video] = Path("download").glob("*.mp4")
    assert row["attempts"] == row["night_count"] == 2
    assert row["sha256"] == log["sha256"] == hashlib.sha256(clip()).hexdigest()
    assert video.read_bytes() == clip()


@pytest.mark.parametrize("limit", ["timeout", "until", "count"])
def test_run_reopen_limits(replay, capsys, limit):
    t = replay.t
    t.add()
    t.hole = len(clip()) - 2
    if limit == "until":
        replay.epoch = datetime.fromisoformat(RUN[-1]).timestamp() - 120
    options = ["--count", "1"] if limit == "count" else []
    report = batch(replay, capsys, "--min-pause", "300", "--max-pause", "300", *options)
    assert replay.saves == [(3, "video", "hole")] * 2 and not logs()
    [row] = rows()
    if limit == "timeout":
        assert report["failed"] == 1 and report["reasons"] == {"timeout": 1}
        assert row["reason"] == "timeout" and t.now >= 300
    else:
        assert report["stop"] == limit and replay.inputs == ROUTE + ["tap 295 552", BACK]
        assert row["attempts"] == row["night_count"] == 1
        assert json.loads(openings_path().read_bytes())["libraries"] == {library_key(): 1}
        assert t.now == (120 if limit == "until" else 69)


def test_run_no_progress_timeout_idle_90(replay):
    progress = redroid_run.Progress()
    assert progress.budget == 300
    replay.t.sleep(60)
    args = SimpleNamespace(share=redroid.share(LINK))
    tablet = SimpleNamespace(args=args, wait=replay.t.sleep, player=lambda: (None, None, False))
    with patch.object(redroid, "scan", return_value=None):
        result = redroid_run.playback(tablet, progress, False)
    assert result == redroid_run.outcome("failed", "timeout")
    assert progress.samples == [(70, {}), (80, {})]
    assert replay.t.now == 90 and not replay.saves


@pytest.mark.parametrize("other", [None, "video", "pictures"])
def test_run_card_growth(replay, capsys, other):
    t = replay.t
    data = clip(bytes(500)).replace(struct.pack(">I", 12500), struct.pack(">I", 1900000))
    source = t.add(data=data[:-200])
    if other == "video":
        t.add("second", clip()[:-2])
    if other == "pictures":
        picture_post(t, order=(2, 3, 1) * 2)

    def grow(command):
        if replay.page == PLAYER and command == "limactl" and len(replay.scans) < 3:
            with source.open("ab") as stream:
                stream.write(b"x")

    replay.before = grow
    report = batch(replay, capsys)
    if other == "pictures":
        assert report["saved"] == 1 and len(logs()[0]["pages"]) == 3
        return
    assert not logs()
    if other is None:
        assert report["skipped"] == 1 and report["reasons"] == {"possible_long": 1}
        first, second, third = replay.scans
        assert third - second == second - first == 10
        replay.page = CHAT
        t.links.clear()
        t.add("short")
        assert batch(replay, capsys)["saved"] == 1
    else:
        assert report["failed"] == 1 and len(replay.scans) > 3


def unfinished_with_preload(replay, growth):
    t = replay.t
    replay.moving = growth in ("size", "hole")
    start = len(replay.scans)
    t.add("short")
    t.scores[clip()] = 0.1
    data = clip(b"").replace(struct.pack(">I", 12500), struct.pack(">I", 2_460_000))
    source = t.add(data=data[:-8] + struct.pack(">I4s", 40_000_000, b"mdat"))
    os.truncate(source, 6_000_000)
    if growth == "static":
        t.scores[clip()] = [0.1] * 9 + [0.9] * 9
    if growth == "hole":
        t.hole = 5_500_000

    def grow(command):
        scans = len(replay.scans) - start
        if command != "limactl" or not 1 <= scans <= 7:
            return
        if growth == "hole":
            t.hole += 1000
        elif growth and (growth != "once" or scans == 1):
            os.truncate(source, source.stat().st_size + 1000)

    replay.before = grow


@pytest.mark.parametrize(
    "limit,growth,reason",
    [
        (1800, "size", "possible_long"),
        (1800, "hole", "possible_long"),
        (1800, "once", "size"),
        (1800, "static", "saved"),
        (2460, "size", "size"),
        (2461, "size", "size"),
        (1800, None, "size"),
    ],
)
def test_run_card_unfinished_with_preload(replay, capsys, limit, growth, reason):
    t = replay.t
    unfinished_with_preload(replay, growth)
    report = batch(replay, capsys, "--max-seconds", str(limit))
    if reason == "saved":
        assert report["saved"] == 1 and next(Path("download").glob("*.mp4")).read_bytes() == clip()
        return
    assert report["reasons"] == {reason: 1} and rows()[0]["duration_s"] == 2460
    assert not logs() and not list(Path("download").glob("*"))
    assert clip() in t.compared and len(t.transfers) >= 2
    if reason == "possible_long":
        assert report["skipped"] == 1 and report["failed"] == 0
        assert len(t.screens) == 18 and t.screens[9] - t.screens[8] >= 15
    else:
        assert report["skipped"] == 0 and report["failed"] == 1


@pytest.mark.parametrize("picture", [None, "old", "new", "size"])
@pytest.mark.parametrize(
    "state,status,reason",
    [
        ("hole", "saved", None),
        ("long", "skipped", "possible_long"),
        ("still", "saved", None),
        ("unfinished", "failed", "size"),
    ],
)
def test_run_video_state_with_bad_picture(replay, capsys, state, status, reason, picture):
    t = replay.t
    if picture == "size":
        probe_size(t, ".png", 5000, 200)
        stamp(t.picture(1), OPENED + 100)
    elif picture:
        broken_picture(t, "png", recent=picture == "new")

    if state == "unfinished":
        replay.pages = [gallery([(12, 270, 700, 65), (590, 270, 700, 95)])]
        source = t.add(data=clip()[:-1])
    else:
        # Let the first miss bring old pictures into the next comparison.
        def appear(command):
            if len(t.screens) != 9 or command != "pmset":
                return
            if state == "long":
                unfinished_with_preload(replay, "size")
                return
            t.add()
            if state == "hole":
                t.hole = len(clip()) - 2
            else:
                t.scores[clip()] = [0.1] * 27 + [0.9] * 9
            replay.before = lambda command: None

        replay.before = appear

    def finish(action):
        if action == BACK and replay.inputs.count(BACK) == 1:
            if state == "unfinished":
                assert t.now - replay.scans[0] - 8 * (len(t.screens) // 9) == 90
                source.write_bytes(clip())
            t.hole = None

    replay.on_input = finish
    report = batch(replay, capsys)
    first, *rest = rows()
    assert report["bottom"] and report[status] == 1
    assert (first["status"], first["kind"], first["reason"]) == (status, "video", reason)
    assert len(rest) == (state == "unfinished")
    opens = 2 if state in ("hole", "unfinished") else 1
    assert replay.inputs.count(BACK) == replay.events.count("stamp") == opens
    if picture:
        assert any(token.startswith("image-") for token in t.transfers)
    if state == "hole":
        assert replay.saves[-3:] == [(3, "video", "hole")] * 2 + [(0, "video", None)]
    if state == "unfinished":
        assert set(replay.saves[:-1]) == {(3, "video", "size")}
    if state == "long":
        assert len(t.screens) == 27 and first["duration_s"] == 2460 and not logs()
    else:
        assert logs()[0]["kind"] == "video" and report["saved"] == 1
        assert next(Path("download").glob("*.mp4")).read_bytes() == clip()
    if rest:
        assert rest[0]["status"] == "saved"


@pytest.mark.parametrize("complete", [False, True])
def test_run_growth_missing_frame(replay, complete):
    replay.page, replay.moving = PLAYER, True
    progress = redroid_run.Progress()
    frames = [SimpleNamespace(gray=replay.screen()), None, SimpleNamespace(gray=replay.screen())]
    tablet = SimpleNamespace(args=None, player=lambda: (frames.pop(0), None, False))
    for have in (4_000_000, 5_000_000, 6_000_000):
        videos = [
            dict(identity="long", have=have, need=40_000_000, duration_s=2460),
            dict(identity="short", have=300 if complete else 100, need=300, duration_s=60),
        ]
        with patch.object(redroid, "scan", return_value={"videos": videos}):
            progress.observe(tablet)
    assert progress.growing(1800) is None
    result = dict(reason="size", have=6_000_000, need=40_000_000, duration_s=2460)
    assert progress.unfinished(result) is None
    replay.t.sleep(15)
    assert progress.unfinished(dict(result, have=7_000_000)) is None


def test_run_consecutive_misses(replay):
    progress = redroid_run.Progress()
    replay.page, replay.moving = PLAYER, True
    tablet = SimpleNamespace(
        args=None, player=lambda: (SimpleNamespace(gray=replay.screen()), None, False)
    )
    videos = [
        dict(identity="long", have=5_000_000, need=9_000_000, duration_s=2460),
        dict(identity="short", have=300, need=300, duration_s=60),
    ]
    with patch.object(redroid, "scan", return_value={"videos": videos}):
        for _ in range(3):
            progress.observe(tablet)
    result = dict(reason="size", have=6_000_000, need=9_000_000, duration_s=2460)
    assert progress.unfinished(result) is None
    replay.t.sleep(14)
    result["have"] += 1
    assert progress.unfinished(result) is None
    assert progress.unfinished(dict(result, reason="close_scores")) is None
    for expected in (None, 2460):
        replay.t.sleep(15)
        result["have"] += 1
        assert progress.unfinished(result) == expected


@pytest.mark.parametrize("reason", ["missing_pages", "order_unconfirmed"])
def test_run_card_missing_pages_with_growing_preload(replay, capsys, reason):
    t = replay.t
    for page in picture_post(t, order=(1, 2, 3, 1, 2, 3, 1), times=(1, 2)):
        stamp(page, OPENED + 100)
    t.frames[0] = bytes(1168 * 25)  # Only the save's later frames show the bar.
    if reason == "order_unconfirmed":
        t.frames[2] = bar(3, 1)  # The player skipped page 3.
    t.on_screen = lambda n: stamp(t.picture(3), OPENED + 200) if n == 5 else None
    data = clip(bytes(500)).replace(struct.pack(">I", 12500), struct.pack(">I", 1_900_000))
    source = t.add(data=data[:-200])

    def grow(command):
        if command == "limactl" and len(replay.scans) >= 2:
            os.truncate(source, source.stat().st_size + 1)

    replay.before = grow
    report = batch(replay, capsys)
    assert report["reasons"] == {} and report["saved"] == 1
    assert len(logs()[0]["pages"]) == 3


@pytest.mark.parametrize("picture", [None, "good-old", "bad-new"])
@pytest.mark.parametrize("seconds", [600, 1900])
def test_run_card_long_video_appears_late(replay, capsys, picture, seconds):
    t = replay.t
    if picture == "good-old":
        t.scores[t.picture(1).read_bytes()] = 0.1
    elif picture == "bad-new":
        broken_picture(t, "png", recent=True)
    data = clip(bytes(500)).replace(struct.pack(">I", 12500), struct.pack(">I", seconds * 1000))
    t.tools.rules[0] = ("-show_streams", PROBE_OUTPUT.replace("7.476009", str(seconds)))
    t.times = list(range(64))
    start = source = None

    def grow(command):
        nonlocal start, source
        if replay.page != PLAYER:
            return
        if start is None:
            start = t.now
        age = t.now - start
        if age >= 45 and source is None:
            source = t.add(data=data[:100])
        elif source and command == "limactl" and source.stat().st_size < len(data):
            source.write_bytes(data if age >= 400 else data[: 100 + int(age)])

    replay.before = grow
    report = batch(replay, capsys)
    if seconds == 600:
        assert report["saved"] == 1 and logs()[0]["duration_s"] == 600
    else:
        assert report["skipped"] == 1 and report["reasons"] == {"possible_long": 1}
        assert t.now - start < 120 and not logs()


def test_run_card_save_time_excluded_from_idle(replay, capsys):
    replay.t.add()
    replay.t.scores[clip()] = [0.1] * 9 + [0.9] * 9

    def slow(command):
        if command == "ffprobe" and replay.t.now < 100:
            replay.t.sleep(100)

    replay.before = slow
    assert batch(replay, capsys)["saved"] == 1
    assert replay.t.now >= 150


def test_run_gallery_late_and_assumed_month(replay, capsys):
    replay.t.add()
    page = replay.pages[0]
    missing = gallery([(12, 270, 700, 255)])
    replay.pages = [missing]
    replay.month = "This month"

    def load(command):
        if command == "screencap -p" and replay.reads[LIST] == 2:
            replay.pages[0] = page
        if command == "screencap -p" and replay.reads[LIST] >= 4:
            replay.month = ""
        if command == "input tap 295 552":
            assert replay.reads[LIST] == 4 + 3

    replay.before = load
    assert batch(replay, capsys)["saved"] == 1
    [row] = rows()
    assert row["card_date"] == "2029-01-01" and row["date_precision"] == "month_assumed"


def six_cards():
    cards = [
        (12, 270, 684, 60),
        (590, 270, 684, 80),
        (12, 966, 684, 100),
        (590, 966, 684, 120),
        (12, 1662, 684, 140),
        (590, 1662, 684, 160),
    ]
    return [gallery([(x, y - offset, h, v) for x, y, h, v in cards]) for offset in (0, 550, 1100)]


def test_run_failure_reset(replay, capsys):
    replay.pages = six_cards()

    def play(action):
        if action == "tap 295 1240":
            replay.t.add()
        elif action == BACK:
            replay.t.links.clear()

    replay.on_input = play
    for success in ("saved", "already_saved"):
        replay.page, replay.index = CHAT, 0
        replay.inputs.clear()
        report = batch(replay, capsys)
        assert report["bottom"] and report[success] == 1 and report["failed"] == 5
        assert replay.inputs.count("tap 295 1240") == int(success == "saved")


@pytest.mark.parametrize("skip", [False, True])
def test_run_stop_fifth_failure(replay, capsys, skip):
    replay.pages = six_cards()

    def notice(action):
        replay.notice = "Expired" if skip and replay.inputs.count(BACK) == 2 else ""

    replay.on_input = notice
    report = batch(replay, capsys, code=1)
    assert report["stop"] == "failures" and report["failed"] == 5
    assert report["skipped"] == int(skip) and replay.inputs.count(BACK) == 4 + skip
    assert replay.inputs[-1] == ("tap 873 836" if skip else "tap 295 836")


@pytest.mark.parametrize("change", ["header", "offset", "sparse", "failed_swipe"])
def test_run_gallery_guards(replay, capsys, change):
    replay.t.add()
    if change == "header":
        paint(replay.pages[0], (0, 210, 160, 40, 237))
    if change == "offset":
        replay.pages = [gallery([(48, 270, 700, 65)])]
    if change == "sparse":
        page = gallery([(12, 270, 700, 65), (12, 1040, 700, 160)])
        for left in range(18, 133, 12):
            paint(page, (left, 1000, 4, 18, 150))
        replay.pages = [page]
        report = batch(replay, capsys)
        assert report["seen"] == 2 and rows()[1]["card_date"] == "2024-01-01"
        return
    if change == "failed_swipe":

        def fail(command):
            if command.startswith("input swipe"):
                raise OSError

        replay.before = fail
    assert not batch(replay, capsys, code=1)["bottom"]
    assert replay.inputs == ROUTE + (["tap 295 552", BACK] if change == "failed_swipe" else [])


def test_run_missing_initial_activity(replay, capsys):
    replay.page = None
    assert batch(replay, capsys, code=1)["stop"] == "foreground"
    assert not replay.inputs


def test_run_limits_default(replay, capsys):
    replay.t.add()
    assert batch(replay, capsys)["saved"] == 1
    [row] = rows()
    row.update(attempts=160, night_count=160)
    BOOK.write_text(json.dumps(row) + "\n")
    replay.page = CHAT
    replay.inputs.clear()
    assert batch(replay, capsys)["stop"] == "count"
    assert not replay.inputs
    replay.t.sleep(13 * 3600)
    assert batch(replay, capsys)["already_saved"] == 1
    assert replay.inputs == ROUTE + [SWIPE] * 3


@pytest.mark.parametrize(
    "case", ["invalid_offset", "unknown_clock", "language", "png", "ocr", "server", "version"]
)
def test_run_cli_and_screen_guard(replay, capsys, monkeypatch, case):
    if case == "invalid_offset":
        with pytest.raises(SystemExit) as exc:
            main([*RUN[:-1], "2030-02-03T04:05:06+02:99"])
        assert exc.value.code == 2 and not replay.inputs
        return
    if case == "server":
        monkeypatch.setenv("ADB_SERVER_SOCKET", "tcp:remote:5037")

    def problem(argv, **kw):
        result = replay.run(argv, **kw)
        if case == "png" and "screencap" in argv:
            result.stdout = PNG[:16] + bytes(8)
        if case == "version" and "package" in argv:
            result.stdout = result.stdout.replace(b"3200", b"3201")
        if case == "ocr" and "stdin" in argv:
            replay.t.sleep(5.01)
        if case == "language" and "stdin" in argv:
            result.stderr = b"Failed loading language"
        if case == "unknown_clock" and "time.time_ns()" in argv[-1]:
            result.stdout = b"nan"
        return result

    monkeypatch.setattr(subprocess, "run", problem)
    assert not batch(replay, capsys, code=1)["bottom"]
    assert replay.inputs == (ROUTE if case == "unknown_clock" else [])


@pytest.mark.parametrize("case", ["once", "arrive", "stable"])
def test_run_screen_ocr_timeout(replay, capsys, monkeypatch, case):
    t = replay.t
    t.add()
    page = CHAT if case == "arrive" else LIST
    timeouts = []
    taps = []
    send = redroid_run.Tablet.send

    def slow(argv, **kw):
        if replay.page == page:
            if "format=gray" in argv:
                t.sleep(1)
            if "stdin" in argv and (case != "once" or replay.reads[page] == 2):
                assert Path(argv[0]).name == "tesseract" and kw["timeout"] == 4
                t.sleep(kw["timeout"])
                timeouts.append(t.now)
                raise subprocess.TimeoutExpired(argv, kw["timeout"])
        return replay.run(argv, **kw)

    def record(tablet, current, screen, *action, **kw):
        if kw.get("opening"):
            taps.append((replay.reads[LIST], screen.start))
        return send(tablet, current, screen, *action, **kw)

    monkeypatch.setattr(subprocess, "run", slow)
    monkeypatch.setattr(redroid_run.Tablet, "send", record)
    report = batch(replay, capsys, code=int(case != "once"))
    if case == "once":
        assert report["bottom"] and report["saved"] == 1
        # One good read, one expired, two new matching reads, then two to recheck the tap.
        assert timeouts == [10] and taps == [(6, 16)]
    else:
        assert report["stop"] == "stale_screen"
        assert replay.inputs == ([] if page == CHAT else ROUTE)
        assert timeouts == ([5, 11] if page == CHAT else list(range(8, 51, 6)))
        assert replay.reads[page] == len(timeouts) and t.now == timeouts[-1]


@pytest.mark.parametrize("field", [b"490 90", b"490 40"])
@pytest.mark.parametrize("case", ["once", "twice", "cover", "text", "moved", "error", "until"])
def test_run_card_ocr_retry(replay, capsys, monkeypatch, field, case):
    replay.t.add()
    reads, reserves, draws = [], [], []
    reserve = redroid_run.Journal.reserve

    def record(book, row, limit):
        reserve(book, row, limit)
        reserves.append((len(reads), book.used(), replay.reads[LIST]))

    def read(argv, **kw):
        if replay.page != LIST or "stdin" not in argv:
            return replay.run(argv, **kw)
        size = kw["input"].split(b"\n", 2)[1]
        if size not in (b"490 90", b"490 40"):
            return replay.run(argv, **kw)
        frame = replay.reads[LIST]
        assert replay.inputs == ROUTE and not reserves and not BOOK.exists()
        assert kw["timeout"] == 5
        reads.append((frame, size))
        if size == field and (frame == 4 or case == "twice"):
            if case == "error":
                return subprocess.CompletedProcess(argv, 1, b"", b"secret")
            replay.t.sleep(kw["timeout"])
            if case == "cover":
                replay.pages = [gallery([(12, 270, 700, 140)])]
            if case == "text":
                paint(replay.pages[0], (70, 860, 60, 10, 20))
            if case == "moved":
                replay.pages = [gallery([(590, 270, 700, 65)])]
            if case == "until":
                replay.epoch = 2_000_000_000
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        value = b"old" if frame == 4 else b"fresh " + size
        return subprocess.CompletedProcess(argv, 0, value, b"")

    monkeypatch.setattr(subprocess, "run", read)
    monkeypatch.setattr(redroid_run.Journal, "reserve", record)
    monkeypatch.setattr(random, "uniform", lambda a, b: draws.append((a, b)) or 5)
    report = batch(replay, capsys, code=int(case not in ("once", "until")))
    fields = [b"490 90", b"490 40"]
    attempt = fields[: fields.index(field) + 1]
    expected = [(4, part) for part in attempt]
    if case in ("once", "twice"):
        expected.extend((6, part) for part in (fields if case == "once" else attempt))
    assert reads == expected and not draws
    if case == "once":
        assert reserves == [(len(reads), 1, 6)]
        assert replay.inputs == ROUTE + ["tap 295 552", BACK] + [SWIPE] * 3
        assert report["saved"] == len(replay.saves) == 1
        [recorded] = logs()
        assert (recorded["title"], recorded["author"]) == ("fresh 490 90", "fresh 490 40")
        [row] = rows()
        assert row["attempts"] == row["night_count"] == 1
    else:
        reasons = {"twice": "stale_screen", "error": "tool_error", "until": "until"}
        assert report["stop"] == reasons.get(case, "lost_overlap")
        assert not reserves and not report["seen"] and replay.inputs == ROUTE
        assert not BOOK.exists() and not replay.saves and not logs()


def test_run_card_ocr_second_month(replay, capsys, monkeypatch):
    replay.t.add()
    replay.pages = [gallery([(12, 270, 700, 60), (12, 1040, 700, 120)], [1000])]
    replay.inline = ""
    draws, attempts = [], []

    def read(argv, **kw):
        if "stdin" in argv and b"490 40" in kw["input"][:20] and BACK in replay.inputs:
            attempts.append(replay.reads[LIST])
            assert len(rows()) == 1
            if len(attempts) == 1:
                replay.inline = "2024-01"
                replay.t.sleep(kw["timeout"])
                raise subprocess.TimeoutExpired(argv, kw["timeout"])
        return replay.run(argv, **kw)

    monkeypatch.setattr(subprocess, "run", read)
    monkeypatch.setattr(random, "uniform", lambda a, b: draws.append((a, b)) or 5)
    assert batch(replay, capsys)["bottom"]
    assert len(attempts) == 2 and attempts[1] == attempts[0] + 2 and draws == [(5, 20)]
    assert replay.events.count("stamp") == 2
    first, second = rows()
    assert first["card_date"] == "2024-02-01"
    assert (second["card_date"], second["date_precision"]) == ("2024-01-01", "month")


def test_run_card_ocr_takeover(replay, capsys, monkeypatch):
    def read(argv, **kw):
        if "stdin" in argv and replay.page == CHAT and replay.inputs:
            replay.t.sleep(kw["timeout"])
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        result = replay.run(argv, **kw)
        if "stdin" in argv and b"490 40" in kw["input"][:20]:
            replay.page = CHAT
        return result

    monkeypatch.setattr(subprocess, "run", read)
    report = batch(replay, capsys, code=1)
    assert report["stop"] == "stale_screen" and replay.reads[CHAT] == 2
    assert replay.inputs == ROUTE and not BOOK.exists() and not replay.saves


@pytest.mark.parametrize("failure", ["missing", "nonzero", "permission"])
def test_run_screen_ocr_error(replay, capsys, monkeypatch, failure):
    def tool(argv, **kw):
        if "stdin" in argv:
            if failure == "permission":
                raise PermissionError
            return subprocess.CompletedProcess(argv, 1, b"", b"secret")
        return replay.run(argv, **kw)

    if failure == "missing":
        monkeypatch.setattr(shutil, "which", lambda name: None if name == "tesseract" else name)
    monkeypatch.setattr(subprocess, "run", tool)
    assert batch(replay, capsys, code=1)["stop"] == "tool_error"
    assert not replay.inputs and replay.reads[CHAT] == 1


def test_run_resume_failed_and_cache_loss(replay, capsys):
    assert batch(replay, capsys)["failed"] == 1
    replay.t.add()
    replay.page = CHAT
    assert batch(replay, capsys)["saved"] == 1
    assert rows()[0]["attempts"] == 2
    replay.page = CHAT
    replay.t.links.clear()
    assert batch(replay, capsys)["already_saved"] == 1
    assert len(rows()) == len(logs()) == 1


@pytest.mark.parametrize("seconds,budget", [(12.5, 180), (130, 320)])
def test_run_card_timeout_with_progress(replay, capsys, seconds, budget):
    t = replay.t
    data = clip(bytes(1000)).replace(
        struct.pack(">I", 12500), struct.pack(">I", int(seconds * 1000))
    )
    source = t.add(data=data[:-500])

    def grow(command):
        if replay.page == PLAYER and command == "limactl":
            with source.open("ab") as stream:
                stream.write(b"x")

    replay.before = grow
    events = {}
    replay.on_input = lambda action: events.update({action: t.now})
    assert batch(replay, capsys)["failed"] == 1
    assert events[BACK] - events["tap 295 552"] == budget + 1 and not logs()


def test_run_card_preload_hole(replay, capsys):
    replay.t.add()
    replay.t.add("other", clip(b"other")[:-2])
    replay.t.scores[clip()] = 0.1

    def hole(argv, **kw):
        result = replay.run(argv, **kw)
        if argv[10:11] == ["scan"]:
            listing = json.loads(result.stdout)
            for video in listing["videos"]:
                if video["have"] < video["need"]:
                    video["reason"] = "hole"
            result.stdout = json.dumps(listing).encode()
        return result

    with patch.object(subprocess, "run", hole):
        assert batch(replay, capsys)["failed"] == 1
    assert replay.events.count("stamp") == 1 and rows()[0]["reason"] == "hole"


def test_run_gallery_ambiguous_boundary(replay, capsys):
    # Either stationary or advanced one repeated row. Neither edge supplies another anchor.
    replay.pages = [gallery([(12, 260, 750, 60), (12, 1022, 750, 60)])]
    replay.t.add()
    report = batch(replay, capsys, code=1)
    assert report["stop"] == "lost_overlap" and report["seen"] == 2
    assert not report["bottom"] and len(logs()) == 1
    assert replay.inputs == ROUTE + ["tap 295 567", BACK, "tap 295 1329", BACK, SWIPE]


@pytest.mark.parametrize("case", ["corrupt_sequence", "foreign_field", "orphan"])
def test_run_resume_reject_invalid(replay, capsys, case):
    replay.t.add()
    assert batch(replay, capsys)["saved"] == 1
    replay.page = CHAT
    replay.inputs.clear()
    [row] = rows()
    if case == "corrupt_sequence":
        row["occurrence"] = 2
    if case == "foreign_field":
        row["untrusted"] = "untrusted"
    if case == "orphan":
        Path("download/2024-01-01-video-0123456789.mp4").write_bytes(clip())
    BOOK.write_text(json.dumps(row) + "\n")
    assert batch(replay, capsys, code=1)["stop"] == "conflict"
    assert not replay.inputs and rows() == [row]


def test_run_proxy_bundle_conflict(replay, capsys):
    name = redroid.downloader.suggest_filename("synthetic", description="2024-02-01 sample")
    video = Path("download") / name
    bundle = Path("process") / video.stem
    video.parent.mkdir()
    video.write_bytes(clip())
    bundle.mkdir(parents=True)
    for path in (video, bundle):
        assert batch(replay, capsys, code=1)["stop"] == "conflict"
        assert not replay.inputs
        path.rename(path.name)
    replay.t.add()
    assert batch(replay, capsys)["bottom"]


@pytest.mark.parametrize("case", ["private", "unrecognized", "normal_black"])
def test_run_card_black_is_not_enough(replay, capsys, case):
    if case == "normal_black":
        replay.background = 0
    else:
        replay.notice = "Private video" if case == "private" else "This notice is unknown"
    if case == "private":
        replay.t.add(data=clip()[:-1])
    report = batch(replay, capsys, code=int(case == "unrecognized"))
    assert report["skipped"] == 0 and report["failed"] == 1
    if case == "unrecognized":
        assert report["stop"] == "unknown_notice" and replay.reads[PLAYER] == 1
    assert replay.inputs.count(BACK) == int(case != "unrecognized")


def test_run_linked_capture(replay, capsys):
    replay.t.add()
    real = Path("storage")
    real.mkdir(mode=0o700)
    BOOK.parent.symlink_to(real, target_is_directory=True)
    with redroid.writer(real):
        assert invoke(capsys, 1)["reason"] == "busy"
    assert invoke(capsys)["status"] == "saved"
    assert len(list(real.glob("redroid-*.jsonl"))) == 1
    assert batch(replay, capsys, code=1)["stop"] == "unsafe_path"
    assert not replay.inputs


def test_run_single_without_fcntl(tablet, capsys, monkeypatch):
    tablet.add()
    monkeypatch.setitem(sys.modules, "fcntl", None)
    assert invoke(capsys)["status"] == "saved"


@pytest.mark.parametrize("error", [errno.ENOTSUP, errno.EOPNOTSUPP, errno.EAGAIN, errno.EIO])
def test_run_flock(replay, capsys, error):
    replay.t.add()
    reason = "busy" if error == errno.EAGAIN else "tool_error"
    with patch("fcntl.flock", side_effect=OSError(error, "secret")):
        assert batch(replay, capsys, code=1)["stop"] == reason and not replay.inputs
        if error in (errno.ENOTSUP, errno.EOPNOTSUPP):
            assert invoke(capsys)["status"] == "saved"
        else:
            assert invoke(capsys, 1)["reason"] == reason


def test_run_restore_moved_file(replay, capsys):
    replay.t.add()
    assert batch(replay, capsys)["saved"] == 1
    [video] = Path("download").glob("*.mp4")
    moved = video.rename("moved.mp4")
    prior = BOOK.read_bytes()
    replay.page = CHAT
    replay.inputs.clear()
    report = batch(replay, capsys, code=1)
    assert report["stop"] == "conflict" and report["seen"] == 0
    assert report["items"] == [{"card": 1, "month": "2024-02", "reason": "conflict"}]
    assert replay.inputs == ROUTE and BOOK.read_bytes() == prior
    moved.rename(video)
    replay.page = CHAT
    assert batch(replay, capsys)["already_saved"] == 1
    assert replay.inputs == ROUTE * 2 + [SWIPE] * 3


@pytest.mark.parametrize("same_video", [True, False])
def test_run_group_grew(replay, capsys, same_video):
    t = replay.t
    source = t.add()
    assert batch(replay, capsys)["saved"] == 1
    replay.pages = [gallery([(12, 270, 700, 60), (590, 270, 700, 65)])]

    def play(action):
        if replay.page == PLAYER:
            source.write_bytes(clip() if same_video or action == "tap 873 552" else clip(b"new"))

    replay.on_input = play
    for first in (True, False):
        replay.page = CHAT
        replay.inputs.clear()
        report = batch(replay, capsys)
        assert report["bottom"] and report["already_saved"] == 2
        expected = [(1, "group_grew"), (2, "group_grew")]
        if first:
            expected.append((2, "first_already_saved"))
        assert report["reasons"] == Counter(reason for _, reason in expected)
        assert report["items"] == [
            dict(card=card, month="2024-02", reason=reason) for card, reason in expected
        ]
        assert [row["review"] for row in rows()] == ["group_grew"] * 2
        assert replay.inputs == ROUTE + (["tap 873 552", BACK] if first else []) + [SWIPE] * 3
        assert len(logs()) == 1


@pytest.mark.parametrize("case", ["new", "complete", "partial"])
def test_run_group_takeover(replay, capsys, case):
    source = replay.t.add()
    pair = gallery([(12, 270, 700, 60), (590, 270, 700, 65)])
    if case != "new":
        replay.pages = [pair]
    complete = case == "complete"

    def take(action):
        if action == BACK and replay.inputs.count(BACK) == (2 if complete else 1):
            replay.page = CHAT
            replay.pages = [pair]
        if replay.page == PLAYER:
            if case == "new":
                other = replay.inputs.count(ROUTE[0]) == 2 and action == "tap 295 552"
            else:
                other = action == "tap 873 552"
            source.write_bytes(clip(b"other") if other else clip())

    replay.on_input = take
    report = batch(replay, capsys)
    assert report["bottom"] and report["saved"] == (1 if case == "new" else 2)
    right = ["tap 873 552", BACK]
    resumed = right + ROUTE if complete else ROUTE + right
    assert replay.inputs == ROUTE + ["tap 295 552", BACK] + resumed + [SWIPE] * 3
    assert report["reasons"].get("group_grew", 0) == (0 if complete else 2)
    assert [r["review"] for r in rows()] == ([None] * 2 if complete else ["group_grew"] * 2)
    if complete:
        assert not report["items"] and not report["reasons"]


def test_run_nontransitive_covers(replay, capsys):
    replay.t.add()
    replay.pages = [gallery([(12, 270, 700, 80)])]
    assert batch(replay, capsys)["saved"] == 1
    replay.page = CHAT
    replay.inputs.clear()
    replay.pages = [gallery([(12, 270, 700, 60), (590, 270, 700, 70), (12, 982, 700, 80)])]
    report = batch(replay, capsys, code=1)
    assert report["stop"] == "duplicate" and not report["bottom"]
    assert replay.inputs == ROUTE + ["tap 295 552", BACK]
    assert [r["occurrence"] for r in rows()] == [1, 1]
    replay.page = CHAT
    replay.pages = [gallery([(12, 270, 700, 80)])]
    assert batch(replay, capsys)["already_saved"] == 1


def test_run_stale_tap(replay, capsys):
    def stall(command):
        if command == "limactl" and replay.page == LIST:
            replay.t.sleep(5.01)

    replay.before = stall
    assert batch(replay, capsys, code=1)["stop"] == "stale_screen"
    assert replay.events == ROUTE + ["stamp"]


def test_run_vm_stamp(replay, capsys):
    t = replay.t
    t.add()
    stamp(t.picture(1), OPENED + 2)
    recent = stamp(t.picture(2), OPENED + 3)
    t.scores[recent] = 0.1
    assert batch(replay, capsys)["saved"] == 1
    assert t.decoded == [recent]


def test_run_other_chat(replay, capsys):
    def switch(action):
        if replay.page == PLAYER:
            replay.page, replay.problem = CHAT, "wrong"

    replay.on_input = switch
    assert batch(replay, capsys, code=1)["stop"] == "title"
    assert replay.t.now < 30 and replay.inputs == ROUTE + ["tap 295 552"]


@pytest.mark.parametrize("volume", ["capture", "process", "download"])
def test_run_output_volume(replay, capsys, monkeypatch, volume):
    for name in ("capture", "process", "download"):
        Path(name).mkdir(mode=0o700)

    def space(path):
        return SimpleNamespace(free=replay.free - (path == Path(volume).absolute()))

    monkeypatch.setattr(shutil, "disk_usage", space)
    assert batch(replay, capsys, code=1)["stop"] == "mac_space"
    assert not replay.inputs


def test_run_clipped_mismatch(replay, capsys):
    replay.t.add()
    replay.pages = [
        gallery([(12, 270 - dy, 700, 60), (12, 1100 - dy, 800, shade)], [1050 - dy])
        for dy, shade in [(0, 100), (550, 170)]
    ]
    assert batch(replay, capsys, code=1)["stop"] == "lost_overlap"
    assert replay.inputs == ROUTE + ["tap 295 552", BACK, SWIPE]


def test_run_swipe_settles(replay, capsys):
    replay.t.add()
    cards = [(12, 270, 560, 60), (590, 270, 565, 120), (12, 842, 940, 90), (590, 847, 940, 150)]
    shifted = gallery([(x, y - 585, h, v) for x, y, h, v in cards])
    replay.pages = [gallery(cards), gallery([(12, 270, 700, 60)])]

    def settle(command):
        if replay.index and command == "tesseract":
            replay.pages[1] = shifted

    replay.before = settle
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == len(rows()) == 4
    assert replay.inputs[-7:] == ["tap 295 659", BACK, "tap 873 664", BACK] + [SWIPE] * 3


def test_run_cut_top_item(replay, capsys):
    replay.pages = [gallery([(12, 230, 700, 60)])]
    report = batch(replay, capsys, code=1)
    assert report["stop"] == "cut_top" and not report["bottom"]
    assert report["items"] == [dict(card=1, month="2024-02", reason="cut_top")]
    assert not report["seen"] and replay.inputs == ROUTE


@pytest.mark.parametrize("top", range(252, 259))
def test_run_first_visible_row(replay, capsys, top):
    replay.t.add()
    page = gallery([(12, top, 914, 60)])
    replay.pages = [page]
    [card] = redroid_run.geometry(page).cards
    assert (card.y, card.end) == (max(254, top), top + 914)
    if top <= 254:
        assert not card.complete and card.cover is None
        report = batch(replay, capsys, code=1)
        assert report["stop"] == "cut_top" and not report["bottom"] and not report["seen"]
        assert replay.inputs == ROUTE and not BOOK.exists()
        replay.page = CHAT
        replay.inputs.clear()
        replay.pages.insert(0, gallery([(12, top + 550, 914, 60)]))
        actions = [f"tap 295 {top + 939}", BACK, SWIPE]
    else:
        assert card.complete and len(card.cover) == 128
        actions = [f"tap 295 {top + 389}", BACK]
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == len(rows()) == 1
    assert replay.inputs == ROUTE + actions + [SWIPE] * 3
    assert rows()[0]["cover"][:5] == [60, 60, 60, 78, 92]


@pytest.mark.parametrize("dy", [612, 613])
def test_run_top_proven_by_swipe(replay, capsys, dy):
    replay.t.add()
    replay.pages = [gallery([(12, 866 - d, 914, 120), (590, 270 - d, 914, 60)]) for d in (0, dy)]
    assert not redroid_run.geometry(replay.pages[0]).cards[-1].complete
    report = batch(replay, capsys, code=int(dy == 613))
    actions = ROUTE + ["tap 873 659", BACK, SWIPE]
    if dy == 613:
        assert report["stop"] == "cut_top" and not report["bottom"]
        assert replay.inputs == actions and report["seen"] == len(rows()) == 1
    else:
        assert report["bottom"] and report["seen"] == len(rows()) == 2
        assert replay.inputs == actions + ["tap 295 643", BACK] + [SWIPE] * 3
        stripe = [120] * 3 + [138, 152, 152, 138] + [120] * 9
        assert rows()[1]["cover"] == stripe * 8
        assert rows()[1]["text"] == rows()[0]["text"]


@pytest.mark.parametrize("change", ["settling", "before_tap"])
def test_run_top_text_change(replay, capsys, change):
    replay.t.add()
    replay.pages = [gallery([(12, 866 - d, 914, 120), (590, 270 - d, 914, 60)]) for d in (0, 612)]
    reads = 0

    def before(command):
        nonlocal reads
        if replay.index and replay.page == LIST and command == "screencap -p":
            reads += 1
            # Only the full text mask sees this pixel between the sparse samples.
            changed = reads == 1 if change == "settling" else reads > 2
            paint(replay.pages[1], (64, 1128, 1, 1, 255 if changed else 15))
        if command == "input tap 295 643":
            assert reads == 5  # Three for stability, then two before opening.

    replay.before = before
    report = batch(replay, capsys, code=int(change == "before_tap"))
    actions = ROUTE + ["tap 873 659", BACK, SWIPE]
    if change == "settling":
        assert report["bottom"] and report["seen"] == len(rows()) == 2
        assert replay.inputs == actions + ["tap 295 643", BACK] + [SWIPE] * 3
    else:
        assert report["stop"] == "lost_overlap" and not report["bottom"]
        assert replay.inputs == actions and report["seen"] == len(rows()) == 1


@pytest.mark.parametrize("height", [914, 915, 916, 917, 960])
@pytest.mark.parametrize("end", [1780, 1781, 1782])
@pytest.mark.parametrize("dy", [546, 564])
def test_run_tall_card(replay, capsys, height, end, dy):
    replay.t.add()
    y = end - height
    cards = [(12, y, height, 120), (590, 270, 918, 60), (590, 1200, 560, 160)]
    replay.pages = [gallery([(x, a - d, h, c) for x, a, h, c in cards]) for d in (0, dy)]
    first, second = map(redroid_run.geometry, replay.pages)
    assert not first.cards[1].complete and first.cards[2].complete
    target = second.cards[1]
    assert target.complete and (target.y, target.end) == (y - dy, end - dy)
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == len(rows()) == 3
    assert rows()[1]["cover"] == target.cover and rows()[1]["text"] == target.text
    actions = [
        "tap 873 661",
        BACK,
        "swipe 584 1450 584 930 900",
        f"tap 295 {(y + end - 136) // 2 - dy}",
        BACK,
        f"tap 873 {1412 - dy}",
        BACK,
    ]
    assert replay.inputs == ROUTE + actions + [SWIPE] * 3


@pytest.mark.parametrize(
    "offset,left,width,height",
    [
        (0, 0, 566, 32),
        (220, 0, 566, 32),
        (532, 0, 566, 32),
        (220, 0, 566, 12),
        (220, 21, 524, 32),
        (220, 42, 524, 32),
    ],
)
def test_run_cover_band(replay, capsys, offset, left, width, height):
    replay.t.add()
    page = gallery([(12, 270, 700, 60), (12, 982, 700, 120)])
    paint(page, (12 + left, 982 + offset, width, height, 237))
    replay.pages = [page]
    layout = redroid_run.geometry(page)
    assert [(c.y, c.end) for c in layout.cards] == [(270, 970), (982, 1682)]
    assert not layout.labels
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == len(rows()) == 2
    assert replay.inputs == ROUTE + ["tap 295 552", BACK, "tap 295 1264", BACK] + [SWIPE] * 3


def test_run_partial_white_strip():
    page = gallery([(12, 270, 700, 60)])
    paint(page, (12, 480, 396, 10, 255), (12, 490, 566, 12, 237))
    [card] = redroid_run.geometry(page).cards
    assert (card.y, card.end) == (270, 970)


@pytest.mark.parametrize("gray_column", [12, 590])
@pytest.mark.parametrize("band", [60, 180])
def test_run_gray_top_on_resume(replay, capsys, gray_column, band):
    replay.t.add()

    def tick(command):
        if command == "screencap -p" and replay.page == LIST:
            replay.pages[0][0] ^= 1  # The status bar can change on a stationary list.

    replay.before = tick
    for y in (270, 982):
        cards = [(x, y, 700, 60 if x == gray_column else 120) for x in (12, 590)]
        if y == 982:
            replay.epoch += 86400
            cards.extend([(12, 270, 700, 30), (590, 270, 700, 180)])
        page = gallery(cards)
        paint(page, (gray_column, y, 566, band, 237))
        replay.pages = [page]
        replay.page = CHAT
        replay.inputs.clear()
        report = batch(replay, capsys)
        assert report["bottom"] and report["seen"] == len(cards)
        assert len(rows()) == len(cards)
    assert replay.inputs == ROUTE + ["tap 295 552", BACK, "tap 873 552", BACK] + [SWIPE] * 3


@pytest.mark.parametrize("case", ["single", "both", "split"])
@pytest.mark.parametrize("band", [60, 90])
def test_run_gray_top_regrouped(replay, capsys, case, band):
    replay.t.add()
    cards = [(12, 270, 700, 60)]
    if case != "single":
        cards.append((590, 270, 700, 120))
    first = gallery(cards)
    if case == "split":
        second = gallery([cards[0], (12, 1040, 700, 120)], [1000])
        taps = ["tap 295 1322", BACK]
    else:
        new = [(12, 270, 700, 30), (590, 270, 700, 180)]
        second = gallery(new + [(x, 982, h, shade) for x, _, h, shade in cards])
        taps = ["tap 295 552", BACK, "tap 873 552", BACK]
    for x in (12, 590) if case == "both" else (12,):
        for page, y in ((first, 270), (second, 270 if case == "split" else 982)):
            paint(page, (x, y, 566, band, 237), (x, y + 300, 566, 100, 210))
    replay.pages = [first]
    assert batch(replay, capsys)["bottom"] and len(rows()) == len(cards)
    replay.epoch += 86400
    replay.page = CHAT
    replay.inputs.clear()
    replay.pages = [second]
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == (2 if case == "split" else len(cards) + 2)
    assert len(rows()) == len(cards) + taps.count(BACK)
    assert replay.inputs == ROUTE + taps + [SWIPE] * 3


def test_run_gray_top_changes_column(replay, capsys):
    replay.t.add()
    first = gallery([(12, 270, 700, 60)])
    second = gallery([(12, 270, 700, 120), (590, 270, 700, 60)])
    for page, x in ((first, 12), (second, 590)):
        paint(page, (x, 270, 540, 90, 237))
    replay.pages = [first]
    assert batch(replay, capsys)["bottom"] and len(rows()) == 1
    replay.epoch += 86400
    replay.page = CHAT
    replay.inputs.clear()
    replay.pages = [second]
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == len(rows()) == 2
    assert replay.inputs == ROUTE + ["tap 295 552", BACK] + [SWIPE] * 3


@pytest.mark.parametrize("gray_column", [12, 590])
def test_run_gray_after_month(replay, capsys, gray_column):
    replay.t.add()
    cards = [(12, 270, 700, 60), (590, 270, 663, 90), (12, 1081, 600, 120), (590, 1081, 600, 150)]
    page = gallery(cards, [1030])
    paint(page, (gray_column, 1081, 566, 32, 237))
    replay.pages = [page]
    layout = redroid_run.geometry(page)
    assert layout.labels == [1030] and layout.fixed == 223
    assert [(c.x, c.y, c.end) for c in layout.cards] == [(x, y, y + h) for x, y, h, _ in cards]
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == len(rows()) == 4
    assert [r["card_date"] for r in rows()] == ["2024-02-01"] * 2 + ["2024-01-01"] * 2
    actions = [
        "tap 295 552",
        BACK,
        "tap 873 533",
        BACK,
        "tap 295 1313",
        BACK,
        "tap 873 1313",
        BACK,
    ]
    assert replay.inputs == ROUTE + actions + [SWIPE] * 3


@pytest.mark.parametrize(
    "height,band,valid",
    [
        (914, 456, True),
        (914, 457, True),
        (914, 458, True),
        (559, 0, False),
        (560, 0, True),
        (960, 0, True),
        (961, 0, False),
    ],
)
def test_run_gray_limits(replay, capsys, height, band, valid):
    replay.t.add()
    page = gallery([(12, 270, height, 60)])
    paint(page, (12, 350, 566, band, 237))
    replay.pages = [page]
    report = batch(replay, capsys, code=int(not valid))
    if valid:
        assert report["bottom"] and report["saved"] == report["seen"] == 1
        assert replay.inputs == ROUTE + [f"tap 295 {202 + height // 2}", BACK] + [SWIPE] * 3
    else:
        assert report["stop"] == "card_layout" and not report["bottom"]
        assert replay.reads[LIST] == 46 and replay.inputs == ROUTE and not BOOK.exists()


def test_run_empty_gallery(replay, capsys):
    replay.pages = [gallery([])]
    report = batch(replay, capsys, code=1)
    assert report["stop"] == "empty_gallery" and not report["bottom"]
    assert replay.inputs == ROUTE and not BOOK.exists()


@pytest.mark.parametrize("offset", [6, 530])
def test_run_gray_side(replay, capsys, offset):
    replay.t.add()
    page = gallery([(12, 270, 914, 60)])
    paint(page, (12 + offset, 300, 18, 457, 237))
    replay.pages = [page]
    report = batch(replay, capsys)
    assert report["bottom"] and report["saved"] == report["seen"] == 1
    assert replay.inputs == ROUTE + ["tap 295 659", BACK] + [SWIPE] * 3


@pytest.mark.parametrize("remaining", [0, 79, 80, 87, 88, 564])
def test_run_short_cover_sample(remaining):
    for x, left in ((12, 13), (590, 590)):
        for y in (270, 845):
            end = y + 700
            panel = end - 136
            page = gallery([(x, y, 700, 65)])
            paint(page, (x, y, 566, 564 - remaining, 237))
            card = redroid_run.Card(x, y, end)
            if remaining <= 88:
                # Different blocks catch a one-pixel shift, a wrong stride or panel bleed.
                for j in range(8):
                    start = panel - 88 + j * 11
                    top = max(start, panel - remaining)
                    for i in range(16):
                        shade = 40 + 16 * j + i
                        paint(page, (left + 20 + 32 * i, top, 32, start + 11 - top, shade))
            assert card.cover_top(page) == panel - remaining
            card.fingerprint(page, panel - remaining)
            if remaining < 88:
                expected = []
                for j in range(8):
                    blank = min(11, max(0, 88 - remaining - j * 11))
                    expected.extend(
                        (237 * blank + (40 + 16 * j + i) * (11 - blank)) // 11 for i in range(16)
                    )
            else:
                # The original algorithm uses the logical column and skips the first 8 rows.
                dy = (remaining - 80) // 8
                start = panel - remaining + 8
                expected = [
                    sum(redroid_run.crop(page, x + 20 + 32 * i, start + j * dy, 32, dy))
                    // (32 * dy)
                    for j in range(8)
                    for i in range(16)
                ]
            assert card.cover == expected and len(card.cover) == 128
            card.measure(page, top_known=False)
            assert not card.complete and card.cover is None
            assert not card.text and not card.other_text


@pytest.mark.parametrize("remaining", [0, 79, 80, 87])
def test_run_short_cover_next_night(replay, capsys, remaining):
    replay.t.add()
    for x, left, neighbor in ((12, 13, 590), (590, 590, 12)):
        page = column_page((x, 270), (neighbor, 270))
        paint(page, (x, 270, 566, 564, 237), (left + 180, 834 - remaining, 32, remaining, 30))
        replay.page = CHAT
        replay.epoch += 86400
        replay.pages = [page]
        replay.inputs.clear()
        report = batch(replay, capsys)
        assert report["bottom"] and report["seen"] == 2
        if x == 12:
            assert replay.inputs == ROUTE + ["tap 295 552", BACK, "tap 873 552", BACK] + [SWIPE] * 3
            original = BOOK.read_bytes()
        else:
            assert report["already_saved"] == 2 and BOOK.read_bytes() == original
            assert replay.inputs == ROUTE + [SWIPE] * 3


@pytest.mark.parametrize("disturbed", [False, True])
def test_run_gray_panel_alignment(disturbed):
    cards = [(12, 270, 560, 60), (12, 842, 700, 237), (590, 270, 914, 120)]
    before = gallery(cards)
    after = gallery([(x, y - 585, h, v) for x, y, h, v in cards])
    paint(before, (12, 842, 566, 564, 237))
    paint(after, (12, 257, 566, 564, 237))
    if disturbed:
        paint(before, (300, 900, 1, 1, 236))
    with pytest.raises(redroid_run.Stop, match="card_layout"):
        redroid_run.geometry(after)
    prior = redroid_run.geometry(before)
    current = redroid_run.geometry(after, aligning=True)
    panel = current.cards[-1]
    assert not panel.complete and not panel.other_text
    if disturbed:
        with pytest.raises(redroid_run.Stop, match="lost_overlap"):
            prior.shift_to(current, swiped=True)
    else:
        assert prior.shift_to(current, swiped=True)[0] == 585
        assert panel.complete and panel.y == 257 and panel.cover == [237] * 128


def test_run_short_new_card_after_swipe(replay, capsys):
    replay.t.add()
    replay.pages = [
        gallery([(590, 270, 914, 65)]),
        gallery([(590, -250, 914, 65), (12, 1260, 519, 120)]),
    ]
    report = batch(replay, capsys, code=1)
    assert report["stop"] == "card_layout" and not report["bottom"]
    assert replay.inputs == ROUTE + ["tap 873 659", BACK, SWIPE]


@pytest.mark.parametrize("x,neighbor", [(12, 590), (590, 12)])
@pytest.mark.parametrize("visible", [53, 595])
@pytest.mark.parametrize("shade", [None, 30, 130])
def test_run_nearly_gray_partial(x, neighbor, visible, shade):
    y = 1780 - visible
    page = gallery([(x, y - 712, 700, 65), (x, y, 914, 237)])
    paint(page, (x, y, 566, visible, 237))
    if shade is None:
        paint(page, (x + 200, y, 1, visible, 235))
    else:
        paint(page, (x + 20, y + 20, 60, 30, shade), (neighbor, y, 566, visible, 100))
    layout = redroid_run.geometry(page)
    assert layout.fixed == 223 and not layout.labels
    _, card = [c for c in layout.cards if c.x == x]
    assert (card.y, card.end) == (y, 1780) and not card.complete
    assert not card.text and not card.other_text and card.cover is None


@pytest.mark.parametrize("x,neighbor", [(12, 590), (590, 12)])
@pytest.mark.parametrize(
    "visible,badge", [(n, False) for n in (1, 49, 50, 53, 595, 685)] + [(53, True)]
)
def test_run_light_cover_scroll(replay, capsys, x, neighbor, visible, badge):
    y = 1780 - visible
    document = visible == 685
    # Keep a textured neighbor across every swipe, including the stationary bottom.
    cards = [(neighbor, 270 + 712 * i, 700, 100 + 30 * i) for i in range(3)]
    if visible < 595:
        cards += [(neighbor, 2406, 700, 190), (x, 270, 700, 35), (x, 982, y - 994, 60)]
        whole = 1040
    else:
        cards.append((x, 270, y - 282, 60))
        whole = 520
    cards.append((x, y, 914, 210 if document else 237))
    replay.pages = []
    # Leave the badge visible when the top of its card scrolls out of view.
    last = y - 247 if badge else whole + 520
    for dy in [*range(0, whole + 1, 520), last]:
        page = gallery([(c, a - dy, h, v) for c, a, h, v in cards])
        start = y - dy
        if document:
            # Right strip: 347/685 visible rows and 348/914 on the full card.
            for offset, a, h in ((6, 0, 44), (6, 700, 3), (530, 0, 347), (530, 700, 1)):
                top = max(254, start + a)
                paint(page, (x + offset, top, 18, min(1780, start + a + h) - top, 237))
        else:
            top = max(254, start)
            paint(page, (x, top, 566, min(1780, start + 778) - top, 237))
            if badge:
                paint(page, (x + 20, start + 20, 60, 30, 30))
        replay.pages.append(page)
    replay.t.add()
    for fresh in (True, False):
        replay.page, replay.index = CHAT, 0
        replay.inputs.clear()
        replay.epoch += 86400
        report = batch(replay, capsys)
        assert report["bottom"] and report["seen"] == len(rows()) == len(cards)
        assert replay.inputs.count(SWIPE) == whole // 520 + 4
        if fresh:
            assert replay.inputs.count(BACK) == len(cards)
            tap = f"tap {x + 283} {y - whole + 389}"
            assert replay.inputs.count(tap) == 1
            assert replay.inputs[: replay.inputs.index(tap)].count(SWIPE) == whole // 520
            if not document and not badge:
                assert sum(r["cover"] == [237] * 128 for r in rows()) == 1
            original = BOOK.read_bytes()
        else:
            assert report["already_saved"] == len(cards) and BOOK.read_bytes() == original
            assert replay.inputs == ROUTE + [SWIPE] * (whole // 520 + 4)


@pytest.mark.parametrize("x", [12, 590])
@pytest.mark.parametrize("month", [False, True])
def test_run_gray_common_top(replay, capsys, x, month):
    y = 1081 if month else 270
    cards = [(12, y, 600, 60), (590, y, 600, 120)]
    if month:
        cards.insert(0, (12, 270, 700, 30))
    page = gallery(cards, [1030] if month else [])
    paint(page, (x, y, 566, 464, 237))
    replay.pages = [page]
    replay.t.add()
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == len(cards)
    assert replay.inputs.count(f"tap {x + 283} {y + 232}") == 1
    [row] = [r for r in rows() if r["cover"] == [237] * 128]
    assert row["card_date"] == ("2024-01-01" if month else "2024-02-01")


@pytest.mark.parametrize(
    "case,x",
    [(case, 12) for case in ("author", "gap11", "gap236", "panel", "13", "700")] + [("panel", 590)],
)
def test_run_light_layout_guards(replay, capsys, case, x):
    cards = [(x, 270, 700, 65)]
    if case in ("gap11", "gap236", "panel"):
        y = {"gap11": 981, "gap236": 982, "panel": 1040}[case]
        cards.append((x, y, 700, 120))
    page = gallery(cards, [1000] if case == "panel" else [])
    reason = "card_layout"
    if case == "author":
        paint(page, (12, 930, 566, 40, 255))
    elif case == "gap236":
        paint(page, (215, 974, 1, 1, 236))
    elif case == "panel":
        paint(page, (x, 834, 566, 136, 65))
    elif case in ("13", "700"):
        paint(page, (587, 254, 1, int(case), 255))
        reason = "column_gap"
    replay.pages = [page]
    report = batch(replay, capsys, code=1)
    assert report["stop"] == reason and not report["bottom"] and not report["seen"]
    assert replay.reads[LIST] == 46 and replay.inputs == replay.events == ROUTE
    assert not BOOK.exists()


def test_run_column_gap_tolerance(replay, capsys):
    paint(replay.pages[0], (580, 1768, 1, 12, 255), (587, 254, 1, 1526, 235))
    replay.t.add()
    report = batch(replay, capsys)
    assert report["bottom"] and report["saved"] == 1
    assert replay.inputs == ROUTE + ["tap 295 552", BACK] + [SWIPE] * 3


@pytest.mark.parametrize("x", [17, 577])
def test_run_partial_gap(replay, capsys, x):
    page = gallery([(12, 270, 700, 60), (12, 982, 700, 120)])
    paint(page, (x, 975, 1, 1, 236))
    replay.pages = [page]
    report = batch(replay, capsys, code=1)
    assert report["stop"] == "card_layout" and not report["bottom"] and replay.inputs == ROUTE


@pytest.mark.parametrize("x", [12, 590])
@pytest.mark.parametrize("gap", [12, 111])
def test_run_clipped_title_panel(x, gap):
    for visible in (1, 5, 9, 10, 11):
        layouts = []
        for end in (804 + visible, 254 + visible):
            labels = [end + 50] if gap == 111 else []
            page = gallery([(x, end - 700, 700, 60), (x, end + gap, 700, 120)], labels)
            layout = redroid_run.geometry(page)
            assert layout.labels == labels
            assert [(c.x, c.y, c.end, c.complete) for c in layout.cards] == [
                (x, 254, end, False),
                (x, end + gap, end + gap + 700, True),
            ]
            layouts.append(layout)
        dy, pairs = layouts[0].shift_to(layouts[1], swiped=True)
        assert dy == 550 and len(pairs) == 2


def test_run_month_label_faint_and_narrow_rows():
    page = gallery([(12, 270, 700, 60), (12, 1081, 600, 120)], [1020])
    # Pale antialiasing and a single dark pixel don't meet the label ink threshold.
    paint(page, (17, 1019, 80, 1, 210), (17, 1040, 1, 1, 130), (17, 1030, 115, 1, 237))
    layout = redroid_run.geometry(page)
    assert layout.labels == [1020]
    assert [(c.y, c.end) for c in layout.cards] == [(270, 970), (1081, 1681)]


@pytest.mark.parametrize("y", [940, 909, 976], ids=["full", "upper-half", "lower-half"])
def test_run_scroll_thumb_gap(y):
    cards = [(590, 270, 700, 60), (590, 982, 700, 120)]
    page = gallery(cards)
    paint(page, (1130, y, 26, 67, 160))
    layout = redroid_run.geometry(page)
    assert [(c.y, c.end, c.complete) for c in layout.cards] == [(270, 970, True), (982, 1682, True)]
    after = redroid_run.geometry(gallery([(590, -280, 700, 60), (590, 432, 700, 120)]))
    assert layout.shift_to(after, swiped=True)[0] == 550

    # The same obstruction elsewhere must not count as a gap.
    for x, edge in [(12, 552), (590, 590), (590, 1125)]:
        page = gallery([(x, 270, 700, 60), (x, 982, 700, 120)])
        paint(page, (edge, y, 26, 67, 160))
        with pytest.raises(redroid_run.Stop, match="card_layout"):
            redroid_run.geometry(page)


@pytest.mark.parametrize("height", [4, 32])
def test_run_gray_band_at_bottom(height):
    before = gallery([(12, 270, 700, 60), (590, 1478, 700, 120)])
    after = gallery([(12, -280, 700, 60), (590, 928, 700, 120)])
    paint(before, (590, 1778, 566, 2, 237))
    paint(after, (590, 1228, 566, height, 237))
    first, second = map(redroid_run.geometry, (before, after))
    clipped = first.cards[-1]
    assert (clipped.y, clipped.end, clipped.complete) == (1478, 1780, False)
    dy, pairs = first.shift_to(second, swiped=True)
    assert dy == 550 and len(pairs) == 2
    whole = second.cards[-1]
    assert (whole.y, whole.end, whole.complete) == (928, 1628, True)


def test_run_only_gray_top_visible_at_bottom():
    before = redroid_run.geometry(gallery([(12, 1052, 700, 60)]))
    page = gallery([(12, 502, 700, 60), (12, 1214, 700, 120)])
    paint(page, (12, 1214, 566, 32, 237))
    after = redroid_run.geometry(page)
    dy, pairs = before.shift_to(after, swiped=True)
    assert dy == 550 and len(pairs) == 1
    assert [(c.y, c.end) for c in after.cards] == [(502, 1202), (1214, 1780)]
    # A newly appeared card with actual content in the overlap cannot be ignored.
    paint(page, (12, 1214, 566, 1, 120))
    with pytest.raises(redroid_run.Stop, match="lost_overlap"):
        before.shift_to(redroid_run.geometry(page), swiped=True)


@pytest.mark.parametrize("y,band", [(804, 0), (790, 0), (504, 300)])
def test_run_gray_band_at_top(y, band):
    cards = [(12, y, 914, 30), (590, 270, 700, 120)]
    if not band:
        cards.append((12, y - 712, 700, 60))
    layouts = []
    for offset in (0, 550):
        page = gallery([(x, a - offset, h, v) for x, a, h, v in cards])
        start = y + band - offset
        paint(page, (12, max(start, 254), 566, min(32, start + 32 - 254), 237))
        # Sampling the same texture from the wrong top changes its fingerprint.
        paint(page, (12, start + 140, 566, 100, 210))
        layouts.append(redroid_run.geometry(page))
    before, after = layouts
    dy, pairs = before.shift_to(after, swiped=True)
    assert dy == 550 and len(pairs) == 2
    card = after.cards[0]
    assert (card.x, card.y, card.end) == (12, 254, y + 914 - 550)
    if y == 804:
        assert card.complete and card.cover == before.cards[-1].cover
    else:
        assert not card.top_known and card.cover is None


@pytest.mark.parametrize("change", ["earlier", "old-pixel", "new-pixel", "text"])
def test_run_gray_top_mismatch(change):
    before = gallery([(12, 98, 700, 60), (12, 810, 700, 30)])
    after = gallery([(12, 260, 700, 30)])
    if change == "earlier":
        paint(after, (12, 259, 566, 1, 30))
    else:
        paint(before, (12, 810, 566, 32, 237))
        paint(after, (12, 260, 566, 32, 237))
        # A single pixel between sparse samples must still veto the correction.
        if change == "old-pixel":
            paint(before, (577, 812, 1, 1, 236))
        elif change == "new-pixel":
            paint(after, (17, 262, 1, 1, 236))
        else:
            paint(after, (64, 925, 1, 1, 255))
    first, second = map(redroid_run.geometry, (before, after))
    with pytest.raises(redroid_run.Stop, match="lost_overlap"):
        first.shift_to(second, swiped=True)


def test_run_gray_top_changed_cover():
    # The true top will be clipped. The changed strip misses the sparse samples.
    before = gallery([(12, 78, 700, 60), (12, 790, 700, 30)])
    after = gallery([(12, 240, 700, 30)])
    paint(before, (12, 790, 566, 32, 237))
    paint(after, (12, 254, 566, 18, 237), (444, 272, 96, 450, 200))
    first, second = map(redroid_run.geometry, (before, after))
    with pytest.raises(redroid_run.Stop, match="lost_overlap"):
        first.shift_to(second, swiped=True)


@pytest.mark.parametrize(
    "dy,top,height,stop",
    [(700, 990, 800, "lost_overlap"), (620, 860, 940, "cut_top"), (690, 935, 880, "lost_overlap")],
)
def test_run_swipe_overlap(replay, capsys, dy, top, height, stop):
    replay.t.add()
    cards = [(12, 270, 700, 60), (590, top, height, 120)]
    taps = ["tap 295 552", BACK]
    if height == 940:
        cards.extend([(590, 270, 578, 90), (12, 982, 700, 150)])
        taps.extend(["tap 873 491", BACK])
    replay.pages = [gallery([(x, y - offset, h, v) for x, y, h, v in cards]) for offset in (0, dy)]
    report = batch(replay, capsys, code=1)
    assert report["stop"] == stop and not report["bottom"]
    assert replay.inputs == ROUTE + taps + [SWIPE]


def test_run_cut_top_other_column(replay, capsys, monkeypatch):
    replay.t.add()
    replay.pages.append(gallery([(590, 270 - 550, 700, 65)]))
    shift = redroid_run.Gallery.shift_to

    def align(layout, new, *, swiped=False):
        # Isolate the walker's column check; alignment normally rejects this move first.
        if swiped and not layout.origin:
            return 550, []
        return shift(layout, new, swiped=swiped)

    monkeypatch.setattr(redroid_run.Gallery, "shift_to", align)
    assert batch(replay, capsys, code=1)["stop"] == "cut_top"
    assert replay.inputs == ROUTE + ["tap 295 552", BACK, SWIPE]


def month_page(cards, labels, offset):
    page = gallery([(x, y - offset, h, shade) for x, y, h, shade in cards])
    paint(page, (17, 223, 115, 18, 237))
    headings = [(223, 129)]
    for shade, y in enumerate(labels, 130):
        y -= offset
        if y <= 223:
            headings = [(223, shade)]
        else:
            if len(headings) == 1:
                headings[0] = (min(223, y - 56), headings[0][1])
            headings.append((y, shade))
    for y, shade in headings:
        top = max(195, y)
        paint(page, (17, top, 115, min(y + 20, 1780) - top, shade))
    return page


def test_run_continuous_scroll_across_months():
    cards = [
        (12, 270, 700, 30),
        (590, 270, 780, 45),
        (12, 982, 914, 60),
        (590, 1062, 861, 75),
        (12, 2034, 700, 90),
        (590, 2034, 914, 105),
        (12, 2746, 914, 120),
        (590, 2960, 700, 135),
        (12, 3771, 914, 150),
        (590, 3771, 700, 165),
        (590, 4483, 914, 180),
        (12, 4697, 700, 195),
    ]
    labels = [1973, 3710]
    prior, previous = None, 0
    for offset in (0, 546, 1100, 1664, 2218, 2770, 3330, 3880):
        layout = redroid_run.geometry(month_page(cards, labels, offset))
        if prior:
            dy, _ = prior.shift_to(layout, swiped=True)
            assert previous + dy == offset
        expected = sorted(
            (max(254, y - offset), x, min(1780, y + h - offset))
            for x, y, h, _ in cards
            if y + h > offset + 254 and y < offset + 1780
        )
        assert [(c.y, c.x, c.end) for c in layout.cards] == expected
        assert layout.labels == [y - offset for y in labels if 254 <= y - offset <= 1760]
        prior, previous = layout, offset


def month_ocr(replay, bad):
    read = replay.read
    readings = []

    def ocr(pgm):
        if not pgm.startswith((b"P5\n170 ", b"P5\n171 ")):
            return read(pgm)
        pixels = pgm.split(b"\n", 3)[-1]
        shades = [shade for shade in range(129, 133) if shade in pixels]
        if len(shades) == 1 and pixels.count(shades[0]) == 115 * 20:
            value = f"2024-0{133 - shades[0]}"
        else:
            value = bad
        readings.append((replay.index, value))
        return value

    replay.read = ocr
    return readings


@pytest.mark.parametrize("y", range(223, 281))
def test_run_month_push(replay, y):
    replay.page = LIST
    replay.pages = [month_page([(12, y + 40, 700, 60)], [y], 0)]
    readings = month_ocr(replay, "garbage" if y % 2 else "2023-11")
    screen = redroid_run.Screen(SimpleNamespace(serial="fake", tablet_date=date(2024, 4, 1)))
    layout, months = screen.gallery()
    assert readings == [(0, "2024-03")] and months == [("2024-03-01", "month")]
    assert not layout.labels


@pytest.mark.parametrize("top,pinned", [(250, 223), (233, 204)])
def test_run_month_dark_clipped_cover(replay, top, pinned):
    replay.page = LIST
    page = gallery([(12, 100, 700, 60)])
    paint(page, (17, 223, 115, 18, 237), (17, pinned, 115, 20, 129), (12, top, 560, 254 - top, 60))
    replay.pages = [page]
    readings = month_ocr(replay, "garbage")
    screen = redroid_run.Screen(SimpleNamespace(serial="fake", tablet_date=date(2024, 4, 1)))
    layout, months = screen.gallery()
    assert layout.fixed == pinned and not layout.cards[0].complete
    assert readings == [(0, "2024-04")] and months == [("2024-04-01", "month")]


def test_run_month_missing_pinned(replay, capsys):
    page = gallery([(12, 360, 700, 60)], [320])
    paint(page, (17, 223, 115, 18, 237))
    replay.pages = [page]
    report = batch(replay, capsys, code=1)
    assert report["stop"] == "month" and not report["bottom"]
    assert replay.inputs == ROUTE and not BOOK.exists()


@pytest.mark.parametrize("cut", [0, 1, 10, 19])
def test_run_month_edges(replay, capsys, cut):
    replay.t.add()
    labels = [1000, 1760 + cut, 2540]
    cards = [(12, y, 700, 60 + 30 * i) for i, y in enumerate([270, 1040, 1820, 2580])]
    replay.pages = [
        month_page(cards, labels, offset) for offset in (0, 430, 746 + cut, 1200, 1526, 1900)
    ]
    if cut == 1:
        paint(replay.pages[0], (17, 1770, 115, 1, 237))
    bad = "garbage" if cut % 2 else "2023-11"
    readings = month_ocr(replay, bad)
    assert batch(replay, capsys)["bottom"]
    assert (0, "2024-02") not in readings and all(m != bad for _, m in readings)
    assert [r["card_date"] for r in rows()] == [f"2024-0{m}-01" for m in (4, 3, 2, 1)]


def test_run_month_empty_section(replay, capsys):
    replay.t.add()
    cards = [(12, 270, 560, 60), (12, 920, 700, 90), (12, 1680, 690, 150)]
    replay.pages = [month_page(cards, [880, 1640], dy) for dy in (0, 600)]
    month_ocr(replay, "garbage")
    read = replay.read

    def obscure(pgm):
        value = read(pgm)
        return "" if replay.index and value == "2024-04" else value

    replay.read = obscure
    assert batch(replay, capsys)["bottom"]
    assert [r["card_date"] for r in rows()] == ["2024-04-01", "2024-03-01", "2024-02-01"]


@pytest.mark.parametrize("left_height,right_height", [(700, 800), (800, 700)])
def test_run_month_assumed_overlap(replay, capsys, left_height, right_height):
    replay.t.add()
    cards = [
        (12, 270, 700, 60),
        (12, 1040, left_height, 90),
        (590, 1040, right_height, 150),
    ]
    replay.pages = [
        gallery([(x, y - dy, h, v) for x, y, h, v in cards], [1000 - dy]) for dy in (0, 550)
    ]
    replay.inline = ""

    def clarify(action):
        if action == SWIPE:
            replay.inline = "2024-01"

    replay.on_input = clarify
    assert batch(replay, capsys)["bottom"]
    january = ("2024-01-01", "month")
    left = ("2024-02-01", "month_assumed") if left_height == 700 else january
    dates = [(r["card_date"], r["date_precision"]) for r in rows()]
    assert dates == [("2024-02-01", "month"), left, january]


@pytest.mark.parametrize("clear", ["2024-01", "2024-02"])
def test_run_month_clear_before_tap(replay, capsys, clear):
    replay.t.add()
    replay.pages = [gallery([(12, 270, 700, 60), (12, 1040, 700, 120)], [1000])]
    replay.inline = ""

    def clarify(command):
        if command == "screencap -p" and replay.inputs[-1:] == [BACK] and replay.reads[LIST] >= 9:
            replay.inline = clear

    replay.before = clarify
    assert batch(replay, capsys)["bottom"]
    first, second = rows()
    assert first["card_date"] == "2024-02-01"
    assert (second["card_date"], second["date_precision"]) == (clear + "-01", "month")
    if clear == "2024-01":
        replay.page, replay.inline = CHAT, ""
        replay.inputs.clear()
        replay.reads.clear()

        def again(command):
            if command == "screencap -p" and replay.reads[LIST] == 3:
                replay.inline = clear

        replay.before = again
        assert batch(replay, capsys)["already_saved"] == 2
        assert replay.inputs == ROUTE + [SWIPE] * 3 and rows() == [first, second]


@pytest.fixture
def run_guide():
    root = Path(__file__).resolve().parents[1]
    guide = root / "docs/redroid-m5.md"
    if not guide.exists() and (root / "PKG-INFO").is_file() and not (root / ".git").exists():
        pytest.skip("The source distribution omits docs/redroid-m5.md")
    return guide.read_text(encoding="utf-8").split("\n## 10.", 1)[1]


def test_run_month_review_guide(run_guide):
    for fields in (
        ("254", "1780", "520", "900", "cut_top"),
        ("566", "237", "12 行", "90%", "标题板"),
        ("560", "960", "白色标题板", "作者", "浅色", "card_layout"),
        ("换列", "一像素", "文字掩模", "封面", "进度"),
        ("平板", "This week", "This month", "6 天", "month_assumed"),
        ("平板", "重新", "month", "tool_error"),
        ("同月", "相邻", "updated_at", "时区"),
        ("转发", "occurrence", "第 2", "第 1"),
        ("items", "reasons", "date_precision", "month_assumed", "first_already_saved"),
    ):
        assert any(all(f in line for f in fields) for line in run_guide.splitlines()), fields
    assert "启动时 Mac" not in run_guide and "报告里看不到" not in run_guide
    assert "456" not in run_guide and "一半" not in run_guide


def test_run_timeout_guide(run_guide):
    terms = ("`timeout`", "限时", "下次运行", "重试")
    assert any(all(term in line for term in terms) for line in run_guide.splitlines())
    for terms in (
        ("标题或作者", "重试一次", "两项", "原位置", "stale_screen", "lost_overlap"),
        ("接管", "首页或会话", "验名", "超时一次就", "stale_screen", "同一命令"),
        ("possible_long", "不减", "净增长", "下次"),
        ("5,000,000", "第二次", "25 秒", "第三次"),
        ("中央画面", "40×40", "平均灰度", "至少 8", "静止", "15 秒", "比对"),
        ("bright_player", "10 秒", "返回", "重试", "失败"),
        ("重开", "过亮", "unexpected_page", "opening", "interrupted"),
        ("压暗", "分享菜单", "返回箭头", "四个控件", "深色或中灰色", "持续过亮", "unexpected_page"),
        ("返回箭头清楚时", "浅色弹层", "仍可能继续处理", "画面中央", "无法识别"),
    ):
        assert any(all(term in line for term in terms) for line in run_guide.splitlines()), terms


@pytest.mark.parametrize(
    "reason,terms",
    [
        ("conflict", ("downloads/", "processed/", ".mp4", "同名目录", "一起移走")),
        (
            "unsupported",
            (
                "哪张原图",
                "微信自行管理缓存",
                "第 9 节",
                "redroid-save",
                "size",
                "hole",
                "no_match",
                "order_unconfirmed",
            ),
        ),
    ],
)
def test_run_recovery_guide(run_guide, reason, terms):
    row = next(line for line in run_guide.splitlines() if line.startswith(f"| `{reason}` |"))
    assert all(term in row for term in terms)


def test_run_month_review_on_resume(replay, capsys):
    replay.t.add()
    replay.pages = [gallery([(12, 270, 700, 60), (12, 1040, 700, 120)], [1000])]
    replay.inline = ""
    assert batch(replay, capsys)["bottom"]
    assert rows()[1]["date_precision"] == "month_assumed"
    replay.page, replay.inline = CHAT, "2024-01"
    replay.inputs.clear()
    report = batch(replay, capsys)
    assert report["items"] == [
        dict(card=2, month="2024-02", reason=r) for r in ("first_already_saved", "month_assumed")
    ]
    assert replay.inputs == ROUTE + [SWIPE] * 3 and len(rows()) == 2


def test_run_month_overlap_before_last(replay, capsys):
    replay.t.add()
    cards = [(12, 270, 700, 60), (12, 1040, 800, 90)]
    replay.pages = [
        gallery([(x, y - dy, h, v) for x, y, h, v in cards], [1000 - dy]) for dy in (0, 550)
    ]

    first = True

    def obscure(command):
        nonlocal first
        if replay.index and command == "screencap -p":
            replay.inline = "2023-11" if first else ""
            first = False

    replay.before = obscure
    assert batch(replay, capsys)["bottom"]
    assert rows()[1]["card_date"] == "2024-01-01"
    assert rows()[1]["date_precision"] == "month_assumed"


@pytest.mark.parametrize("fixed", [True, False])
def test_run_month_conflicting_overlap(replay, capsys, fixed):
    replay.t.add()
    cards = [(12, 270, 758 if fixed else 700, 60), (12, 1040, 700, 90), (590, 1040, 800, 150)]
    replay.pages = [
        gallery([(x, y - dy, h, v) for x, y, h, v in cards], [] if fixed else [1000 - dy])
        for dy in (0, 550)
    ]

    reads = []

    def misread(action):
        if action == SWIPE:
            reads.append(replay.reads[LIST])
            if fixed:
                replay.month = "2023-12"
            else:
                replay.inline = "2023-12"
        elif replay.page == PLAYER and reads:
            reads.append(replay.reads[LIST])

    replay.on_input = misread
    assert batch(replay, capsys)["bottom"]
    confirmed = "2024-02-01" if fixed else "2024-01-01"
    assert [r["card_date"] for r in rows()] == ["2024-02-01", confirmed, confirmed]
    assert rows()[-1]["date_precision"] == "month_assumed"
    assert reads[1] - reads[0] == 6  # Three reads after the swipe and three before the tap.


def test_run_month_conflict_above_clear_section(replay, capsys):
    replay.t.add()
    cards = [(12, 270, 700, 60), (12, 982, 750, 90), (12, 1810, 700, 150)]
    replay.pages = [
        gallery([(x, y - dy, h, v) for x, y, h, v in cards], [1770 - dy]) for dy in (0, 550, 1000)
    ]

    def misread(action):
        if action == SWIPE:
            replay.month = "2023-12"

    replay.on_input = misread
    assert batch(replay, capsys)["bottom"]
    assert [r["card_date"] for r in rows()] == ["2024-02-01"] * 2 + ["2024-01-01"]
    assert rows()[-1]["date_precision"] == "month"


@pytest.mark.parametrize("label", ["2024-02.", "2024-021"])
def test_run_month_first_before_clear_section(replay, capsys, label):
    replay.t.add()
    replay.pages = [gallery([(12, 270, 700, 60), (12, 1040, 700, 120)], [1000])]
    replay.month = label
    if label == "2024-021":
        assert batch(replay, capsys, code=1)["stop"] == "month"
        assert replay.reads[LIST] == 3 and replay.inputs == ROUTE and not BOOK.exists()
    else:
        assert batch(replay, capsys)["bottom"]
        assert [r["card_date"] for r in rows()] == ["2024-02-01", "2024-01-01"]
        assert all(r["date_precision"] == "month" for r in rows())


@pytest.mark.parametrize("bad", ["9096-11", "2096-11"])
def test_run_month_future_first(replay, capsys, bad):
    replay.month = bad
    assert batch(replay, capsys, code=1)["stop"] == "month"
    assert replay.reads[LIST] == 3
    assert replay.inputs == ROUTE and not BOOK.exists()


@pytest.mark.parametrize("clear", [True, False])
def test_run_month_out_of_order(replay, capsys, clear):
    replay.pages = [gallery([(12, 270, 700, 60), (12, 1040, 700, 120)], [1000])]
    replay.t.add()
    replay.inline = "2024-03"

    def correct(command):
        if replay.reads[LIST] == 2 and command == "screencap -p" and clear:
            replay.inline = "2024-01"

    replay.before = correct
    assert batch(replay, capsys)["bottom"]
    assert rows()[1]["card_date"] == ("2024-01-01" if clear else "2024-02-01")
    assert rows()[1]["date_precision"] == ("month" if clear else "month_assumed")


@pytest.mark.parametrize(
    "bad",
    [
        "2024-1I",
        "2024-13",
        "9096-11",
        "2096-11",
        "2024-021",
        "...",
        "Last week",
        "This mnth",
        "This-wk",
    ],
)
@pytest.mark.parametrize("fixed", [True, False])
def test_run_month_ocr(replay, capsys, fixed, bad):
    replay.t.add()
    if fixed:
        cards = [(12, 270, 700, 60), (590, 1100, 800, 120)]
        replay.pages = [gallery([(x, y - dy, h, v) for x, y, h, v in cards]) for dy in (0, 550)]

        def change(action):
            if action == SWIPE:
                replay.month = bad

        replay.on_input = change
    else:
        replay.pages = [gallery([(12, 270, 700, 60), (12, 1040, 700, 120)], [1000])]
        replay.inline = bad
    if bad in ("Last week", "This mnth", "This-wk"):
        report = batch(replay, capsys, code=1)
        assert report["stop"] == "month" and not report["bottom"]
        assert replay.inputs == ROUTE + (["tap 295 552", BACK, SWIPE] if fixed else [])
    else:
        assert batch(replay, capsys)["bottom"]
        assert [r["card_date"] for r in rows()] == ["2024-02-01", "2024-02-01"]
        assert rows()[-1]["date_precision"] == "month_assumed"
        assert replay.reads[LIST] >= 12


@pytest.mark.parametrize("label", ["2024-02.", "  ( 2024-02 )  ", "“2024-02。”"])
def test_run_month_punctuation_walk(replay, capsys, label):
    replay.t.add()
    cards = [(12, 270, 700, 60), (12, 1040, 800, 120)]
    replay.pages = [
        gallery([(x, y - dy, h, v) for x, y, h, v in cards], [1000 - dy]) for dy in (0, 550)
    ]
    replay.month, replay.inline = "2024-03", label
    assert batch(replay, capsys)["bottom"]
    assert [r["card_date"] for r in rows()] == ["2024-03-01", "2024-02-01"]
    assert all(r["date_precision"] == "month" for r in rows())


@pytest.mark.parametrize("label", ["This week", "This month"])
@pytest.mark.parametrize("day", ["2026-12-31", "2027-01-01", "2027-01-06", "2027-01-07"])
def test_run_tablet_date(replay, capsys, label, day):
    replay.epoch = datetime(2027, 1, 1, 1, 25).timestamp()
    replay.tablet_date = day
    replay.month = label
    replay.t.add()

    def before(command):
        if command == "input tap 295 552":
            assert replay.reads[LIST] == 4
            replay.tablet_date = "2027-02-01"

    replay.before = before
    report = batch(replay, capsys)
    assert report["bottom"] and replay.date_reads == [day]
    [row] = rows()
    assumed = label == "This week" and day in ("2027-01-01", "2027-01-06")
    assert row["card_date"] == day[:7] + "-01" and row["night"] == "2026-12-31"
    assert row["date_precision"] == ("month_assumed" if assumed else "month")
    assert report["reasons"] == ({"month_assumed": 1} if assumed else {})


@pytest.mark.parametrize("day", ["", "2027-02-30", "20270101", "2027-1-1", None, "2026-12-31"])
def test_run_tablet_date_guard(replay, capsys, day):
    replay.tablet_date, replay.month = day, "2027-01"
    report = batch(replay, capsys, code=1)
    assert report["stop"] == ("tool_error" if day is None else "month")
    assert not report["bottom"] and not BOOK.exists()
    assert replay.inputs == ROUTE and replay.events == ROUTE


@pytest.mark.parametrize("label", ["This week", "This month"])
@pytest.mark.parametrize("month,day", [("2026-11", "2026-12-07"), ("2026-12", "2027-01-07")])
def test_run_month_rollover(replay, capsys, label, month, day):
    replay.month = label
    replay.tablet_date = month + "-28"
    replay.epoch = datetime.fromisoformat(month + "-28T18:00").timestamp()
    replay.t.add()
    assert batch(replay, capsys)["bottom"]
    assert rows()[0]["card_date"] == month + "-01"
    original = BOOK.read_bytes()
    replay.page, replay.tablet_date = CHAT, day
    replay.inputs.clear()
    used = redroid_run.Journal(batch_args()).used()
    report = batch(replay, capsys)
    assert report["already_saved"] == report["seen"] == 1
    assert report["items"] == [dict(card=1, month=month, reason="month_assumed")]
    assert replay.inputs == ROUTE + [SWIPE] * 3 and BOOK.read_bytes() == original
    assert redroid_run.Journal(batch_args()).used() == used == 1


def historical_card(replay, capsys):
    replay.t.add()
    replay.epoch = datetime(2027, 1, 5, 18).timestamp()
    replay.tablet_date, replay.month = "2027-01-05", "2026-12"
    assert batch(replay, capsys)["saved"] == 1
    replay.page, replay.month = CHAT, "2027-01"
    replay.inputs.clear()
    replay.events.clear()
    replay.reads.clear()
    [row] = rows()
    return row


def write_history(*entries):
    BOOK.write_text("".join(json.dumps(row) + "\n" for row in entries))


def column_page(*positions):
    # The measured cards start at 13 and 590, one pixel off the left crop only.
    page = gallery([])
    for x, y in positions:
        left = 13 if x == 12 else 590
        paint(
            page,
            (left, y, 565, 564, 65),
            (left + 130, y, 100, 564, 97),
            (left, y + 564, 565, 136, 255),
            (left + 62, y + 575, 200, 25, 90),
            (left + 62, y + 660, 100, 20, 15),
        )
    return page


@pytest.mark.parametrize("x,other", [(12, 590), (590, 12)])
@pytest.mark.parametrize(
    "status", ["saved", "already_saved", "private", "expired", "removed", "size"]
)
def test_run_column_resume(replay, capsys, x, other, status):
    first, second = column_page((x, 270)), column_page((other, 270))

    def mask(page, start):
        return redroid_run.crop(page, start, 834, 480, 130).translate(redroid_run.BLACK)

    original = mask(first, x + 52)
    assert original != mask(second, other + 52)
    assert original == mask(second, other + (51 if other == 590 else 53))
    replay.pages = [first]
    old = historical_card(replay, capsys)
    assert old["text"] == hashlib.sha256(original).hexdigest()
    assert old["attempts"] == old["occurrence"] == 1
    for field in redroid.SHARE_FIELDS:
        old.pop(field, None)
    if status in ("saved", "already_saved"):
        old.update(status=status)
    else:
        old.update(status="failed" if status == "size" else "skipped", reason=status, sha256=None)
    write_history(old)
    prior = BOOK.read_bytes()
    replay.page, replay.month = CHAT, "2026-12"
    replay.epoch += 86400
    replay.pages = [second]
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == 1
    retry = status == "size"
    tap = f"tap {other + 283} 552"
    assert replay.inputs == ROUTE + ([tap, BACK] if retry else []) + [SWIPE] * 3
    assert replay.events == ROUTE + (["stamp", tap, BACK] if retry else []) + [SWIPE] * 3
    book = redroid_run.Journal(batch_args())
    assert book.used() == int(retry)
    [row] = book.rows
    assert row["attempts"] == 1 + retry and row["occurrence"] == 1
    assert row["text"] == old["text"] and row["cover"] == old["cover"]
    if not retry:
        assert BOOK.read_bytes() == prior
    if old["status"] == "skipped":
        assert report["skipped"] == 1 and report["reasons"] == {status: 1}
    else:
        assert report["already_saved"] == 1 and not report["reasons"]
        assert row["status"] == ("already_saved" if retry else status)


@pytest.mark.parametrize("reverse", [False, True])
def test_run_column_adjacent(replay, capsys, reverse):
    replay.pages = [column_page((12, 270))]
    old = historical_card(replay, capsys)
    if reverse:
        old.update(
            card_date="2027-01-01",
            updated_at="2027-01-01T00:01:00+14:00",
            status="skipped",
            reason="expired",
            sha256=None,
        )
        write_history(old)
    replay.month = "2026-12" if reverse else "This week"
    replay.pages = [column_page((590, 270))]
    original = BOOK.read_bytes()
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == 1
    assert report["skipped" if reverse else "already_saved"] == 1
    reasons = ["expired", "month_assumed"] if reverse else ["month_assumed"]
    assert report["items"] == [dict(card=1, month=old["card_date"][:7], reason=r) for r in reasons]
    assert replay.events == ROUTE + [SWIPE] * 3 and BOOK.read_bytes() == original
    replay.page = CHAT
    replay.inputs.clear()
    replay.pages = [column_page((590, 270), (590, 982))]
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == 2
    assert replay.inputs == ROUTE + ["tap 873 1264", BACK] + [SWIPE] * 3
    first, second = rows()
    assert first == old and second["card_date"] == ("2026-12-01" if reverse else "2027-01-01")
    assert second["occurrence"] == second["attempts"] == 1


def test_run_column_takeover(replay, capsys):
    source = replay.t.add()
    replay.pages = [column_page((12, 270))]
    pair = column_page((12, 270), (590, 270))
    paint(pair, (220, 890, 55, 20, 15))
    reads = []

    def take(action):
        if action == BACK and replay.inputs.count(BACK) == 1:
            replay.page = CHAT
            replay.pages = [pair]
            source.write_bytes(clip(b"second"))
        if replay.page == LIST and action == ROUTE[-1]:
            reads.append(replay.reads[LIST])
        if replay.page == PLAYER:
            assert replay.reads[LIST] >= reads[-1] + 4

    replay.on_input = take
    report = batch(replay, capsys)
    assert report["bottom"] and report["saved"] == report["seen"] == 2
    assert not report["reasons"] and not report["items"]
    assert replay.events == (ROUTE + ["stamp", "tap 295 552", BACK]) * 2 + [SWIPE] * 3
    assert replay.peak <= 5 and replay.active == 0
    first, second = rows()
    assert first["text"] != second["text"] and first["sha256"] != second["sha256"]
    assert first["attempts"] == second["attempts"] == 1
    assert redroid_run.Journal(batch_args()).used() == 2


@pytest.mark.parametrize("case", ["text", "1535", "1536", "missing"])
def test_run_column_guards(replay, capsys, case):
    replay.pages = [column_page((12, 270))]
    old = historical_card(replay, capsys)
    replay.month = "2026-12"
    page = column_page((590, 270))
    [card] = redroid_run.geometry(page).cards
    if case == "text":
        paint(page, (800, 890, 55, 20, 15))
    elif case == "missing":
        next(Path("download").glob("*.mp4")).rename("elsewhere.mp4")
    else:
        old["cover"] = [v + 12 for v in card.cover]
        old["cover"][0] -= int(case == "1535")
        write_history(old)
    replay.pages = [page]
    report = batch(replay, capsys, code=int(case == "missing"))
    if case == "missing":
        assert report["stop"] == "conflict" and not report["seen"] and replay.events == ROUTE
        return
    reuse = case == "1535"
    assert report["bottom"] and report["already_saved"] == 1
    assert replay.inputs == ROUTE + ([] if reuse else ["tap 873 552", BACK]) + [SWIPE] * 3
    assert rows()[0] == old and len(rows()) == (1 if reuse else 2)
    assert "group_grew" not in report["reasons"]


@pytest.mark.parametrize("columns", [(12, 12), (12, 590), (590, 590)])
def test_run_column_two_positions(replay, capsys, columns):
    replay.t.add()
    a, b = columns
    y = 982 if a == b else 270
    replay.pages = [column_page((a, 270), (b, y))]
    report = batch(replay, capsys)
    assert report["bottom"] and report["saved"] == report["already_saved"] == 1
    taps = [f"tap {a + 283} 552", BACK, f"tap {b + 283} {y + 282}", BACK]
    assert replay.inputs == ROUTE + taps + [SWIPE] * 3
    first, second = rows()
    assert first["sha256"] == second["sha256"] and len(logs()) == 1
    assert (first["occurrence"], second["occurrence"]) == (1, 2 if a == b else 1)
    assert report["reasons"] == {"first_already_saved": 1}
    original = BOOK.read_bytes()
    replay.page = CHAT
    replay.epoch += 86400
    replay.events.clear()
    opposite = {12: 590, 590: 12}
    replay.pages = [column_page((opposite[a], 270), (opposite[b], y))]
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == report["already_saved"] == 2
    assert replay.events == ROUTE + [SWIPE] * 3 and BOOK.read_bytes() == original
    assert "group_grew" not in report["reasons"]
    book = redroid_run.Journal(batch_args())
    assert not book.used() and book.rows == [first, second]


@pytest.mark.parametrize("adjacent", [False, True])
@pytest.mark.parametrize("distance", [0, 57])
def test_run_column_tied_ordinals(replay, capsys, adjacent, distance):
    replay.pages = [column_page((590, 270))]
    right = historical_card(replay, capsys)
    replay.month = "This week" if adjacent else "2026-12"
    pair = column_page((12, 270), (590, 270))
    card, other = redroid_run.geometry(pair).cards
    cover = right["cover"].copy()
    cover[0] += distance
    left = dict(right, text=card.text, cover=cover)
    assert left["text"] != right["text"] == other.text
    write_history(right, left)
    original = BOOK.read_bytes()
    replay.pages = [pair]
    run = redroid_run.Run(batch_args())
    run.book = redroid_run.Journal(run.args)
    run.assigned = {}
    card.month = "2027-01-01" if adjacent else "2026-12-01"
    card.precision = "month_assumed" if adjacent else "month"
    for row in run.book.rows:
        assert run.identify(card) is run.identify(card) is row
        run.assigned[id(row)] = row
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == report["already_saved"] == 2
    assert replay.events == ROUTE + [SWIPE] * 3 and BOOK.read_bytes() == original
    assert report["reasons"] == ({"month_assumed": 2} if adjacent else {})
    if adjacent:
        assert [item["month"] for item in report["items"]] == ["2026-12"] * 2
        return
    replay.pages = [column_page((12, 270), (590, 270), (12, 982))]
    for grow in (True, False):
        replay.page = CHAT
        replay.events.clear()
        report = batch(replay, capsys)
        assert report["bottom"] and report["seen"] == report["already_saved"] == 3
        assert report["reasons"]["group_grew"] == 3
        assert report["reasons"].get("first_already_saved", 0) == int(grow)
        taps = ["stamp", "tap 295 1264", BACK] if grow else []
        assert replay.events == ROUTE + taps + [SWIPE] * 3
        book = redroid_run.Journal(batch_args())
        assert [(r["text"], r["occurrence"]) for r in book.rows] == [
            (right["text"], 1),
            (left["text"], 1),
            (left["text"], 2),
        ]
        assert all(r["review"] == "group_grew" and r["attempts"] == 1 for r in book.rows)
    write_history(right, left, dict(book.rows[-1], occurrence=3))
    with pytest.raises(redroid_run.Stop, match="conflict"):
        redroid_run.Journal(batch_args())


@pytest.mark.parametrize("adjacent", [False, True])
def test_run_column_ordinal_priority(replay, capsys, adjacent):
    replay.pages = [column_page((590, 270))]
    right = historical_card(replay, capsys)
    replay.pages = [column_page((12, 270), (590, 270))]
    left = redroid_run.geometry(replay.pages[0]).cards[0]
    failed = dict(right, status="failed", reason="size", sha256=None)
    saved = dict(right, occurrence=2)
    skipped = dict(right, text=left.text, status="skipped", reason="removed", sha256=None)
    write_history(failed, saved, skipped)
    replay.month = "This week" if adjacent else "2026-12"
    report = batch(replay, capsys)
    assert report["bottom"] and report["already_saved"] == report["skipped"] == 1
    assert [i["card"] for i in report["items"] if i["reason"] == "removed"] == [
        1 if adjacent else 2
    ]
    taps = [] if adjacent else ["stamp", "tap 295 552", BACK]
    assert replay.events == ROUTE + taps + [SWIPE] * 3
    first, second, third = redroid_run.Journal(batch_args()).rows
    assert second == saved and third == skipped
    assert first["text"] == right["text"] and first["attempts"] == (1 if adjacent else 2)


@pytest.mark.parametrize("case", ["same_month", "adjacent", "three_firsts", "two_seconds"])
def test_run_column_nontransitive(replay, capsys, case):
    replay.pages = [column_page((12, 270))]
    old = historical_card(replay, capsys)
    adjacent = case == "adjacent"
    replay.month = "This week" if adjacent else "2026-12"
    replay.pages = [column_page((590, 270))]
    [card] = redroid_run.geometry(replay.pages[0]).cards
    low = dict(old, cover=[v - 10 for v in card.cover])
    high = dict(old, text=card.text, cover=[v + 10 for v in card.cover])
    if case == "three_firsts":
        history = [dict(old, text=card.text, cover=card.cover), low, dict(high, text=old["text"])]
    elif case == "two_seconds":
        # Each 2 has just one similar predecessor, so both ordinals load.
        history = [
            dict(old, cover=[v - 20 for v in card.cover]),
            dict(low, occurrence=2),
            dict(old, cover=card.cover, occurrence=2),
        ]
    else:
        history = [low, high]
    write_history(*history)
    assert redroid_run.Journal(batch_args()).rows == history
    report = batch(replay, capsys, code=int(not adjacent))
    if adjacent:
        assert report["bottom"] and report["already_saved"] == 1 and len(rows()) == 3
        assert replay.inputs == ROUTE + ["tap 873 552", BACK] + [SWIPE] * 3
    else:
        assert report["stop"] == "duplicate" and not report["bottom"] and not report["seen"]
        assert rows() == history and replay.events == ROUTE


@pytest.mark.parametrize("status", ["saved", "already_saved", "private", "expired", "removed"])
@pytest.mark.parametrize("case", ["reverse", "historical", "current"])
def test_run_adjacent_month(replay, capsys, case, status):
    old = historical_card(replay, capsys)
    if case == "reverse":
        replay.month = "2026-12"
        old.update(card_date="2027-01-01", updated_at="2027-01-01T00:01:00+14:00")
    elif case == "historical":
        old.update(date_precision="month_assumed")
    else:
        replay.month = "This week"
    if status in ("saved", "already_saved"):
        old.update(status=status)
        reasons = ["month_assumed"]
    else:
        old.update(status="skipped", reason=status, sha256=None, kind=None, duration_s=None)
        reasons = [status, "month_assumed"]
    write_history(old)
    original = BOOK.read_bytes()
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == 1
    assert report["already_saved" if len(reasons) == 1 else "skipped"] == 1
    assert report["items"] == [dict(card=1, month=old["card_date"][:7], reason=r) for r in reasons]
    assert report["reasons"] == Counter(reasons)
    assert replay.events == ROUTE + [SWIPE] * 3 and BOOK.read_bytes() == original
    assert redroid_run.Journal(batch_args()).used() == 1


def test_run_adjacent_missing_video(replay, capsys):
    old = historical_card(replay, capsys)
    write_history(dict(old, date_precision="month_assumed"))
    next(Path("download").glob("*.mp4")).rename("elsewhere.mp4")
    report = batch(replay, capsys, code=1)
    assert report["stop"] == "conflict" and not report["bottom"]
    assert replay.events == ROUTE and not report["seen"]


def test_run_precision_before_tap(replay, capsys):
    old = historical_card(replay, capsys)

    def change(command):
        if command == "screencap -p" and replay.reads[LIST] == 2:
            replay.month = "This week"

    replay.before = change
    report = batch(replay, capsys)
    assert report["already_saved"] == 1 and report["reasons"] == {"month_assumed": 1}
    assert rows() == [old] and replay.events == ROUTE + [SWIPE] * 3


@pytest.mark.parametrize(
    "case",
    [
        "certain",
        "two_months",
        "conversation",
        "text",
        "distance",
        "opening",
        "failed",
        "possible_long",
        "too_long",
        "ambiguous",
        "ambiguous_ordinals",
        "tied_covers",
        "same_failed",
        "same_saved",
    ],
)
def test_run_adjacent_month_guards(replay, capsys, case):
    old = historical_card(replay, capsys)
    if case != "certain":
        old["date_precision"] = "month_assumed"
    if case == "two_months":
        old["card_date"] = "2026-11-01"
    if case in ("conversation", "text"):
        old[case] = "1" * 64
    if case == "distance":
        old["cover"] = [v + 12 for v in old["cover"]]
    if case in ("opening", "failed"):
        old.update(status=case, sha256=None, reason="size" if case == "failed" else None)
    if case in ("possible_long", "too_long"):
        old.update(status="skipped", reason=case, review=case, sha256=None, duration_s=2400)
    entries = [old]
    if case == "ambiguous":
        entries.append(dict(old, card_date="2027-02-01"))
    if case == "ambiguous_ordinals":
        other = dict(old, card_date="2027-02-01")
        entries.append(dict(other, status="failed", sha256=None, reason="hole"))
        entries.append(dict(other, occurrence=2))
    if case == "tied_covers":
        entries.append(dict(old, cover=[v + 10 for v in old["cover"]]))
        old["cover"] = [v - 10 for v in old["cover"]]
    if case.startswith("same"):
        same = dict(old, card_date="2027-01-01", date_precision="month")
        if case == "same_failed":
            same.update(status="failed", reason="hole", sha256=None)
        entries.append(same)
    write_history(*entries)
    replay.t.links.clear()
    replay.t.add("new", clip(b"new"))
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == 1
    if case == "same_saved":
        assert replay.events == ROUTE + [SWIPE] * 3 and rows() == entries
        assert report["items"] == [dict(card=1, month="2027-01", reason="month_assumed")]
        return
    assert report["saved"] == 1
    assert replay.events == ROUTE + ["stamp", "tap 295 552", BACK] + [SWIPE] * 3
    assert rows()[:-1] == (entries[:1] if case == "same_failed" else entries)
    new = rows()[-1]
    assert new["attempts"] == (2 if case == "same_failed" else 1)
    assert new["occurrence"] == 1 and new["card_date"] == "2027-01-01"
    assert len(list(Path("download").glob("2027-01-01-*.mp4"))) == 1


def test_run_adjacent_used_once(replay, capsys):
    old = historical_card(replay, capsys)
    replay.month = "This week"
    replay.pages = [gallery([(12, 270, 700, 65), (590, 270, 700, 65)])]
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == 2
    assert replay.inputs == ROUTE + ["tap 873 552", BACK] + [SWIPE] * 3
    first, second = rows()
    assert first == old and second["card_date"] == "2027-01-01"


def test_run_forwarded_again(replay, capsys):
    old = historical_card(replay, capsys)
    write_history(dict(old, updated_at="2026-12-31T23:59:00-10:00"))
    replay.pages = [gallery([(12, 270, 700, 60), (590, 1040, 700, 65)], [1000])]
    replay.inline = "2026-12"
    for first in (True, False):
        replay.page = CHAT
        replay.inputs.clear()
        report = batch(replay, capsys)
        assert report["bottom"] and report["seen"] == report["already_saved"] == 2
        assert replay.inputs == ROUTE + (["tap 873 1322", BACK] if first else []) + [SWIPE] * 3
        assert [r["occurrence"] for r in rows()] == [1, 2]
        assert [r["card_date"] for r in rows()] == ["2026-12-01"] * 2
        assert rows()[0]["sha256"] == rows()[1]["sha256"] and len(logs()) == 1
        assert report["reasons"]["group_grew"] == 2 and report["reasons"]["month_assumed"] == 1
        if first:
            assert report["reasons"]["first_already_saved"] == 1
    replay.page, replay.month = CHAT, replay.inline
    replay.inputs.clear()
    replay.pages = [gallery([(12, 270, 700, 65)])]
    original = BOOK.read_bytes()
    report = batch(replay, capsys)
    assert report["seen"] == report["already_saved"] == 1
    assert replay.inputs == ROUTE + [SWIPE] * 3 and BOOK.read_bytes() == original
    assert report["reasons"] == {"group_grew": 1, "month_assumed": 1}


def test_run_borrow_second_occurrence(replay, capsys):
    old = historical_card(replay, capsys)
    failed = dict(old, status="failed", sha256=None, reason="hole")
    saved = dict(old, occurrence=2, date_precision="month_assumed")
    write_history(failed, saved)
    replay.pages = [gallery([(12, 270, 700, 60), (590, 1040, 700, 65)], [1000])]
    replay.inline = "2026-12"
    report = batch(replay, capsys)
    assert report["seen"] == report["already_saved"] == 2
    assert replay.inputs == ROUTE + ["tap 873 1322", BACK] + [SWIPE] * 3
    first, second = rows()
    assert first["occurrence"] == 1 and first["attempts"] == 2 and second == saved
    assert report["items"] == [dict(card=1, month="2026-12", reason="month_assumed")]


@pytest.mark.parametrize("notice,reason", [("Expired", "expired"), ("", "no_active_media")])
def test_run_uncertain_result(replay, capsys, notice, reason):
    replay.tablet_date, replay.month = "2027-01-06", "This week"
    replay.notice = notice
    report = batch(replay, capsys)
    assert report["seen"] == report["skipped" if notice else "failed"] == 1
    assert report["reasons"] == {reason: 1, "month_assumed": 1}
    assert report["items"] == [
        dict(card=1, month="2027-01", reason=r) for r in (reason, "month_assumed")
    ]
    [row] = rows()
    assert row["date_precision"] == "month_assumed"
    assert row["reason"] == reason and row["review"] is None


def test_run_month_takeover(replay, capsys):
    replay.t.add()
    replay.epoch = datetime(2026, 12, 31, 23, 55).timestamp()
    replay.month, replay.tablet_date = "This month", "2026-12-31"

    def takeover(action):
        if action == BACK and replay.inputs.count(BACK) == 1:
            replay.page, replay.tablet_date = CHAT, "2027-01-01"

    replay.on_input = takeover
    report = batch(replay, capsys)
    assert replay.date_reads == ["2026-12-31", "2027-01-01"]
    assert replay.inputs == ROUTE + ["tap 295 552", BACK] + ROUTE + [SWIPE] * 3
    assert report["saved"] == report["seen"] == len(rows()) == rows()[0]["attempts"] == 1
    assert report["items"] == [dict(card=1, month="2026-12", reason="month_assumed")]


def test_run_legacy_months(replay, capsys):
    old = historical_card(replay, capsys)
    entries = []
    for month, count in (("2026-12", 13), ("2027-01", 50)):
        for index in range(count):
            text = old["text"] if index == 0 else f"{index:064x}"
            if month == "2026-12" and index == 12:
                text = "a" * 64
            row = dict(old, text=text, card_date=month + "-01")
            if month == "2027-01" and index >= 31:
                row.update(status="failed", reason="size", sha256=None)
            entries.append(row)
    write_history(*entries)
    report = batch(replay, capsys)
    assert report["already_saved"] == 1 and replay.events == ROUTE + [SWIPE] * 3
    assert report["items"] == [dict(card=1, month="2027-01", reason="month_assumed")]
    assert rows() == entries


def test_run_month_must_repeat(replay, capsys):
    replay.t.add()

    def misread(command):
        if command == "screencap -p":
            replay.month = "2024-01" if replay.reads[LIST] == 1 else "2024-02"

    replay.before = misread
    assert batch(replay, capsys)["bottom"]
    assert rows()[0]["card_date"] == "2024-02-01"


def test_run_month_single_clear_read(replay, capsys):
    replay.t.add()

    def obscure(command):
        if command == "screencap -p" and replay.reads[LIST]:
            replay.month = "2024-XX"

    replay.before = obscure
    assert batch(replay, capsys)["bottom"]
    [row] = rows()
    assert (row["card_date"], row["date_precision"]) == ("2024-02-01", "month_assumed")


@pytest.mark.parametrize(
    "arrive,shade", [("open", 255), ("swipe", 255), ("during_wait", 255), ("during_wait", 247)]
)
def test_run_late_cover(replay, capsys, arrive, shade):
    replay.t.add()
    cards = [(12, 270, 700, 60), (590, 270, 700, 90), (12, 1100, 800, 150)]
    page = gallery(cards, [1050])
    waiting = page.copy()
    paint(waiting, (12, 1100, 560, 664, shade))
    partial = redroid_run.geometry(waiting).cards[-1]
    assert (partial.x, partial.y, partial.end) == (12, 1100, 1780)
    assert partial.plain and not partial.complete
    replay.pages = [waiting, gallery([(x, y - 550, h, v) for x, y, h, v in cards], [500])]
    taps = []

    def load(command):
        if arrive == "during_wait" and replay.t.now >= 9 and replay.pages[0] is waiting:
            assert replay.reads[LIST] >= 2 and SWIPE not in replay.inputs
            replay.pages[0] = page
        if command.startswith("input tap") and replay.page == LIST:
            taps.append(replay.t.now)
            if arrive == "open":
                replay.pages[0] = page

    replay.before = load
    report = batch(replay, capsys, "--min-pause", "0", "--max-pause", "0")
    assert report["stop"] == "bottom" and report["bottom"] and report["seen"] == 3
    assert (10 <= taps[0] < 18) if arrive == "during_wait" else (18 <= taps[0] <= 20)
    assert taps[1] - taps[0] < 50


@pytest.mark.parametrize("arrive", [False, True])
def test_run_plain_black(replay, capsys, arrive):
    replay.t.add()
    cards = [(12, 270, 700, 60), (590, 270, 700, 100), (12, 982, 700, 140)]
    page = gallery(cards)
    plain = page.copy()
    paint(plain, (590, 270, 560, 564, 0))
    replay.pages = [plain]

    def load(action):
        if replay.page == PLAYER and arrive:
            replay.pages[0] = page

    replay.on_input = load
    report = batch(replay, capsys, "--min-pause", "0", "--max-pause", "0")
    assert report["bottom"] and report["seen"] == 3
    assert replay.inputs.count(BACK) == 3 and 16 <= replay.reads[LIST] < 40


@pytest.mark.parametrize("shade", [0, 255])
def test_run_edge_strip(replay, capsys, shade):
    replay.t.add()
    cards = [(12, 270, 700, 60), (12, 1740, 700, 140)]
    replay.pages = []
    for dy in (0, 550, 900):
        page = gallery([(x, y - dy, h, v) for x, y, h, v in cards], [1690 - dy])
        paint(page, (12, 1740 - dy, 560, 40, shade))
        replay.pages.append(page)
    assert batch(replay, capsys)["seen"] == 2


@pytest.mark.parametrize("case", ["single", "late", "mixed", "swipe"])
def test_run_plain_screen(replay, capsys, case):
    replay.t.add()
    cards = [(12, 270, 700, 255)]
    if case != "single":
        cards.append((590, 270, 700, 255))
    replay.pages = [gallery(cards)]
    late = case in ("late", "mixed")
    if case == "mixed":
        paint(replay.pages[0], (590, 270, 560, 564, 0))
    if case == "swipe":
        replay.pages.append(gallery([(x, y - 550, h, v) for x, y, h, v in cards]))
    taps = []
    loaded = gallery([(12, 270, 700, 60), (590, 270, 700, 110)])

    def load(command):
        if late and replay.t.now >= 44:
            replay.pages[0] = loaded
        if replay.page == LIST and command.startswith("input tap"):
            taps.append(replay.t.now)

    replay.before = load
    report = batch(replay, capsys)
    assert report["seen"] == len(taps) == len(cards) == len(rows())
    assert report["stop"] == "bottom" and report["bottom"]
    assert 18 <= taps[0] <= 20
    if late:
        assert taps[1] > 44
    else:
        actions = ["tap 295 552", BACK]
        if case == "swipe":
            actions.extend(["tap 873 552", BACK, SWIPE])
        assert replay.inputs == ROUTE + actions + [SWIPE] * 3


def plain_gallery(cards, offset=0, *, badge=False, loaded=()):
    # The last field identifies a title, so its strokes move with the card.
    page = gallery([(x, y - offset, h, 65) for x, y, h, _ in cards])
    for x, y, h, title in cards:
        top = max(254, y - offset)
        panel = y - offset + h - 136
        if title not in loaded and top < min(panel, 1780):
            paint(page, (x, top, 566, min(panel, 1780) - top, 247))
            if badge and top <= panel - 10 and panel <= 1780:
                paint(page, (x + 490, panel - 10, 18, 3, 30))
        if top <= panel + 10 and panel + 136 <= 1780:
            paint(page, (x + 180 + 20 * title, panel + 10, 10, 25, 15))
    return page


@pytest.mark.parametrize("dy", [544, 547, 551])
def test_run_plain_clipped(replay, capsys, dy):
    cards = [(12, 270, 700, 1), (590, 270, 700, 2)]
    replay.pages = [plain_gallery(cards, offset, badge=True) for offset in (0, dy)]
    before, after = map(redroid_run.geometry, replay.pages)
    assert all(c.complete and c.plain for c in before.cards)
    # The small badge misses the whole-card grid but hits the clipped sample.
    assert all(not c.top_known and not c.plain and not c.text for c in after.cards)
    assert before.shift_to(after, swiped=True)[0] == dy
    replay.t.add()
    report = batch(replay, capsys)
    assert report["stop"] == "bottom" and report["bottom"] and report["seen"] == 2
    assert [r["text"] for r in rows()] == [c.text for c in before.cards]
    assert replay.inputs == ROUTE + ["tap 295 552", BACK, "tap 873 552", BACK] + [SWIPE] * 4


@pytest.mark.parametrize(
    "top,dy,loaded,tap", [(270, 580, (), 552), (820, 550, (), 1102), (820, 550, (1,), 1102)]
)
def test_run_plain_one_title(replay, capsys, top, dy, loaded, tap):
    # At 580 the panel starts exactly at the first visible row.
    cards = [(12, top, 700, 1)]
    replay.pages = [plain_gallery(cards), plain_gallery(cards, dy, loaded=loaded)]
    before, after = map(redroid_run.geometry, replay.pages)
    assert before.cards[0].plain and after.cards[0].complete == (top == 820)
    if loaded:
        assert not after.cards[0].plain
    assert before.shift_to(after, swiped=True)[0] == dy
    replay.t.add()
    report = batch(replay, capsys)
    assert report["stop"] == "bottom" and report["bottom"] and report["seen"] == 1
    [row] = rows()
    assert row["attempts"] == 1 and row["cover"] == [247] * 128
    assert replay.inputs == ROUTE + [f"tap 295 {tap}", BACK] + [SWIPE] * 4


def test_run_plain_consecutive_swipes(replay, capsys):
    cards = [(12, 270 + 772 * i, 760, i) for i in range(4)]
    replay.pages = [plain_gallery(cards, offset) for offset in (0, 544, 1091, 1642)]
    layouts = list(map(redroid_run.geometry, replay.pages))
    for i, dy in enumerate((544, 547, 551)):
        assert layouts[i].shift_to(layouts[i + 1], swiped=True)[0] == dy
    replay.t.add()
    report = batch(replay, capsys)
    assert report["stop"] == "bottom" and report["bottom"] and report["seen"] == 4
    assert [r["text"] for r in rows()] == [c.text for g in layouts for c in g.cards if c.complete]
    actions = ["tap 295 582", BACK, SWIPE, "tap 295 810", BACK, SWIPE]
    actions.extend(["tap 295 1035", BACK, SWIPE, "tap 295 1256", BACK])
    assert replay.inputs == ROUTE + actions + [SWIPE] * 3


@pytest.mark.parametrize("duration", [20, None])
def test_run_plain_after_return(replay, capsys, duration):
    replay.t.add()
    loaded = gallery([(12, 270, 700, 60), (590, 270, 700, 110)])
    replay.pages = [loaded]
    plain = loaded.copy()
    paint(plain, (590, 270, 560, 564, 255))
    times = []

    def change(command):
        if command == "input keyevent BACK" and not times:
            times.append(replay.t.now)
            replay.pages[0] = plain
        if times and duration and replay.t.now - times[0] >= duration:
            replay.pages[0] = loaded
        if command == "input tap 873 552":
            times.append(replay.t.now)

    replay.before = change
    report = batch(replay, capsys, "--min-pause", "0", "--max-pause", "0")
    assert report["bottom"] and report["seen"] == 2
    assert 15 <= times[1] - times[0] < 20


@pytest.mark.parametrize("new_cards,right", [(False, 110), (True, 110), (False, 65)])
def test_run_cover_on_resume(replay, capsys, new_cards, right):
    replay.t.add()

    def unload(action):
        if action == BACK:
            paint(replay.pages[0], (590, 270, 560, 564, 255))

    replay.on_input = unload
    for shift in (0, 80 if new_cards else 0):
        replay.page = CHAT
        replay.inputs.clear()
        replay.pages = [gallery([(12, 270, 700, 60 + shift), (590, 270, 700, right + shift)])]
        assert batch(replay, capsys)["bottom"]
    taps = ["tap 295 552", BACK, "tap 873 552", BACK] if new_cards else []
    assert replay.inputs == ROUTE + taps + [SWIPE] * 3
    assert len(rows()) == (4 if new_cards else 2)


@pytest.mark.parametrize("swipe", [False, True], ids=["three-on-screen", "four-across-swipe"])
@pytest.mark.parametrize("new_cards", [False, True], ids=["resume", "new"])
def test_run_cover_across_readings(replay, capsys, swipe, new_cards):
    replay.t.add()
    cards = [(12, 270, 684, 40), (590, 270, 700, 60), (590, 982, 700, 100)]
    if swipe:
        cards.append((12, 966, 850, 80))
    offsets = (0, 550) if swipe else (0,)

    def unload(action):
        if action == BACK and replay.inputs.count(BACK) == 1:
            for page, offset in zip(replay.pages, offsets, strict=True):
                paint(page, (590, 982 - offset, 560, 564, 255))

    replay.on_input = unload
    for shift in (0, 90 if new_cards else 0):
        replay.page, replay.index = CHAT, 0
        replay.inputs.clear()
        replay.pages = [
            gallery([(x, y - offset, h, v + shift) for x, y, h, v in cards]) for offset in offsets
        ]
        report = batch(replay, capsys)
        assert report["bottom"] and report["seen"] == len(cards)
    assert replay.inputs.count(BACK) == (len(cards) if new_cards else 0)
    assert len(rows()) == len(cards) * (2 if new_cards else 1)


def test_run_clipped_cover_not_reused():
    before = redroid_run.geometry(gallery([(12, 270, 700, 60), (590, 1300, 700, 110)]))
    clipped = before.cards[-1]
    assert not clipped.complete and not clipped.plain
    clipped.cover = [110] * 128  # Even a sample of the visible strip cannot identify the card.
    page = gallery([(12, -280, 700, 60), (590, 750, 700, 255)])
    paint(page, (590, 750, 560, 564, 110))
    after = redroid_run.geometry(page)
    before.shift_to(after, swiped=True)
    whole = after.cards[-1]
    assert whole.complete and whole.plain and whole.prior_cover is None


def test_run_plain_before_tap(replay, capsys):
    replay.t.add()
    replay.pages = [gallery([(12, 270, 700, 60), (590, 270, 700, 110)])]

    def unload(command):
        if command == "screencap -p" and replay.reads[LIST] == 2:
            paint(replay.pages[0], (12, 270, 560, 564, 255))

    replay.before = unload
    assert batch(replay, capsys)["bottom"]
    assert replay.inputs[:5] == ROUTE + ["tap 295 552", BACK]


@pytest.mark.parametrize("shades", [(0, 255), (60, 65), (60, 150)])
def test_run_same_text_swapped(replay, capsys, shades):
    replay.t.add()

    def pair(left, right):
        page = gallery([(12, 270, 700, left), (590, 270, 700, right)])
        if 0 in shades:
            paint(page, (12 if left == 0 else 590, 270, 560, 564, 0))
        return page

    def change(action):
        if action == BACK:
            replay.pages[0] = pair(*reversed(shades))

    replay.pages = [pair(*shades)]
    replay.on_input = change
    assert batch(replay, capsys, code=1)["stop"] == "lost_overlap"
    assert replay.inputs == ROUTE + ["tap 295 552", BACK]


@pytest.mark.parametrize("swap", [False, True])
def test_run_column_swap(replay, capsys, swap):
    replay.t.add()

    def pair(left, right):
        page = column_page((12, 270), (590, 270))
        for x, shade in ((13, left), (590, right)):
            paint(page, (x, 270, 565, 564, shade), (x + 130, 270, 100, 564, shade + 32))
        return page

    def change(action):
        if action == BACK and swap:
            replay.pages[0] = pair(65, 60)

    replay.pages = [pair(60, 65)]
    replay.on_input = change
    report = batch(replay, capsys, code=int(swap))
    if swap:
        assert report["stop"] == "lost_overlap"
        assert replay.inputs == ROUTE + ["tap 295 552", BACK]
    else:
        assert report["bottom"] and report["seen"] == 2
        assert replay.inputs == ROUTE + ["tap 295 552", BACK, "tap 873 552", BACK] + [SWIPE] * 3


def first_swipe_trace(replay, restore=None):
    inputs, reads = [], []

    def track(action):
        if action == SWIPE or inputs:
            inputs.append(replay.t.now)

    def read(command):
        if len(inputs) == 1 and command == "screencap -p":
            reads.append(replay.t.now - inputs[0])
            if restore is not None and reads[-1] == 6:
                replay.pages[1] = restore

    replay.on_input = track
    replay.before = read
    return inputs, reads


def assert_lost_plain_overlap(replay, capsys, actions):
    inputs, reads = first_swipe_trace(replay)
    replay.t.add()
    report = batch(replay, capsys, "--min-pause", "0", "--max-pause", "0", code=1)
    assert report["stop"] == "lost_overlap" and not report["bottom"]
    assert replay.inputs == ROUTE + actions + [SWIPE]
    # The first list read follows the one-second pause after sending the swipe.
    assert 2 <= replay.t.now - inputs[0] == len(reads) <= 16


def test_run_plain_only_overlap(replay, capsys):
    page = gallery([(12, 270, 560, 60), (12, 1400, 700, 255)], [1350])
    replay.pages = [page, gallery([(12, 800, 700, 255)], [750])]
    assert_lost_plain_overlap(replay, capsys, ["tap 295 482", BACK])


@pytest.mark.parametrize("case", ["clipped", "conflict", "blank"])
def test_run_plain_insufficient_title(replay, capsys, case):
    cards = [(12, 270, 700, 1)]
    actions = ["tap 295 552", BACK]
    if case == "conflict":
        cards.append((590, 270, 700, 2))
        actions.extend(["tap 873 552", BACK])
    # At 581 only the first row of the panel is missing. All strokes remain visible.
    dy = 581 if case == "clipped" else 550
    replay.pages = [plain_gallery(cards), plain_gallery(cards, dy)]
    if case == "conflict":
        paint(replay.pages[1], (590 + 500, 420 - 136, 1, 1, 119))
    if case == "blank":
        paint(replay.pages[1], (12 + 52, 420 - 136, 480, 130, 255))
        # Even two identical empty masks cannot establish a stationary position.
        old, new = [redroid_run.geometry(replay.pages[1]) for _ in range(2)]
        assert old.shared(old.cards[0], new, new.cards[0], 0, swiped=True) is None
    assert_lost_plain_overlap(replay, capsys, actions)


def test_run_plain_repeated_title(replay, capsys):
    cards = [(12, 260, 590, 1), (12, 862, 590, 1), (12, 1464, 590, 2)]
    replay.pages = [plain_gallery(cards)]
    # Both zero and 602 fit. Changing just the second title rules out 602.
    cards[1] = (12, 862, 590, 3)
    distinct = redroid_run.geometry(plain_gallery(cards))
    assert distinct.shift_to(distinct, swiped=True)[0] == 0
    assert_lost_plain_overlap(replay, capsys, ["tap 295 487", BACK, "tap 295 1089", BACK])


def test_run_plain_unconfirmed_alternative():
    # A 772-pixel jump leaves only a bottom-clipped card in common. It cannot
    # confirm a jump, but it still competes with the well-supported zero shift.
    page = plain_gallery([(12, 260, 760, 1), (12, 1032, 760, 2)])
    layout = redroid_run.geometry(page)
    with pytest.raises(redroid_run.Stop, match="lost_overlap"):
        layout.shift_to(layout, swiped=True)


def test_run_plain_title_only_after_swipe():
    cards = [(12, -280, 700, 1)]
    before = redroid_run.geometry(plain_gallery(cards))
    page = plain_gallery(cards, loaded=(1,))
    paint(page, (12 + 52, 420 - 136, 1, 1, 120))  # Not a dark stroke.
    after = redroid_run.geometry(page)
    a, b = before.cards[0], after.cards[0]
    assert a.plain and not b.plain and not a.complete and not b.complete
    assert before.shared(a, after, b, 0, swiped=False) is None
    assert before.shared(a, after, b, 0, swiped=True) is True


def test_run_loaded_cover_with_incomplete_plain_title(replay, capsys):
    cards = [(12, 270, 700, 1), (12, 982, 810, 2)]
    replay.pages = [plain_gallery(cards, dy, loaded=(1,)) for dy in (0, 550)]
    replay.t.add()
    report = batch(replay, capsys)
    assert report["bottom"] and report["seen"] == len(rows()) == 2
    actions = ["tap 295 552", BACK, SWIPE, "tap 295 769", BACK]
    assert replay.inputs == ROUTE + actions + [SWIPE] * 3


@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("top,tap", [(820, 1102), (270, 552)])
def test_run_loaded_to_plain_swipe(replay, capsys, top, tap, recover):
    cards = [(12, top, 700, 1)]
    replay.pages = [plain_gallery(cards, loaded=(1,)), plain_gallery(cards, 550)]
    restored = plain_gallery(cards, 550, loaded=(1,)) if recover else None
    inputs, reads = first_swipe_trace(replay, restored)
    replay.t.add()
    report = batch(replay, capsys, code=int(not recover))
    actions = ROUTE + [f"tap 295 {tap}", BACK, SWIPE]
    if recover:
        assert report["bottom"] and report["seen"] == len(rows()) == 1
        assert replay.inputs == actions + [SWIPE] * 3
        assert reads == list(range(1, 8)) and inputs[1] - inputs[0] == 7
    else:
        assert report["stop"] == "lost_overlap" and not report["bottom"]
        assert replay.inputs == actions
        assert reads == list(range(1, 17)) and replay.t.now - inputs[0] == 16


@pytest.mark.parametrize("new_card", [False, True])
def test_run_plain_wait_after_swipe(replay, capsys, new_card):
    cards = [(12, 880, 890, 1)]
    if new_card:
        cards.append((12, 1782, 560, 2))
    replay.pages = [plain_gallery(cards, dy) for dy in (0, 600)]
    inputs, reads = first_swipe_trace(replay)
    replay.t.add()
    report = batch(replay, capsys, "--min-pause", "0", "--max-pause", "0")
    assert report["bottom"] and report["seen"] == len(rows()) == len(cards)
    actions = ["tap 295 1257", BACK, SWIPE]
    if new_card:
        actions.extend(["tap 295 1394", BACK])
        # Wait the full window, then read twice again in place before tapping.
        assert reads == list(range(1, 17)) + [16, 17] and inputs[1] - inputs[0] == 17
    else:
        assert reads == [1, 2] and inputs[1] - inputs[0] == 2
    assert replay.inputs == ROUTE + actions + [SWIPE] * 3


def test_run_plain_resume(replay, capsys):
    replay.pages = [plain_gallery([(12, 270, 700, 1), (590, 270, 700, 1)])]
    replay.t.add()

    def expire_second(action):
        if action == BACK:
            replay.notice = "Expired"
            replay.t.links.clear()

    replay.on_input = expire_second
    first = batch(replay, capsys)
    assert first["bottom"] and first["seen"] == 2 and first["saved"] == first["skipped"] == 1
    assert replay.inputs == ROUTE + ["tap 295 552", BACK, "tap 873 552", BACK] + [SWIPE] * 3
    saved, skipped = rows()
    assert saved["status"] == "saved" and saved["sha256"] == logs()[0]["sha256"]
    assert (skipped["status"], skipped["reason"]) == ("skipped", "expired")
    assert saved["card_date"] == skipped["card_date"] == "2024-02-01"
    assert saved["text"] == skipped["text"] and saved["cover"] == skipped["cover"] == [247] * 128
    assert (saved["occurrence"], skipped["occurrence"]) == (1, 2)
    assert saved["attempts"] == skipped["attempts"] == 1

    original = BOOK.read_bytes()
    book = redroid_run.Journal(batch_args())
    # Matching titles still require a cover distance strictly below 1536.
    assert book.siblings(dict(saved, cover=[236] + [235] * 127)) == [saved, skipped]
    assert not book.siblings(dict(saved, cover=[235] * 128))
    replay.page = CHAT
    replay.inputs.clear()
    second = batch(replay, capsys)
    assert second["bottom"] and second["seen"] == 2
    assert second["already_saved"] == second["skipped"] == 1
    assert second["reasons"] == {"expired": 1}
    assert second["items"] == [dict(card=2, month="2024-02", reason="expired")]
    assert replay.inputs == ROUTE + [SWIPE] * 3 and BOOK.read_bytes() == original


def test_run_plain_takeover(replay, capsys):
    replay.t.add()
    replay.pages = [gallery([(12, 270, 700, 60), (590, 270, 700, 255)])]

    def return_to_chat(action):
        if action == BACK and replay.inputs.count(BACK) == 1:
            replay.page = CHAT

    replay.on_input = return_to_chat
    assert batch(replay, capsys)["seen"] == 2
    assert replay.inputs.count(ROUTE[0]) == 2 and replay.reads[LIST] < 40
