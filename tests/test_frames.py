"""Choosing which moments get a screenshot, and writing them out."""

import json

import pytest

from tests.conftest import SCENE_OUTPUT, static_video
from wx_dlh.frames import (
    STRATEGY_EVEN,
    STRATEGY_INTERVAL,
    STRATEGY_SCENE,
    cull,
    detect_scenes,
    even_times,
    grab,
    interval_times,
    parse_scene_output,
    plan,
    read_manifest,
    shot_name,
    take_shots,
    write_manifest,
)
from wx_dlh.media import MediaError, MediaInfo, probe
from wx_dlh.summarize import describe_clip


def info(duration=7.476, **kw):
    return MediaInfo(path=kw.pop("path", "v.mp4"), duration=duration, **kw)


# -- reading what ffmpeg printed -------------------------------------------------------


def test_scene_output_is_parsed_into_times_and_scores():
    pairs = parse_scene_output(SCENE_OUTPUT)
    assert [round(t, 3) for t, _ in pairs] == [0.0, 1.2, 3.567, 4.867, 6.167]
    assert pairs[1][1] == pytest.approx(0.387536)


def test_the_opening_frame_arrives_with_a_zero_score():
    """`eq(n,0)` puts it in the set; the scene filter cannot score the first frame."""
    assert parse_scene_output(SCENE_OUTPUT)[0] == (0.0, 0.0)


def test_a_frame_header_with_no_score_is_dropped():
    truncated = "frame:0    pts:0       pts_time:0\nlavfi.scene_score=0.5\nframe:1 pts:9 pts_time:1"
    assert parse_scene_output(truncated) == [(0.0, 0.5)]


def test_output_without_any_scene_lines_is_empty_not_an_error():
    assert parse_scene_output("") == []
    assert parse_scene_output("Duration: 00:00:07.48\nStream #0:0 Video: h264") == []


def test_detect_scenes_asks_for_the_opening_frame_and_the_threshold(video, ffmpeg):
    detect_scenes(video, threshold=0.35, run=ffmpeg)
    argv = " ".join(ffmpeg.calls_matching("metadata=print")[0])
    assert r"eq(n\,0)" in argv  # or the first frame is never in the set
    assert r"gt(scene\,0.35)" in argv
    assert "-f null" in argv  # the detection pass must not write frames


# -- spacing ---------------------------------------------------------------------------


def test_even_times_uses_midpoints():
    """Not edges: a seek to the final timestamp lands past the last frame."""
    assert even_times(10.0, 2) == [2.5, 7.5]
    assert even_times(8.0, 4) == [1.0, 3.0, 5.0, 7.0]
    assert max(even_times(10.0, 5)) < 10.0


def test_even_times_copes_with_an_unknown_duration():
    assert even_times(0.0, 5) == [0.0]
    assert even_times(10.0, 0) == []


def test_interval_times_starts_at_zero_and_stays_inside_the_file():
    assert interval_times(10.0, 4.0) == [0.0, 4.0, 8.0]
    assert all(t < 7.5 for t in interval_times(7.5, 2.0))


def test_a_non_positive_interval_is_rejected():
    with pytest.raises(ValueError, match="must be positive"):
        interval_times(10.0, 0)


# -- culling ---------------------------------------------------------------------------


def test_cull_keeps_the_opening_frame_and_the_biggest_changes():
    scenes = [(0.0, 0.0), (1.0, 0.9), (2.0, 0.2), (3.0, 0.8), (4.0, 0.3)]
    kept = cull(scenes, 3)
    assert [t for t, _ in kept] == [0.0, 1.0, 3.0]  # in time order, not score order
    assert kept[0][1] is None  # the opening frame is "where", not "what changed"


def test_cull_never_drops_the_opening_frame_for_scoring_zero():
    """It scores 0, so a plain highest-score cull would throw away the one still that
    is always worth having."""
    scenes = [(0.0, 0.0), (1.0, 0.5), (2.0, 0.6)]
    assert [t for t, _ in cull(scenes, 1)] == [0.0]


def test_cull_leaves_a_short_list_alone():
    scenes = [(0.0, 0.0), (1.0, 0.5)]
    assert len(cull(scenes, 12)) == 2
    assert cull(scenes, 0) == []


