"""Sample the opening at 0, 1 and 2 seconds, then seek to the strongest later cuts
from one ffmpeg detection pass or space the remaining stills evenly if detections
are scarce. An explicit interval skips detection and the opening sequence.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from wx_dlh.media import FFMPEG, MediaError, MediaInfo, Runner, probe, run_default, run_tool

#: Scene score above which a frame counts as a new shot. ffmpeg's score is 0..1; 0.2
#: catches a cut and a card change without firing on camera shake. The M0 sample
#: (7.5 s, one inner video on a text card) yields four scenes at this setting.
DEFAULT_SCENE_THRESHOLD = 0.2

#: Nobody wants 200 stills out of a long clip, and nobody can work with one.
DEFAULT_MAX_SHOTS = 12
DEFAULT_MIN_SHOTS = 3
OPENING_TIMES = (0.0, 1.0, 2.0)

#: Seconds between stills when there is nothing to detect and we fall back to spacing.
DEFAULT_EVERY = 5.0

#: Width cap. Channels clips are 1080 wide, so this is a no-op for them and a guard for
#: anything larger; OCR wants the pixels, so it is a cap rather than a target.
DEFAULT_WIDTH = 1080

#: `-q:v` for mjpeg: 2 is visually lossless, 3 is a third of the bytes. OCR sees no
#: difference between them on rendered text.
DEFAULT_QUALITY = 3

MANIFEST_NAME = "shots.json"

STRATEGY_SCENE = "scene"
STRATEGY_EVEN = "even"
STRATEGY_INTERVAL = "interval"

#: `frame:1    pts:18432   pts_time:1.2` followed by `lavfi.scene_score=0.387536`.
_FRAME_RE = re.compile(r"^frame:(\d+)\s+pts:(-?\d+)\s+pts_time:(-?[\d.]+)")
_SCORE_RE = re.compile(r"^lavfi\.scene_score=([\d.]+)")


@dataclass(frozen=True)
class Shot:
    """One still, and why it was taken."""

    index: int
    time: float
    path: Path
    #: The scene score that selected it; None for a frame taken because of where it sits
    #: (an opening still or an evenly spaced sample) rather than what changed in it.
    score: float | None = None

    @property
    def name(self) -> str:
        return self.path.name


@dataclass(frozen=True)
class ShotSet:
    """The stills taken from one video, and how they were chosen."""

    video: Path
    directory: Path
    strategy: str
    shots: tuple[Shot, ...]
    info: MediaInfo | None = None

    def __len__(self) -> int:
        return len(self.shots)

    def manifest(self) -> dict:
        """What `shots.json` holds: enough for `extract` and `summarize` to pick up the
        set without re-probing, and for a human to see what was chosen and when."""
        return {
            "video": str(self.video),
            "duration": round(self.info.duration, 3) if self.info else None,
            "width": self.info.width if self.info else None,
            "height": self.info.height if self.info else None,
            "strategy": self.strategy,
            "shots": [
                {
                    "index": shot.index,
                    "time": round(shot.time, 3),
                    "score": round(shot.score, 4) if shot.score is not None else None,
                    "file": shot.name,
                }
                for shot in self.shots
            ],
        }

    def summary(self) -> str:
        how = {
            STRATEGY_SCENE: "opening times and later scene changes",
            STRATEGY_EVEN: "opening times and even spacing (too few detections)",
            STRATEGY_INTERVAL: "fixed interval",
        }.get(self.strategy, self.strategy)
        lines = [f"{len(self.shots)} screenshot(s) in {self.directory}, chosen by {how}"]
        lines += [
            f"  [{shot.index:03d}] t={shot.time:7.2f}s"
            + (f" score={shot.score:.3f}" if shot.score is not None else "")
            + f"  {shot.name}"
            for shot in self.shots
        ]
        return "\n".join(lines)


def parse_scene_output(text: str) -> list[tuple[float, float]]:
    """`(time, score)` pairs out of `metadata=print`'s stream.

    The two lines always arrive together, frame header then score, so the header is held
    until its score shows up; a trailing header with no score is dropped rather than
    guessed at.
    """
    pairs: list[tuple[float, float]] = []
    pending: float | None = None
    for line in text.splitlines():
        line = line.strip()
        frame = _FRAME_RE.match(line)
        if frame:
            pending = float(frame.group(3))
            continue
        score = _SCORE_RE.match(line)
        if score and pending is not None:
            pairs.append((pending, float(score.group(1))))
            pending = None
    return pairs


def detect_scenes(
    video: Path,
    *,
    threshold: float = DEFAULT_SCENE_THRESHOLD,
    run: Runner = run_default,
    timeout: float | None = None,
) -> list[tuple[float, float]]:
    """Every frame whose scene score clears `threshold`, plus the opening frame.

    `eq(n,0)` is in the selector because the scene filter cannot fire on the first frame -
    it has nothing to compare against - and the opening frame of a clip is exactly the
    still an operator expects to see in the set. It arrives with a score of 0.
    """
    selector = rf"select='eq(n\,0)+gt(scene\,{threshold})',metadata=print:file=-"
    stdout = run_tool(
        FFMPEG,
        [
            "-hide_banner",
            "-nostats",
            "-nostdin",
            "-i",
            str(video),
            "-vf",
            selector,
            "-an",
            "-f",
            "null",
            "-",
        ],
        run=run,
        timeout=timeout,
    )
    return parse_scene_output(stdout)


def even_times(duration: float, count: int) -> list[float]:
    """`count` timestamps spread over `duration`, at the middle of each slice.

    Midpoints, not edges: a seek to the final timestamp of a file lands past the last
    frame and yields nothing, and the first frame of a clip is often a fade from black.
    """
    if count <= 0:
        return []
    if duration <= 0:
        return [0.0]
    return [duration * (i + 0.5) / count for i in range(count)]


def interval_times(
    duration: float, every: float, *, last_frame: float | None = None
) -> list[float]:
    """`0, every, 2*every, ...`, staying inside the file and available picture."""
    if every <= 0:
        raise ValueError(f"interval must be positive, got {every}")
    if duration <= 0:
        return [0.0]
    count = max(1, math.ceil(duration / every))
    if last_frame is None:
        return [t for t in (i * every for i in range(count)) if t < duration]

    # Multiplying floats can push a tick just past an exact endpoint (7 * 0.28 > 1.96).
    step = Decimal(str(every))
    times = []
    for i in range(count):
        time = float(i * step)
        if not _in_bounds(time, duration, last_frame):
            break
        times.append(time)
    return times


def _in_bounds(time: float, duration: float, last_frame: float | None) -> bool:
    """The file end is exclusive and the final frame is inclusive, even after rounding."""
    latest = max(time, round(time, 3))
    return (duration <= 0 or latest < duration) and (last_frame is None or latest <= last_frame)


def _opening(duration: float, max_shots: int, last_frame: float | None) -> list[float]:
    return [
        t
        for t in OPENING_TIMES[: max(0, max_shots)]
        if (t == 0 or t < duration) and (last_frame is None or t <= last_frame)
    ]


def cull(
    scenes: Sequence[tuple[float, float]],
    max_shots: int,
    *,
    duration: float = 0.0,
    last_frame: float | None = None,
) -> list[tuple[float, float | None]]:
    """Reserve the opening stills, then keep the strongest distinct cuts in time order."""
    opening = _opening(duration, max_shots, last_frame)
    kept: list[tuple[float, float | None]] = [(t, None) for t in opening]
    room = max_shots - len(opening)
    if room <= 0:
        return kept

    # Both the ffmpeg seek and shots.json use milliseconds. Rank each seek only once.
    cuts: dict[float, tuple[float, float]] = {}
    for time, score in scenes:
        seek = round(time, 3)
        if seek <= opening[-1] or not _in_bounds(time, duration, last_frame):
            continue
        if seek not in cuts or score > cuts[seek][1]:
            cuts[seek] = (time, score)
    strongest = sorted(cuts.values(), key=lambda pair: pair[1], reverse=True)[:room]
    kept.extend(sorted(strongest))
    return kept


def _even_plan(
    duration: float, min_shots: int, max_shots: int, last_frame: float | None = None
) -> list[float]:
    times = _opening(duration, max_shots, last_frame)
    end = duration if last_frame is None else min(duration, last_frame)
    wanted = min(max(min_shots, math.ceil(end / DEFAULT_EVERY)), max_shots)
    if times and end > times[-1]:
        start = times[-1]
        times.extend(start + t for t in even_times(end - start, wanted - len(times)))
    return times


def _even_seeks(
    duration: float, min_shots: int, max_shots: int, last_frame: float | None
) -> list[float]:
    # Preserve a safe plan, including its count near multiples of DEFAULT_EVERY.
    # Only an overrun calls for a new budget and midpoints over the shorter picture.
    times = _even_plan(duration, min_shots, max_shots)
    if times and last_frame is not None and not _in_bounds(times[-1], duration, last_frame):
        times = _even_plan(duration, min_shots, max_shots, last_frame)

    # A very short final slice can round onto the preceding seek or the end of the file.
    seeks: dict[float, float] = {}
    for time in times:
        seek = round(time, 3)
        if _in_bounds(time, duration, last_frame):
            seeks.setdefault(seek, time)
    return list(seeks.values())


def plan(
    info: MediaInfo,
    *,
    threshold: float = DEFAULT_SCENE_THRESHOLD,
    max_shots: int = DEFAULT_MAX_SHOTS,
    min_shots: int = DEFAULT_MIN_SHOTS,
    every: float | None = None,
    run: Runner = run_default,
    timeout: float | None = None,
) -> tuple[str, list[tuple[float, float | None]]]:
    """Which timestamps to grab, and which strategy produced them."""
    duration = info.duration
    last_frame = info.last_frame
    if every is not None:
        ticks = interval_times(duration, every, last_frame=last_frame)
        return STRATEGY_INTERVAL, [(t, None) for t in ticks]

    scenes = detect_scenes(info.path, threshold=threshold, run=run, timeout=timeout)
    start = OPENING_TIMES[-1]
    end = duration if last_frame is None else min(duration, last_frame)
    can_sample_later = max_shots > len(OPENING_TIMES) and end > start

    if len(scenes) < min_shots:
        times = _even_seeks(duration, min_shots, max_shots, last_frame)
        if not can_sample_later or times[-1] > start:
            return STRATEGY_EVEN, [(t, None) for t in times]

    # Even a single cut is useful when the spacing budget only covers the opening.
    kept = cull(scenes, max_shots, duration=duration, last_frame=last_frame)
    if not can_sample_later or kept[-1][0] > start:
        return STRATEGY_SCENE, kept

    # With only one millisecond of picture left, the midpoint can round back to the opening.
    midpoint = max(start + 0.001, (start + end) / 2)
    if _in_bounds(midpoint, duration, last_frame):
        kept.append((midpoint, None))
    return STRATEGY_EVEN, kept


def shot_name(index: int, time: float, suffix: str = ".jpg") -> str:
    """`shot-003-t12.40s.jpg` - the index sorts the set, the timestamp says where it is."""
    return f"shot-{index:03d}-t{time:.2f}s{suffix}"


def grab(
    video: Path,
    time: float,
    dest: Path,
    *,
    width: int | None = DEFAULT_WIDTH,
    quality: int = DEFAULT_QUALITY,
    run: Runner = run_default,
    timeout: float | None = 120.0,
) -> Path:
    """Write a single still from `time` into `dest`.

    `-ss` goes before `-i` on purpose: input seeking jumps to the nearest keyframe without
    decoding what precedes it. The still can therefore land a fraction of a second off the
    requested timestamp, which for a screenshot is a trade worth making every time.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    args = [
        "-hide_banner",
        "-nostats",
        "-nostdin",
        "-y",
        "-ss",
        f"{max(0.0, time):.3f}",
        "-i",
        str(video),
        "-frames:v",
        "1",
        "-q:v",
        str(quality),
    ]
    if width:
        # scale down only, and to an even height - mjpeg rejects odd dimensions.
        args += ["-vf", f"scale='min({width},iw)':-2"]
    args.append(str(dest))
    run_tool(FFMPEG, args, run=run, timeout=timeout)
    if not dest.is_file():
        raise MediaError(f"ffmpeg wrote no still for t={time:.3f}s of {video}")
    return dest


