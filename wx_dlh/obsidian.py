"""Publish an integrity-checked region in a private Obsidian note."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import unicodedata
from contextlib import contextmanager, suppress
from datetime import UTC, date, datetime
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from wx_dlh import postprocess
from wx_dlh.decrypt import looks_like_mp4

VAULT = "WX_DLH_OBSIDIAN_VAULT"
SUBDIR = "WX_DLH_OBSIDIAN_SUBDIR"
REASONS = {
    30: "note markers invalid",
    31: "note changed",
    32: "summary unavailable",
    33: "note write failed",
}
FIELDS = ("title", "author", "date", "source", "sha256", "video", "date_basis")


class NoteError(Exception):
    def __init__(self, code):
        self.code = code


def valid_metadata(data):
    if data.get("source", "local") not in ("capture", "download", "Redroid", "local"):
        return False
    day = data.get("card_date", "")
    if day == "":
        return True
    if not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}(-[0-9]{2})?", day):
        return False
    try:
        date.fromisoformat(day + "-01" if len(day) == 7 else day)
    except ValueError:
        return False
    return True


def metadata(data):
    return {
        "title": data["title"] if data["title"].strip() else "",
        "author": data["author"] if data["author"].strip() else "",
        "source": data.get("source", "local"),
        "card_date": data.get("card_date", ""),
    }


def _components(raw):
    for name in raw.split("/"):
        if (
            not name.strip()
            or name in (".", "..")
            or "\\" in name
            or PureWindowsPath(name).drive
            or any(unicodedata.category(c) in ("Cc", "Cs") for c in name)
        ):
            raise ValueError
        yield name


@contextmanager
def _folder(target):
    """Walk raw components from the root. Keep the final directory pinned until publication."""
    vault, subdir = target
    key = VAULT
    fd = None
    try:
        try:
            if os.open not in os.supports_dir_fd or not vault.startswith("/"):
                raise ValueError
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            fd = os.open("/", flags)
            for key, raw in [(VAULT, vault[1:]), (SUBDIR, subdir)]:
                if key == VAULT and vault == "/":
                    continue
                for part in _components(raw):
                    child = os.open(part, flags, dir_fd=fd)
                    os.close(fd)
                    fd = child
        except (AttributeError, NotImplementedError, OSError, ValueError):
            raise ValueError(f"{key}: invalid or unsafe directory") from None
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def settings():
    target = os.getenv(VAULT, ""), os.getenv(SUBDIR, "")
    with _folder(target):
        return target


@contextmanager
def _regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError
        yield stream


def video_digest(video: Path) -> str:
    if video.suffix.lower() != ".mp4" or video.stem in (".", ".."):
        raise ValueError
    with _regular(video) as stream:
        if not looks_like_mp4(stream.read(8)):
            raise ValueError
        stream.seek(0)
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _literal(text):
    return (
        text.replace("`", "｀")
        .replace("~", "～")
        .replace("<%", "＜%")
        .replace("%>", "%＞")
        .replace("wx-dlh:begin", "wx-dlh：begin")
        .replace("wx-dlh:end", "wx-dlh：end")
    )


def _quoted(value):
    return re.sub(
        r"[\x7f-\x9f\u2028\u2029]",
        lambda m: f"\\u{ord(m[0]):04x}",
        json.dumps(value, ensure_ascii=False),
    )


def _render(video, digest, directory, info):
    path = directory / "summary.md"
    try:
        with _regular(path) as stream:
            text = stream.read().decode("utf-8")
        if not text.strip():
            raise ValueError
    except (OSError, ValueError):
        raise NoteError(32) from None
    day = info["card_date"]
    if day:
        basis = "card_month" if len(day) == 7 else "card_day"
    else:
        basis = "file_mtime_utc"
        seconds = video.stat().st_mtime_ns // 1_000_000_000
        day = datetime.fromtimestamp(seconds, UTC).date().isoformat()
    values = (
        _literal(info["title"]),
        _literal(info["author"]),
        day,
        info["source"],
        digest,
        video.resolve(strict=True).as_uri(),
        basis,
    )
    props = "".join(f"{k}: {_quoted(v)}\n" for k, v in zip(FIELDS, values, strict=True))
    body = "".join(_literal(line) for line in text.splitlines(keepends=True))
    if not body.endswith("\n"):
        body += "\n"
    region = f"# wx-dlh:begin v1 {digest}\n{props}---\n{body}".encode()
    checksum = hashlib.sha256(region).hexdigest()
    return b"---\n" + region + f"<!-- wx-dlh:end v1 {digest} {checksum} -->".encode()


def _split(raw, digest):
    if raw is None:
        return None, b"\n"
    if (
        not raw.startswith(f"---\n# wx-dlh:begin v1 {digest}\n".encode())
        or raw.count(b"wx-dlh:begin") != 1
        or raw.count(b"wx-dlh:end") != 1
    ):
        raise NoteError(30)
    marker = re.search(rb"(?m)^<!-- wx-dlh:end v1 ([0-9a-f]{64}) ([0-9a-f]{64}) -->(?=\r?$)", raw)
    if not marker or marker[1] != digest.encode():
        raise NoteError(30)
    region = raw[4 : marker.start()]
    if hashlib.sha256(region).hexdigest().encode() != marker[2]:
        raise NoteError(30)
    lines = region.split(b"\n", len(FIELDS) + 2)
    if len(lines) != len(FIELDS) + 3 or lines[-2] != b"---" or not lines[-1].strip():
        raise NoteError(30)
    for key, line in zip(FIELDS, lines[1:-2], strict=True):
        if not line.startswith(f'{key}: "'.encode()) or not line.endswith(b'"'):
            raise NoteError(30)
    return raw[: marker.end()], raw[marker.end() :]


def _snapshot(fd, name):
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None, None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as f:
        if not os.path.samestat(info, os.fstat(f.fileno())):
            raise NoteError(31)
        return (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns), f.read()


def _publish(target, fd, name, before, content):
    tmp = f".wx-dlh-{uuid4().hex}.tmp"
    stream = os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd), "wb")
    created = os.fstat(stream.fileno())
    try:
        with stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            with _folder(target) as current:
                if not os.path.samestat(os.fstat(fd), os.fstat(current)):
                    raise NoteError(31)
                identity, pending = _snapshot(fd, tmp)
                if pending != content or identity[:2] != (created.st_dev, created.st_ino):
                    raise NoteError(31)
                if _snapshot(fd, name) != before:
                    raise NoteError(31)
        except (OSError, ValueError):
            raise NoteError(31) from None
        if before[0] is None:
            try:
                os.link(tmp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError:
                raise NoteError(31) from None
        else:
            os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        with suppress(FileNotFoundError):
            if os.path.samestat(created, os.stat(tmp, dir_fd=fd, follow_symlinks=False)):
                os.unlink(tmp, dir_fd=fd)


def _note(target, video, directory, info, *, check):
    digest = video_digest(video)
    name = f"{digest}.md"
    with _folder(target) as fd:
        before = _snapshot(fd, name)
        old, extra = _split(before[1], digest)
        new = _render(video, digest, directory, info)
        if check:
            return new == old
        _publish(target, fd, name, before, new + extra)


def current(job, directory):
    try:
        return _note(settings(), Path(job["video"]), directory, metadata(job), check=True)
    except (NoteError, ValueError, OSError, OverflowError, RuntimeError):
        return False


def command(args):
    try:
        target = settings()
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    info = {k: os.getenv("WX_DLH_" + k.upper(), "") for k in ("title", "author", "card_date")}
    info["source"] = os.getenv("WX_DLH_SOURCE") or "local"
    if not valid_metadata(info):
        print("WX_DLH_SOURCE or WX_DLH_CARD_DATE: invalid metadata", file=sys.stderr)
        return 2
    try:
        directory = postprocess.bundle_dir(args.out, args.video)
        _note(target, args.video, directory, metadata(info), check=False)
        return 0
    except NoteError as exc:
        code = exc.code
    except (OSError, ValueError, OverflowError, RuntimeError):
        code = 33
    print(REASONS[code], file=sys.stderr)
    return code