# -- strategy ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("duration", "changes", "options", "strategy", "expected"),
    [
        (7.5, [3.1, 4.2, 5.0, 6.3], {}, "scene", [0, 1, 2, 3.1, 4.2, 5.0, 6.3]),
        (7.5, [0.5, 3.1, 6.3], {}, "scene", [0, 1, 2, 3.1, 6.3]),
        (1.5, [0.4, 0.9], {}, "scene", [0, 1]),
        (2, [], {}, "even", [0, 1, 1.5]),
        (10, [], {}, "even", [0, 1, 2, 6]),
        (10, [0.5, 1.5], {}, "even", [0, 1, 2, 6]),
        (10, [], {"max_shots": 2}, "even", [0, 1]),
        (10, [], {"max_shots": 3}, "even", [0, 1, 2]),
        (30, [], {}, "even", [0, 1, 2, 6.667, 16, 25.333]),
        (12, [3, 5], {"min_shots": 4}, "even", [0, 1, 2, 7]),
        (7.5, [3.1, 4.2, 5.0, 6.3], {"max_shots": 2}, "scene", [0, 1]),
        (12, [], {"every": 5}, "interval", [0, 5, 10]),
        (0, [], {}, "even", [0]),
    ],
    ids=[
        "later-scenes",
        "early-cut",
        "short",
        "two-seconds",
        "static",
        "only-early-cuts",
        "cap-two",
        "cap-three",
        "midpoints",
        "minimum",
        "capped",
        "interval",
        "unknown",
    ],
)
def test_shot_times_in_manifest(
    video, tmp_path, ffmpeg, duration, changes, options, strategy, expected
):
    scenes = [(0, 0)] + [(time, 0.5) for time in changes]
    saved = sample_manifest(video, tmp_path, ffmpeg, duration, scenes, **options)
    assert saved["strategy"] == strategy
    assert [shot["time"] for shot in saved["shots"]] == expected
    if strategy == "interval":
        assert not ffmpeg.calls_matching("metadata=print")


def scene_output(scenes):
    return "".join(
        f"frame:{i} pts:{i} pts_time:{time}\nlavfi.scene_score={score}\n"
        for i, (time, score) in enumerate(scenes)
    )


def sample_manifest(video, tmp_path, ffmpeg, duration, scenes, **options):
    ffmpeg.rules.insert(0, ("metadata=print", scene_output(scenes)))
    shots = take_shots(video, tmp_path, info=info(duration, path=video), run=ffmpeg, **options)
    return json.loads(write_manifest(shots).read_text(encoding="utf-8"))


@pytest.mark.parametrize(("cut", "options"), [(6, {}), (8, {}), (8, {"max_shots": 4})])
def test_single_later_cut_keeps_its_score_and_seek(video, tmp_path, ffmpeg, cut, options):
    saved = sample_manifest(video, tmp_path, ffmpeg, 10, [(0, 0), (cut, 0.75)], **options)
    assert saved["strategy"] == "scene"
    assert [s["time"] for s in saved["shots"]] == [0, 1, 2, cut]
    assert [s["score"] for s in saved["shots"]] == [None, None, None, 0.75]
    seeks = [call[call.index("-ss") + 1] for call in ffmpeg.calls_matching("-frames:v")]
    assert seeks == ["0.000", "1.000", "2.000", f"{cut:.3f}"]


@pytest.mark.parametrize(
    ("cut", "last", "midpoint"),
    [
        (2.0004, 9.96, 5.98),  # same seek as the last opening still
        (9.9601, 9.96, 5.98),  # past the last frame before rounding
        (9.9608, 9.9609, 5.98),  # past the last frame after rounding
        (9.9999, 10, 6),  # rounds to the file end
    ],
)
def test_unusable_single_cut_falls_back_to_a_midpoint(ffmpeg, cut, last, midpoint):
    ffmpeg.rules.insert(0, ("metadata=print", scene_output([(0, 0), (cut, 0.8)])))
    strategy, times = plan(info(10, last_frame=last), run=ffmpeg)
    assert strategy == "even"
    assert [(round(t, 3), score) for t, score in times] == [
        (0, None),
        (1, None),
        (2, None),
        (midpoint, None),
    ]


@pytest.mark.parametrize(
    ("duration", "last", "changes", "expected"),
    [
        (5, 3.5, [(3, 0.5), (3.5, 0.4), (4, 0.9)], [0, 1, 2, 3, 3.5]),
        (7.5, 7.46, [(3.1, 0.5), (6.3, 0.4)], [0, 1, 2, 3.1, 6.3]),
        (5, 3.5007, [(3, 0.5), (3.5007, 0.9)], [0, 1, 2, 3]),
    ],
    ids=["inclusive", "unchanged", "rounds-past"],
)
def test_scene_limit_before_ranking(video, ffmpeg, duration, last, changes, expected):
    static_video(ffmpeg, duration, duration, last)
    ffmpeg.rules.insert(0, ("metadata=print", scene_output([(0, 0), *changes])))
    strategy, times = plan(probe(video, run=ffmpeg), max_shots=5, run=ffmpeg)
    assert strategy == "scene"
    assert [t for t, _ in times] == expected