def take_shots(
    video: Path,
    out_dir: Path,
    *,
    threshold: float = DEFAULT_SCENE_THRESHOLD,
    max_shots: int = DEFAULT_MAX_SHOTS,
    min_shots: int = DEFAULT_MIN_SHOTS,
    every: float | None = None,
    width: int | None = DEFAULT_WIDTH,
    quality: int = DEFAULT_QUALITY,
    info: MediaInfo | None = None,
    run: Runner = run_default,
    timeout: float | None = None,
) -> ShotSet:
    """Probe `video`, choose the moments, write the stills into `out_dir`."""
    video = Path(video)
    out_dir = Path(out_dir)
    info = info or probe(video, run=run)
    strategy, times = plan(
        info,
        threshold=threshold,
        max_shots=max_shots,
        min_shots=min_shots,
        every=every,
        run=run,
        timeout=timeout,
    )
    shots = []
    for index, (time, score) in enumerate(times, start=1):
        dest = out_dir / shot_name(index, time)
        grab(video, time, dest, width=width, quality=quality, run=run)
        shots.append(Shot(index=index, time=time, path=dest, score=score))
    return ShotSet(video=video, directory=out_dir, strategy=strategy, shots=tuple(shots), info=info)


def write_manifest(shots: ShotSet, path: Path | None = None) -> Path:
    """Save the manifest next to the stills so the later steps can find them."""
    path = path or shots.directory / MANIFEST_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(shots.manifest(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


def read_manifest(path: Path) -> ShotSet:
    """Load a `shots.json` back, so `extract` can run on a set taken earlier."""
    path = Path(path)
    directory = path.parent
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MediaError(f"could not read {path}: {exc}") from exc
    shots = tuple(
        Shot(
            index=int(entry.get("index") or 0),
            time=float(entry.get("time") or 0.0),
            path=directory / str(entry.get("file") or ""),
            score=None if entry.get("score") is None else float(entry["score"]),
        )
        for entry in data.get("shots") or []
    )
    return ShotSet(
        video=Path(str(data.get("video") or "")),
        directory=directory,
        strategy=str(data.get("strategy") or ""),
        shots=shots,
    )
