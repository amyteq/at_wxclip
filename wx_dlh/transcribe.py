"""Local speech recognition and validated, versioned transcript pairs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from itertools import groupby
from pathlib import Path

from wx_dlh import media, summary_cli
from wx_dlh.summarize import json_object

MODEL = "WX_DLH_WHISPER_MODEL"
VAD = "WX_DLH_WHISPER_VAD_MODEL"
MODELS = {
    MODEL: (
        "ggerganov/whisper.cpp",
        "ggml-large-v3-turbo-q5_0.bin",
        "394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2",
    ),
    VAD: (
        "ggml-org/whisper-vad",
        "ggml-silero-v5.1.2.bin",
        "29940d98d42b91fbd05ce489f3ecf7c72f0a42f027e4875919a28fb4c04ea2cf",
    ),
}
LANGUAGE = "auto"
FILTER_VERSION = 1
TIMEOUT = 600
TEXT = "transcript.txt"
DETAIL = "transcript.json"
SILENCE = "没有识别到语音"
MIN_CHARS = 16


class TranscribeError(RuntimeError):
    """Public diagnostics never include tool output."""


def workflow_env() -> dict[str, str]:
    """Empty exports mask any .env in the child. Never resolve relative workflow paths."""
    result = {}
    for key in MODELS:
        value = os.environ.get(key, "")
        result[key] = value if Path(value).is_absolute() else ""
    return result


def _version(path: Path):
    path = path.resolve()
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not os.access(path, os.R_OK):
        raise OSError
    return str(path), info.st_size, info.st_mtime_ns


def _model(key, env):
    value = env.get(key)
    if value:
        try:
            return _version(Path(value).expanduser())
        except (OSError, RuntimeError, ValueError):
            pass
    return None


def fingerprint(video: Path, env: Mapping[str, str]) -> str:
    inputs = [_version(video), *(_model(key, env) for key in MODELS), LANGUAGE, FILTER_VERSION]
    return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()


def _letters(text: str) -> str:
    return "".join(char for char in text if char.isalpha() or char.isdigit())


def _validate_text(text):
    if not isinstance(text, str) or "\0" in text or re.search(r"[\ud800-\udfff]", text):
        raise ValueError


def _segment(start, end, text):
    if type(start) is not int or type(end) is not int or not 0 <= start <= end:
        raise ValueError
    _validate_text(text)
    return {"start_ms": start, "end_ms": end, "text": text}


def _filter(segments):
    # Keep the segment index so a run crossing a boundary never moves surviving words.
    sentences = []
    for i, segment in enumerate(segments):
        prefix = ""
        for line in segment["text"].splitlines(keepends=True):
            for part in re.findall(r"[^。！？.!?]+[。！？.!?]*|[。！？.!?]+", line):
                key = _letters(part).casefold()
                if key:
                    sentences.append((key, i, prefix + part))
                    prefix = ""
                elif sentences and sentences[-1][1] == i:
                    previous, _, text = sentences[-1]
                    sentences[-1] = previous, i, text + part
                else:
                    prefix += part

    kept = [[] for _ in segments]
    for _, group in groupby(sentences, key=lambda item: item[0]):
        run = list(group)
        if len(run) < 3:
            for _, index, part in run:
                kept[index].append(part)
    result = []
    for segment, parts in zip(segments, kept, strict=True):
        text = " ".join("".join(parts).splitlines()).strip()
        if text:
            result.append(dict(segment, text=text))
    return result if sum(len(_letters(s["text"])) for s in result) >= MIN_CHARS else []


def _parse(path: Path):
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise TranscribeError("whisper-cli 输出 JSON 缺失") from None
    except OSError:
        raise TranscribeError("无法读取 whisper-cli 输出 JSON") from None
    try:
        data = json_object(raw)
        rows = data["transcription"]
        language = data.get("result", {}).get("language", "")
        _validate_text(language)
        if not isinstance(rows, list) or (rows and not language.strip()):
            raise ValueError
        segments = [
            _segment(row["offsets"]["from"], row["offsets"]["to"], row["text"]) for row in rows
        ]
        return language, _filter(segments)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise TranscribeError("whisper-cli 输出 JSON 格式错误") from None


def _timestamp(ms):
    seconds, fraction = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{fraction:03}"


def _render(segments):
    if not segments:
        return SILENCE + "\n"
    return "".join(
        f"[{_timestamp(s['start_ms'])} --> {_timestamp(s['end_ms'])}] {s['text']}\n"
        for s in segments
    )


def _document(digest, language, segments):
    return {
        "version": 1,
        "fingerprint": digest,
        "requested_language": LANGUAGE,
        "language": language,
        "has_speech": bool(segments),
        "segments": segments,
    }


def _read(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError
    return path.read_bytes().decode("utf-8")


def current(directory: Path, video: Path, env: Mapping[str, str] | None = None) -> dict | None:
    """Only a matching, complete pair is usable. Missing files cost no model lookups."""
    try:
        data = json_object(_read(directory / DETAIL))
        text = _read(directory / TEXT)
        language, segments = data["language"], data["segments"]
        _validate_text(language)
        if (
            type(data["version"]) is not int
            or type(data["has_speech"]) is not bool
            or not isinstance(segments, list)
        ):
            return None
        models = os.environ if env is None else env
        if data != _document(fingerprint(video, models), language, segments):
            return None
        for row in segments:
            line = row["text"]
            if (
                row != _segment(row["start_ms"], row["end_ms"], line)
                or line.splitlines() != [line]
                or not _letters(line)
            ):
                return None
        if segments and (
            not language.strip()
            or sum(len(_letters(s["text"])) for s in segments) < MIN_CHARS
            or any(_model(key, models) is None for key in MODELS)
        ):
            return None
        return data if text == _render(segments) else None
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None


def speech(directory, video, env=None) -> str:
    data = current(directory, video, env)
    if data is None and any(os.path.lexists(directory / name) for name in (TEXT, DETAIL)):
        print(
            f"未使用已有转写，请核对视频、{MODEL} 和 {VAD}，或重新运行 wx-dlh transcribe。",
            file=sys.stderr,
        )
    return "\n".join(s["text"] for s in data["segments"]) if data else ""


def _publish(directory, video, env, data, defer):
    directory.mkdir(parents=True, exist_ok=True)
    inputs = {video.resolve()}
    for key in MODELS:
        if model := _model(key, env):
            inputs.add(Path(model[0]))
    if any(directory.resolve() / name in inputs for name in (TEXT, DETAIL)):
        raise TranscribeError("转写输出不能覆盖视频或模型文件")
    with defer(), tempfile.TemporaryDirectory(dir=directory) as tmp:
        with defer(False):
            stage = Path(tmp)
            (stage / TEXT).write_bytes(_render(data["segments"]).encode())
            (stage / DETAIL).write_bytes((json.dumps(data, ensure_ascii=False) + "\n").encode())
            if current(stage, video, env) != data:
                raise TranscribeError("转写校验失败，请检查视频或模型是否已更改")

            # Back up only these two entries. Never follow a link into an unrelated file.
            for name in (TEXT, DETAIL):
                target = directory / name
                if target.is_symlink() or target.is_file():
                    shutil.copy2(target, stage / (name + ".old"), follow_symlinks=False)
                elif target.exists():
                    raise TranscribeError(f"无法替换 {name}")
            if fingerprint(video, env) != data["fingerprint"]:
                raise TranscribeError("视频或模型已更改，请重试")
        try:
            with defer(False):
                for name in (TEXT, DETAIL):
                    os.replace(stage / name, directory / name)
        except BaseException:
            # An interrupt can arrive just after rename, before a flag could be set.
            for name in (DETAIL, TEXT):
                if not (stage / name).exists():
                    backup = stage / (name + ".old")
                    if backup.exists() or backup.is_symlink():
                        os.replace(backup, directory / name)
                    else:
                        (directory / name).unlink()
            raise


def _tool(name):
    executable = shutil.which(name)
    if not executable:
        brew, arch = ("whisper.cpp", "whisper-cpp") if name == "whisper-cli" else ("ffmpeg",) * 2
        raise TranscribeError(f"缺少 {name}，请运行 brew install {brew} 或 pacman -S {arch}")
    return os.path.abspath(executable)


def _require(key, env):
    model = _model(key, env)
    if model is not None:
        return model[0]
    repo, name, checksum = MODELS[key]
    raise TranscribeError(
        f"请将 {key} 设为可读模型的绝对路径。在空目录手动下载并核对 SHA-256：\n"
        f"curl -fLO https://huggingface.co/{repo}/resolve/main/{name}\n"
        f"shasum -a 256 {name}  或  sha256sum {name}\n{checksum}  {name}\n"
        f'两个模型均匹配后设置 export {key}="$PWD/{name}"'
    )


def _check(name, code):
    if code < 0:
        raise TranscribeError(f"{name} 被信号 {-code} 终止")
    if code:
        raise TranscribeError(f"{name} 退出码 {code}")


def _probe_run(argv, **options):
    result = subprocess.run(argv, capture_output=True, text=True, errors="replace", **options)
    _check("ffprobe", result.returncode)
    return result


def _probe(video):
    _tool("ffprobe")
    try:
        info = media.probe(video, run=_probe_run)
    except (media.MediaError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        raise TranscribeError("ffprobe 探测视频失败") from None
    if not info.has_video:
        raise TranscribeError("ffprobe 未找到视频轨")
    return info.has_audio


@contextmanager
def _interrupts():
    """Protect process creation, rollback and cleanup while keeping waits interruptible."""
    pending = None
    deferred = False

    def check():
        if pending == signal.SIGINT:
            raise KeyboardInterrupt
        if pending:
            raise SystemExit(128 + pending)

    def stop(number, frame):
        nonlocal pending
        if not pending:
            pending = number
            if not deferred:
                check()

    @contextmanager
    def defer(enabled=True):
        nonlocal deferred
        previous = deferred
        try:
            deferred = enabled
            check()
            yield
        finally:
            deferred = previous
        check()

    with ExitStack() as stack:
        stack.callback(check)
        main = threading.current_thread() is threading.main_thread()
        if main and sys.platform in ("linux", "darwin"):
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                previous = signal.getsignal(sig)
                if sig != signal.SIGTERM and previous == signal.SIG_IGN:
                    continue
                stack.callback(signal.signal, sig, previous)
                signal.signal(sig, stop)
        yield defer


def _run(name, argv, cwd, defer):
    try:
        taskkill, group = summary_cli._isolation(argv)
        child = None
        try:
            with defer():
                child = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    shell=False,
                    **group,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            code = child.wait(timeout=TIMEOUT)
        except BaseException:
            # A workflow parent allows only three seconds before killing this step.
            if child is not None:
                summary_cli._kill_tree(child, taskkill, cwd, None)
                child.wait(timeout=1)
            raise
        _check(name, code)
    except subprocess.TimeoutExpired:
        raise TranscribeError(f"{name} 超时（{TIMEOUT} 秒）") from None
    except (OSError, summary_cli.SummarizeError):
        raise TranscribeError(f"无法运行 {name}") from None


def _recognize(video, env, defer):
    ffmpeg, whisper = _tool("ffmpeg"), _tool("whisper-cli")
    model, vad = _require(MODEL, env), _require(VAD, env)
    with defer(), tempfile.TemporaryDirectory(prefix="wx-dlh-speech-") as tmp, defer(False):
        wav = str(Path(tmp) / "in.wav")
        out = Path(tmp) / "out"
        _run(
            "ffmpeg",
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(video),
                "-map",
                "0:a:0",
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                wav,
            ],
            tmp,
            defer,
        )
        _run(
            "whisper-cli",
            [
                whisper,
                "-m",
                model,
                "-l",
                LANGUAGE,
                "-t",
                "4",
                "--vad",
                "-vm",
                vad,
                "-oj",
                "-of",
                str(out),
                "-np",
                "-f",
                wav,
            ],
            tmp,
            defer,
        )
        return _parse(out.with_suffix(".json"))


def transcribe(video: Path, directory: Path, env: Mapping[str, str], *, redo=False):
    try:
        if video.stem in (".", "..") or re.match(r"^[a-zA-Z][\w+.-]+:/", video.as_posix()):
            raise ValueError
        video = video.absolute()
        digest = fingerprint(video, env)
    except (OSError, RuntimeError, ValueError):
        raise TranscribeError("请提供可读的本地视频文件") from None
    if not redo and current(directory, video, env):
        return
    with _interrupts() as defer:
        language, segments = _recognize(video, env, defer) if _probe(video) else ("", [])
        _publish(directory, video, env, _document(digest, language, segments), defer)