@pytest.mark.parametrize(
    ("duration", "last", "expected"),
    [
        (2.040, 2.000, [0, 1, 2]),
        (2.040, 2.0008, [0, 1, 2]),
        (2.001, 2.001, [0, 1, 2]),
        (2.040, 2.001, [0, 1, 2, 2.001]),
        (2.080, 2.040, [0, 1, 2, 2.020]),
        (12, 11.96, [0, 1, 2, 6.98]),
        (15.04, 15, [0, 1, 2, 8.52]),
        (30, 29.96, [0, 1, 2, 6.667, 16, 25.333]),
    ],
)
def test_safe_even_plan_keeps_its_budget_and_midpoints(video, ffmpeg, duration, last, expected):
    static_video(ffmpeg, duration, duration, last)
    strategy, times = plan(probe(video, run=ffmpeg), run=ffmpeg)
    assert strategy == "even"
    assert [round(t, 3) for t, _ in times] == expected


def test_preprobed_video_keeps_file_duration_without_reprobing(video, tmp_path, ffmpeg):
    static_video(ffmpeg, 20, 10, 9.96)
    metadata = probe(video, run=ffmpeg)
    shots = take_shots(video, tmp_path, info=metadata, run=ffmpeg)
    assert len(ffmpeg.calls_matching("ffprobe")) == 2
    assert [s.time for s in shots.shots] == pytest.approx([0, 1, 2, 5.98])
    assert metadata.duration == shots.manifest()["duration"] == 20
    assert "20.00s" in metadata.summary()
    assert "20.0 秒" in describe_clip(metadata)


def test_opening_leaves_room_for_the_nine_strongest_later_changes(video, tmp_path, ffmpeg):
    # Odd seconds score higher than even seconds. Within each group later cuts score higher.
    changes = [(t, (0.6 if t % 2 else 0.3) + t / 100) for t in range(3, 23)]
    saved = sample_manifest(video, tmp_path, ffmpeg, 60, [(0, 0), *changes])
    assert saved["strategy"] == "scene"
    shots = saved["shots"]
    assert [shot["time"] for shot in shots] == [0, 1, 2, 5, 7, 9, 11, 13, 15, 17, 19, 21]
    assert all(shot["score"] is None for shot in shots[:3])


def test_duplicate_and_out_of_range_cuts_do_not_take_up_slots(video, tmp_path, ffmpeg):
    scenes = [(0, 0), (2, 0.9), (3, 0.5), (3, 0.7), (3.0001, 0.6), (4, 0.4), (5, 0.9), (6, 0.8)]
    saved = sample_manifest(video, tmp_path, ffmpeg, 5, scenes, max_shots=5)
    shots = saved["shots"]
    assert [shot["time"] for shot in shots] == [0, 1, 2, 3, 4]
    assert [shot["score"] for shot in shots] == [None, None, None, 0.7, 0.4]


def test_interval_ignores_max_shots(video, tmp_path, ffmpeg):
    saved = sample_manifest(video, tmp_path, ffmpeg, 120, [], every=5, max_shots=12)
    assert [shot["time"] for shot in saved["shots"]] == list(range(0, 120, 5))


def test_interval_keeps_times_that_round_to_the_same_seek_or_the_end(ffmpeg):
    _, times = plan(info(0.001), every=0.0004, run=ffmpeg)
    assert [t for t, _ in times] == [0, 0.0004, 0.0008]


def test_known_picture_limit_respects_both_file_end_and_unrounded_ticks(ffmpeg):
    _, times = plan(info(1, last_frame=1), every=0.9999, run=ffmpeg)
    assert times == [(0, None)]
    _, times = plan(info(1, last_frame=0.967), every=0.9671, run=ffmpeg)
    assert times == [(0, None)]


def test_midpoints_do_not_repeat_an_opening_seek_or_round_to_the_end(video, tmp_path, ffmpeg):
    saved = sample_manifest(video, tmp_path, ffmpeg, 1.001, [(0, 0)], min_shots=5)
    assert [shot["time"] for shot in saved["shots"]] == [0, 1]


def test_plan_uses_scene_detection_when_there_is_enough_to_go_on(video, ffmpeg):
    strategy, times = plan(info(path=video), min_shots=3, run=ffmpeg)
    assert strategy == STRATEGY_SCENE
    assert [t for t, _ in times] == [0, 1, 2, 3.566667, 4.866667, 6.166667]


def test_plan_falls_back_to_spacing_when_nothing_changes(video, ffmpeg):
    """A single card held for a minute scores nothing anywhere. One screenshot is not
    a screenshot set, so spacing takes over."""
    ffmpeg.rules = [("metadata=print", "frame:0 pts:0 pts_time:0\nlavfi.scene_score=0.0")]
    strategy, times = plan(info(duration=60.0, path=video), min_shots=3, run=ffmpeg)
    assert strategy == STRATEGY_EVEN
    assert len(times) == 12  # one every ~5s, capped at max_shots
    assert all(score is None for _, score in times)


def test_the_spacing_fallback_respects_min_and_max(video, ffmpeg):
    ffmpeg.rules = [("metadata=print", "")]
    _, times = plan(info(duration=2.0, path=video), min_shots=3, max_shots=12, run=ffmpeg)
    assert len(times) == 3  # a 2s clip still gets min_shots
    _, times = plan(info(duration=600.0, path=video), min_shots=3, max_shots=6, run=ffmpeg)
    assert len(times) == 6


def test_every_overrides_detection_entirely(video, ffmpeg):
    strategy, times = plan(info(duration=10.0, path=video), every=4.0, run=ffmpeg)
    assert strategy == STRATEGY_INTERVAL
    assert [t for t, _ in times] == [0.0, 4.0, 8.0]
    assert not ffmpeg.calls_matching("metadata=print")  # no detection pass was run


# -- writing ----------------------------------------------------------------------------


def test_shot_name_sorts_by_index_and_reads_as_a_timestamp():
    assert shot_name(3, 12.4) == "shot-003-t12.40s.jpg"
    assert sorted([shot_name(10, 1.0), shot_name(2, 9.0)])[0] == shot_name(2, 9.0)


def test_grab_seeks_before_the_input(video, tmp_path, ffmpeg):
    dest = tmp_path / "out" / "still.jpg"
    grab(video, 3.5, dest, run=ffmpeg)
    argv = ffmpeg.calls_matching("-frames:v")[0]
    # -ss before -i is input seeking: it does not decode what precedes the timestamp.
    assert argv.index("-ss") < argv.index("-i")
    assert argv[argv.index("-ss") + 1] == "3.500"
    assert dest.is_file()


def test_grab_scales_down_only(video, tmp_path, ffmpeg):
    grab(video, 0, tmp_path / "s.jpg", width=640, run=ffmpeg)
    assert "scale='min(640,iw)':-2" in " ".join(ffmpeg.calls_matching("-frames:v")[0])


def test_grab_without_a_width_leaves_the_frame_alone(video, tmp_path, ffmpeg):
    grab(video, 0, tmp_path / "s.jpg", width=None, run=ffmpeg)
    assert "scale" not in " ".join(ffmpeg.calls_matching("-frames:v")[0])


def test_grab_complains_if_ffmpeg_wrote_nothing(video, tmp_path, ffmpeg):
    ffmpeg.rules = [("-frames:v", "")]  # succeeds but writes no file
    with pytest.raises(MediaError, match="wrote no still"):
        grab(video, 0, tmp_path / "missing.jpg", run=ffmpeg)


def test_take_shots_writes_a_still_per_chosen_moment(video, tmp_path, ffmpeg):
    shots = take_shots(video, tmp_path / "out", run=ffmpeg)
    assert shots.strategy == STRATEGY_SCENE
    assert len(shots) == 6
    assert [shot.index for shot in shots.shots] == [1, 2, 3, 4, 5, 6]
    assert all(shot.path.is_file() for shot in shots.shots)
    assert all(shot.score is None for shot in shots.shots[:3])
    # Full precision is kept on the Shot; only the manifest rounds it.
    assert shots.shots[3].score == pytest.approx(0.389802)
    assert "6 screenshot(s)" in shots.summary()


def test_the_manifest_round_trips(video, tmp_path, ffmpeg):
    shots = take_shots(video, tmp_path / "out", run=ffmpeg)
    path = write_manifest(shots)
    assert path.name == "shots.json"

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["strategy"] == STRATEGY_SCENE
    assert saved["height"] == 2344
    assert saved["shots"][0]["score"] is None

    loaded = read_manifest(path)
    assert [s.time for s in loaded.shots] == [round(s.time, 3) for s in shots.shots]
    assert [s.path for s in loaded.shots] == [s.path for s in shots.shots]
    assert loaded.video == video


def test_reading_a_broken_manifest_says_so(tmp_path):
    bad = tmp_path / "shots.json"
    bad.write_text("{ not json", encoding="utf-8")
    with pytest.raises(MediaError, match="could not read"):
        read_manifest(bad)
