"""Read one owner-opened Channels card from the M5 Redroid tablet."""

from __future__ import annotations

import argparse
import errno
import hashlib
import inspect
import json
import math
import os
import re
import struct
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from operator import mul, sub
from pathlib import Path
from statistics import median, median_low, pstdev
from tempfile import TemporaryDirectory

from wx_dlh import downloader, extract, frames, media, pipeline, postprocess
from wx_dlh.capture import CaptureLog

SHARE_FIELDS = {"share_link", "share_reason"}
SHARE_REASONS = ("icon", "denied", "menu", "stale", "empty", "format")
SHARE_LINK = re.compile(r"https://weixin\.qq\.com/sph/[A-Za-z0-9]{1,64}")


def share(link=None, reason="format"):
    if link is not None and SHARE_LINK.fullmatch(link):
        return dict(share_link=link, share_reason=None)
    return dict(share_link=None, share_reason=reason)


def valid_share(row):
    if SHARE_FIELDS.isdisjoint(row):
        return True
    if not SHARE_FIELDS.issubset(row):
        return False
    link, reason = row["share_link"], row["share_reason"]
    if link is None:
        return reason in SHARE_REASONS
    return reason is None and isinstance(link, str) and SHARE_LINK.fullmatch(link) is not None


def card_date(value: str) -> str:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD")
    return date.fromisoformat(value).isoformat()


def opened_at_ns(value: str) -> int:
    if not re.fullmatch(r"[0-9]+", value):
        raise argparse.ArgumentTypeError("expected non-negative Unix nanoseconds")
    return int(value)


def utf8(value: str) -> str:
    value.encode("utf-8")
    return value


def target(value: str) -> str:
    if ".." in value or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise argparse.ArgumentTypeError("invalid target")
    return value


def serial(value: str) -> str:
    target(value.replace(":", "-"))
    return value


def _vm_reader(tablet, request, output, opened_at=None, late_root=None):
    """Self-contained Linux guest code. Identify files by opaque versions, never paths."""
    import errno
    import hashlib
    import json
    import os
    import re
    import stat
    import subprocess
    from contextlib import ExitStack, contextmanager

    def docker(*args):
        return subprocess.check_output(
            ["docker", *args], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10
        )

    def safe(name):
        if not name or name == "." or ".." in name or "/" in name or "\\" in name:
            raise SystemExit(21)
        return name

    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", safe(tablet)):
        raise SystemExit(21)
    if request != "scan" and not re.fullmatch(r"(video|image)-[0-9a-f]{64}", request):
        raise SystemExit(21)
    if opened_at is not None:
        if not re.fullmatch("[0-9]+", opened_at):
            raise SystemExit(21)
        opened_at = int(opened_at)
    if late_root is not None and (
        not re.fullmatch("[0-9a-f]{64}", late_root)
        or opened_at is None
        or not request.startswith("video-")
    ):
        raise SystemExit(21)
    mounts = json.loads(
        docker("inspect", "--type=container", "--format", "{{json .Mounts}}", tablet)
    )
    sources = [m for m in mounts if m["Destination"] == "/data"]
    if len(sources) != 1 or sources[0]["Type"] != "bind":
        raise SystemExit(21)
    data = sources[0]["Source"]
    if not data.startswith("/") or data == "/":
        raise SystemExit(21)

    roots = set()
    active = set()
    base = "/data/com.tencent.mm/cache/"
    pattern = re.compile(r"([a-fA-F0-9]{32})/finder/([^/]+)/(.*)", re.S)
    for pid in docker("top", tablet, "-eo", "pid").decode().split()[1:]:
        if not pid.isdecimal():
            raise SystemExit(21)
        proc = "/proc/" + pid
        try:
            with open(proc + "/cmdline", "rb") as cmd:
                if cmd.read(64).split(b"\0", 1)[0] != b"com.tencent.mm":
                    continue
        except FileNotFoundError:
            continue
        for fd in os.listdir(proc + "/fd"):
            try:
                link = os.readlink(proc + "/fd/" + fd)
            except FileNotFoundError:
                continue
            for prefix in (data + base, "/data" + base):
                if link.startswith(prefix) and (match := pattern.fullmatch(link[len(prefix) :])):
                    root, folder, name = match.groups()
                    if folder in ("video", "image"):
                        active.add((folder, safe(name)))
                    if name and folder not in (".", ".."):
                        roots.add(root)

    if len(roots) > 1:
        raise SystemExit(24)
    parts = (data + base).split("/")[1:-1]
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOATIME

    @contextmanager
    def directory(*suffix):
        with ExitStack() as stack:
            parent = None
            path = ["/", *parts, *suffix]
            for index, part in enumerate(path):
                mode = flags if index == len(path) - 1 else os.O_RDONLY | os.O_NOFOLLOW
                parent = os.open(
                    "/" if parent is None else safe(part), mode | os.O_DIRECTORY, dir_fd=parent
                )
                stack.callback(os.close, parent)
            yield parent

    def version(folder, name, st):
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise SystemExit(21)
        fields = (root, name, st.st_dev, st.st_ino, st.st_size)
        # WeChat updates picture timestamps in batches as pages are shown.
        if folder == "video":
            fields += (st.st_mtime_ns, st.st_ctime_ns)
        return folder + "-" + hashlib.sha256(ascii(fields).encode()).hexdigest()

    def header(fd, start, limit):
        raw = os.pread(fd, 16, start)
        length = int.from_bytes(raw[:4], "big")
        size = 16 if length == 1 else 8
        if len(raw) < size or start + size > limit:
            raise SystemExit(23)
        if length == 1:
            length = int.from_bytes(raw[8:16], "big")
        if length < size:
            raise SystemExit(23)
        return raw[4:8], start + size, start + length

    def duration(fd, offset, end):
        while offset < end:
            kind, payload, offset = header(fd, offset, end)
            if offset > end:
                return None
            if kind == b"mvhd":
                buf = os.pread(fd, min(32, offset - payload), payload)
                if not buf or buf[0] not in (0, 1):
                    return None
                pos, width = (20, 8) if buf[0] else (12, 4)
                if len(buf) >= pos + width + 4:
                    scale = int.from_bytes(buf[pos : pos + 4], "big")
                    ticks = int.from_bytes(buf[pos + 4 : pos + 4 + width], "big")
                    if scale and ticks != 2 ** (8 * width) - 1:
                        return ticks / scale
                return None
        return None

    def progress(fd, size):
        try:
            hole = os.lseek(fd, 0, os.SEEK_HOLE)
        except (AttributeError, OSError):
            raise SystemExit(23) from None
        end = 0
        seen = set()
        seconds = None
        while end < size:
            kind, payload, end = header(fd, end, size)
            seen.add(kind)
            # An earlier hole in mdat need not cover a separately cached movie header.
            if (
                kind == b"moov"
                and payload < end <= size
                and (hole >= end or (hole < payload and os.lseek(fd, payload, os.SEEK_HOLE) >= end))
            ):
                seconds = duration(fd, payload, end)
        if end <= size and not {b"ftyp", b"moov", b"mdat"} <= seen:
            raise SystemExit(23)
        have = min(size, hole, end)
        return dict(
            have=have, need=end, reason="hole" if hole < size else "size", duration_s=seconds
        )

    def inspect_file(parent, folder, name, *, copy, closed=False):
        optional = folder == "video" and opened_at is not None and name not in opened
        try:
            st = os.stat(safe(name), dir_fd=parent, follow_symlinks=False)
            if closed and st.st_mtime_ns < opened_at:
                return None
            token = version(folder, name, st)
        except (FileNotFoundError, SystemExit):
            if optional:
                return None
            raise
        if copy and request != token:
            return None
        item = dict(token=token, size=st.st_size)
        if folder == "image" and not copy:
            item["st_mtime_ns"] = st.st_mtime_ns
            return item

        def check(current, allow_growth):
            if closed and (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1):
                raise SystemExit(22)
            if version(folder, name, current) != token and not (
                allow_growth and os.path.samestat(st, current) and current.st_size >= st.st_size
            ):
                raise SystemExit(22)

        try:
            fd = os.open(name, flags, dir_fd=parent)
        except OSError as exc:
            if closed and exc.errno == errno.ELOOP:
                raise SystemExit(22) from None
            raise
        try:
            check(os.fstat(fd), not copy and not closed)
            if folder == "video":
                item.update(progress(fd, st.st_size))
                item["identity"] = hashlib.sha256(
                    ascii((st.st_dev, st.st_ino)).encode()
                ).hexdigest()
            partial = folder == "video" and item["have"] < item["need"]
            if copy:
                if partial:
                    raise SystemExit(22)
                digest = hashlib.sha256()
                remaining = st.st_size
                while remaining:
                    chunk = os.pread(fd, min(remaining, 1 << 20), st.st_size - remaining)
                    if not chunk:
                        raise SystemExit(22)
                    digest.update(chunk)
                    output.write(chunk)
                    remaining -= len(chunk)
            # Rewalk from the mount as well as checking the still-open descriptor.
            with directory(root, "finder", folder) as current:
                after = os.stat(name, dir_fd=current, follow_symlinks=False)
                # Only an incomplete scan can report the prefix at the original size.
                check(after, partial)
                check(os.fstat(fd), partial)
            if copy:
                output.write(digest.digest())
            return item
        finally:
            os.close(fd)

    videos, pictures = [], []
    music = "finder_video_img_bgm_"
    opened = [n for f, n in active if f == "video" and not n.startswith(music)]

    def closed_video(parent, name):
        try:
            item = inspect_file(parent, "video", name, copy=False, closed=True)
        except SystemExit as exc:
            if exc.code not in (21, 22, 23):
                raise
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
            return None
        else:
            return item if item and item["have"] == item["need"] else None
        return None

    def closed_videos():
        items = {}
        try:
            with directory(root, "finder", "video") as parent:
                for name in os.listdir(parent):
                    if name.startswith(music) or ("video", name) in active:
                        continue
                    item = closed_video(parent, name)
                    if item:
                        items[name] = item
        except (FileNotFoundError, NotADirectoryError) as exc:
            if exc.filename not in (root, "finder", "video"):
                raise
        return items

    closed = {}
    if roots:
        root = next(iter(roots))
        if opened_at is not None and request == "scan":
            closed = closed_videos()
    else:
        # Establish uniqueness from complete files alone, before consulting the token.
        if opened_at is not None and not request.startswith("image-"):
            try:
                with directory() as cache:
                    names = os.listdir(cache)
            except FileNotFoundError:
                names = []
            for root in names:
                if not re.fullmatch("[a-fA-F0-9]{32}", root):
                    continue
                if items := closed_videos():
                    if closed:
                        closed = {}
                        break
                    selected, closed = root, items
        if not closed:
            if request != "scan":
                raise SystemExit(22)
            output.write(b"null")
            return
        root = selected
    root_digest = hashlib.sha256(root.encode()).hexdigest()
    if late_root and root_digest != late_root:
        # A different account invalidates the attempt, not just this candidate.
        raise SystemExit(25)
    late = bool(late_root) or not roots

    for folder, items in (("video", videos), ("image", pictures)):
        if not roots and request == "scan":
            break
        if request != "scan" and not request.startswith(folder + "-"):
            continue
        if folder == "video" and request == "scan" and not opened:
            continue
        try:
            with directory(root, "finder", folder) as parent:
                if not roots:
                    names = closed
                elif folder == "video" and request == "scan":
                    names = opened
                else:
                    names = os.listdir(parent)
                for name in names:
                    if folder == "image" and not name.startswith("finder_image_full_image_"):
                        continue
                    if folder == "video" and name.startswith(music):
                        continue
                    if late and name in opened:
                        continue
                    item = inspect_file(parent, folder, name, copy=request != "scan", closed=late)
                    if item is not None:
                        if request != "scan":
                            return
                        items.append(item)
        except FileNotFoundError as exc:
            # A video-only cache may not have an image directory yet. A listed
            # original disappearing while we inspect it is a source change.
            if (
                folder != "image"
                or exc.filename != "image"
                or request != "scan"
                or any(f == "image" for f, _ in active)
            ):
                raise
    if request != "scan":
        raise SystemExit(22)
    result = dict(
        videos=videos,
        pictures=pictures,
        media_open=bool(active),
        root=root_digest,
    )
    if not roots:
        result["root_from_dir"] = True
    if closed:
        result["late"] = list(closed.values())
    output.write(json.dumps(result).encode())


def vm_script() -> bytes:
    # Send just the stdlib-only reader. Never pass a host or cache path to sudo.
    return (
        inspect.getsource(_vm_reader)
        + """
import sys
try:
    _vm_reader(sys.argv[1], sys.argv[2], sys.stdout.buffer, *sys.argv[3:])
except FileNotFoundError:
    sys.exit(22)
except (NotADirectoryError, IsADirectoryError):
    sys.exit(21)
except Exception:
    sys.exit(20)
"""
    ).encode()


class Stop(Exception):
    def __init__(self, reason, kind=None, **progress):
        self.reason = reason
        self.kind = kind
        self.progress = progress


class GuestError(Stop):
    def __init__(self, code):
        self.code = code
        errors = {
            21: "unsafe_path",
            22: "source_changed",
            23: "unsupported",
            24: "multiple_candidates",
            25: "source_changed",
        }
        super().__init__(errors.get(code, "tool_error"))


def binary(name, args, *, script=None, out=subprocess.PIPE):
    stdin = {"input": script} if script is not None else {"stdin": subprocess.DEVNULL}
    proc = subprocess.run(
        [media.find_tool(name), *args],
        **stdin,
        stdout=out,
        stderr=subprocess.DEVNULL,
        timeout=180 if out != subprocess.PIPE else 30,
    )
    if proc.returncode:
        if script:
            raise GuestError(proc.returncode)
        raise Stop("tool_error")
    return proc.stdout


def guest(args, request="scan", out=subprocess.PIPE, *, late_root=None):
    params = [args.tablet, request]
    if args.command == "redroid-run":
        params.append(str(args.opened_at_ns))
        if late_root:
            params.append(late_root)
    return binary(
        "limactl",
        ["shell", "--workdir", "/", args.vm, "sudo", "python3", "-I", "-", *params],
        script=vm_script(),
        out=out,
    )


def screenshot(args, path):
    png = binary("adb", ["-s", args.serial, "exec-out", "screencap", "-p"])
    if not png.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR") or png[16:24] != struct.pack(
        ">II", 1168, 1866
    ):
        raise Stop("unsupported")
    path.write_bytes(png)


@contextmanager
def writer(directory, *, single=False):
    """Lock the directory inode. Replacing a journal must not release the lock."""
    if directory.is_symlink() and not single:
        raise Stop("unsafe_path")
    try:
        import fcntl
    except ImportError:
        if not single:
            raise Stop("tool_error") from None
        yield
        return

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if single:
        directory = directory.resolve(strict=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("busy") from None
        except OSError as exc:
            if not single or exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP):
                raise
        yield
    finally:
        os.close(fd)


def save_result(args):
    if args.command == "redroid-run":
        args.picture_hit = False
    result = dict(
        status="error",
        kind=None,
        have=None,
        need=None,
        duration_s=None,
        path=None,
        sha256=None,
        reason=None,
    )
    code = 1
    # Serial CLI invocation. Restrict new files, including CaptureLog and OCR output.
    mask = os.umask(0o077)
    try:
        with ExitStack() as stack:
            if not hasattr(args, "before_publish"):
                stack.enter_context(writer(args.settings.capture_dir, single=True))
            temp = stack.enter_context(TemporaryDirectory())
            saved = _save(args, Path(temp))
        result.update(saved)
        code = 0
    except Stop as exc:
        result.update(reason=exc.reason, kind=exc.kind, **exc.progress)
        if exc.reason in {"hole", "size", "missing_pages"}:
            code, result["status"] = 3, "incomplete"
        elif exc.reason in {"no_match", "close_scores", "multiple_candidates", "order_unconfirmed"}:
            code, result["status"] = 4, "ambiguous"
        elif exc.reason == "no_active_media":
            code, result["status"] = 5, "nothing_playing"
    except (OSError, media.MediaError, subprocess.SubprocessError, ValueError, OverflowError):
        result["reason"] = "tool_error"
    finally:
        os.umask(mask)
    if code == 0 and result["status"] == "saved" and result["kind"] == "video":
        from wx_dlh import workflow

        workflow.notify_saved(
            result["path"],
            args.title,
            args.author,
            settings=args.settings,
            source="Redroid",
            card_date=args.card_date[:7] if args.command == "redroid-run" else args.card_date,
        )
    return code, result


def command(args):
    if args.share_link is not None:
        args.share = share(args.share_link)
    code, result = save_result(args)
    if args.share_link is not None:
        if result["status"] == "already_saved":
            print("Already saved. Share link was not recorded.", file=sys.stderr)
        elif args.share["share_reason"]:
            print("Invalid share link. Ignoring the supplied value.", file=sys.stderr)
    print(json.dumps(result, allow_nan=False))
    return code


def text_run(argv, **kwargs):
    result = media.run_default(argv, stdin=subprocess.DEVNULL, **kwargs)
    # Tesseract may exit successfully when only one of the two languages loaded.
    if any(
        msg in (result.stderr or "")
        for msg in ("Failed loading language", "Error opening data file")
    ):
        raise Stop("tool_error")
    return result


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def receive(args, item, path, *, late_root=None):
    token = item["token"]
    if not re.fullmatch(r"(video|image)-[0-9a-f]{64}", token):
        raise Stop("unsafe_path")
    with path.open("x+b") as stream:
        guest(args, token, stream, late_root=late_root)
        if stream.tell() != item["size"] + 32:
            raise Stop("hash_mismatch")
        stream.seek(item["size"])
        expected = stream.read().hex()
        stream.truncate(item["size"])
    if sha256(path) != expected:
        raise Stop("hash_mismatch")
    return expected


def _detail_crop(w, h, x, y, grid=1):
    width, height = round(w / 8), round(h / 8)
    if min(width, height) < 8:
        raise Stop("unsupported")
    width, height = (round(d / grid) * grid for d in (width, height))
    # Mixed differences cancel straight horizontal and vertical bar edges.
    filters = (
        f"crop={w}:{h}:{x}:{y}:exact=1,"
        f"scale={width}:{height}:flags=area,format=gray,"
        "convolution=0m='1 0 -1 0 0 0 -1 0 1':0rdiv=0.5:0bias=128"
    )
    if grid > 1:
        # One shared pixel stabilizes blank cells with ~1/3 variance at the σ=1 detail cutoff.
        pixels = (width // grid) * (height // grid)
        gray = 128 + int(math.sqrt(pixels / 3))
        color = f"{gray:02x}" * 3
        filters += f",untile={grid}x{grid},drawbox=0:0:1:1:0x{color}:fill,format=gray"
    return filters


def _detail_filters(info, grid=1):
    """Use the same visible rectangle for correlation and changes between frames."""
    if min(info.width, info.height) <= 0:
        raise Stop("unsupported")
    scale = min(1168 / info.width, 1868 / info.height)
    w, h = round(info.width * scale), round(info.height * scale)
    x, y = 584 - w // 2, 888 - h // 2
    top, bottom = max(240, y), min(1380, y + h)
    candidate = f"scale={w}:{h}," + _detail_crop(w, bottom - top, 0, top - y, grid)
    reference = _detail_crop(w, bottom - top, x, top, grid)
    return candidate, reference, round(w / 8) * round((bottom - top) / 8)


def _video_range(start):
    return ["-ss", f"{start:.6f}", "-t", "10"]


def late_run(argv, **kwargs):
    # A decoder rejecting an optional file is local to that candidate. Launch
    # failures and timeouts still propagate as tool failures.
    result = text_run(argv, **kwargs)
    if result.returncode:
        raise Stop("unsupported", "video")
    return result


def similarity(info, screen, *, video, start=None, grid=1, spare=0, late=False):
    candidate, reference, _ = _detail_filters(info, grid)
    seek = _video_range(start) if video and start is not None else []
    size = grid * grid
    sync = "eof_action=repeat"
    if start is not None:
        clock = ",settb=1/1000,setpts=N"
        candidate += clock
        reference += f",loop=-1:{size}" + clock
        sync = "shortest=1"
    filters = f"[0:v:0]{candidate}[c];[1:v:0]{reference}[s];[c][s]corr={sync},metadata=print:file=-"
    stdout = media.run_tool(
        "ffmpeg",
        [
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            *seek,
            "-i",
            str(info.path),
            "-i",
            str(screen),
            "-filter_complex",
            filters,
            "-an",
            "-f",
            "null",
            "-",
        ],
        run=late_run if late else text_run,
        timeout=max(180, info.duration) if video else 180,
    )
    scores = [float(v) for v in re.findall(r"^lavfi\.corr\.corr_avg=(\S+)", stdout, re.M)]
    times = re.findall(r"^frame:.*pts_time:(\S+)", stdout, re.M)
    if late and not scores:
        raise Stop("unsupported", "video")
    if not scores or len(scores) != len(times) or len(scores) % size:
        raise Stop("tool_error")
    scores = [v if math.isfinite(v) else -math.inf for v in scores]
    samples = [
        (sorted(scores[i : i + size])[spare], float(times[i])) for i in range(0, len(scores), size)
    ]
    # The first equal sample is closest to a held frame's timestamp.
    score, at = max(samples, key=lambda pair: pair[0])
    return (score, at, samples) if math.isfinite(score) else (0.0, 0.0, samples)


@dataclass(frozen=True)
class Candidate:
    info: media.MediaInfo
    digest: str
    late: bool = False


def match(screen, *, pictures=(), videos=(), unread_bar=False, moments=None):
    scores = {}
    for candidates, video in ((pictures, False), (videos, True)):
        for item in candidates:
            if item.digest not in scores:
                try:
                    score, at, samples = similarity(item.info, screen, video=video, late=item.late)
                except Stop as exc:
                    if item.late and exc.reason == "unsupported":
                        continue
                    raise
                scores[item.digest] = score, item, at, samples
    ranked = sorted(scores.values(), key=lambda pair: pair[0], reverse=True)
    if not ranked or ranked[0][0] < 0.50:
        return None
    best, winner, at, samples = ranked[0]
    if winner in pictures:
        if unread_bar:
            raise Stop("order_unconfirmed", "pictures")
        if any(score >= 0.50 and item in videos for score, item, *_ in ranked):
            raise Stop("multiple_candidates")
        if sum(c.digest == winner.digest for c in pictures) > 1:
            raise Stop("multiple_candidates", "pictures")
    if len(ranked) > 1 and best - ranked[1][0] < 0.10 - 1e-12:
        raise Stop("close_scores", "video" if winner in videos else "pictures")
    start = round(max(0, at - 5), 6)
    passed = []
    for grid, spare in ((3, 0), (9, 10)):
        score, _, cells = similarity(
            winner.info,
            screen,
            video=winner in videos,
            start=start,
            grid=grid,
            spare=spare,
            late=winner.late,
        )
        if score < 0.50:
            return None
        passed.append({i for i, (value, _) in enumerate(cells) if value >= 0.50})
    if moments is not None and winner in videos and (indices := passed[0] & passed[1]):
        candidate, reference, size = _detail_filters(winner.info)
        picture = _gray_crop(screen, reference, size)
        try:
            raw = _gray_crop(winner.info.path, candidate, size, _video_range(start))
        except Stop as exc:
            if winner.late and exc.reason == "tool_error":
                return None
            raise
        # setpts=N numbers the cells. Only the whole-frame pass retains video timestamps.
        times = [t for _, t in samples if t >= start]
        frames = []
        for i in indices:
            offset = min(i * size, len(raw) - size)
            frames.append((times[min(i, len(times) - 1)], raw[offset : offset + size]))
        moments[screen] = picture, frames
    return winner


def _same_change(frame, prior, y):
    x = list(map(sub, frame, prior))
    n = len(x)

    def cov(a, b):
        # The shared variance lets two still pictures agree even with no motion to correlate.
        return sum(map(mul, a, b)) / n - sum(a) * sum(b) / n**2 + 1 / 3

    return cov(x, y) / math.sqrt(cov(x, x) * cov(y, y)) >= 0.50


def follows_clock(screens, moments, duration):
    previous = None
    kept = []
    for screen, captured in screens.items():
        if screen not in moments:
            if nearly_plain(screen):
                continue
            return False
        picture, frames = moments[screen]
        if previous is not None:
            when, last_picture = previous
            gap = captured - when
            change = list(map(sub, picture, last_picture))
            frames = [
                (t, frame)
                for t, frame in frames
                if any(
                    abs(math.remainder(t - p - gap, duration)) <= 0.6 + 1e-9
                    and _same_change(frame, prior, change)
                    for p, prior in kept
                )
            ]
            if not frames:
                return False
        kept, previous = frames, (captured, picture)
    return bool(kept)


def filename(record):
    slug = downloader.slugify(record["title"]) or downloader.slugify(record["author"]) or "video"
    base = f"{record['card_date']}-{slug}-{record['sha256'][:10]}"
    return base + ".mp4" if record["kind"] == "video" else base


def valid_record(record):
    if not isinstance(record, dict) or record.get("source") != "Redroid" or not valid_share(record):
        return False
    if not all(
        isinstance(record.get(k), str)
        for k in ("kind", "name", "sha256", "title", "author", "card_date", "saved_at")
    ):
        return False
    if not is_digest(record["sha256"]) or record["name"] != filename(record):
        return False
    try:
        card_date(record["card_date"])
        stamp = datetime.fromisoformat(record["saved_at"])
    except (ValueError, argparse.ArgumentTypeError):
        return False
    if stamp.utcoffset() != UTC.utcoffset(None) or "duration_s" not in record:
        return False
    seconds = record["duration_s"]
    if record["kind"] == "pictures":
        pages = record.get("pages")
        if seconds is not None or not isinstance(pages, list) or not pages:
            return False
        for i, page in enumerate(pages, 1):
            if (
                not isinstance(page, dict)
                or page.get("file") != f"page-{i:03d}.png"
                or not is_digest(page.get("sha256"))
                or not is_digest(page.get("png_sha256"))
            ):
                return False
        return group_hash(p["sha256"] for p in pages) == record["sha256"]
    return (
        record["kind"] == "video"
        and type(seconds) in (int, float)
        and math.isfinite(seconds)
        and seconds > 0
    )


def records(directory, *, polling=False):
    """A poll may overlap an append. A serial save cannot safely ignore a broken log."""
    for log in pipeline.capture_logs(directory, name="redroid"):
        try:
            if log.is_symlink() or not log.is_file():
                raise OSError
            with log.open("rb") as stream:
                for line in stream:
                    try:
                        if not line.endswith(b"\n"):
                            raise ValueError
                        row = json.loads(line)
                        if not valid_record(row):
                            raise ValueError
                    except (ValueError, OverflowError, RecursionError):
                        if not polling:
                            raise Stop("conflict") from None
                        continue
                    yield row
        except OSError:
            if not polling:
                raise Stop("conflict") from None


def destination(settings, record):
    if record["kind"] == "video":
        return settings.download_dir.absolute() / record["name"]
    return postprocess.bundle_dir(settings.process_dir.absolute(), Path(record["name"] + ".mp4"))


def is_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def group_hash(digests):
    return hashlib.sha256(b"".join(bytes.fromhex(d) for d in digests)).hexdigest()


def verify_file(path, digest):
    if path.is_symlink() or not path.is_file() or sha256(path) != digest:
        raise Stop("conflict")


BUNDLE_FILES = (frames.MANIFEST_NAME, extract.TEXT_NAME, extract.DETAIL_NAME)


def verify(path, row):
    if row["kind"] == "video":
        verify_file(path, row["sha256"])
        return
    if path.is_symlink() or not path.is_dir() or not isinstance(row.get("files"), dict):
        raise Stop("conflict")
    for page in row["pages"]:
        verify_file(path / page["file"], page["png_sha256"])
    for name in BUNDLE_FILES:
        verify_file(path / name, row["files"].get(name))


def build_bundle(selected, path, row):
    bundle = selected[0].info.path.parent / "bundle"
    bundle.mkdir()
    shots = []
    row["pages"] = []
    for i, item in enumerate(selected, 1):
        png = bundle / f"page-{i:03d}.png"
        item.info.path.rename(png)
        shots.append(frames.Shot(i, i - 1, png))
        row["pages"].append(dict(file=png.name, sha256=item.digest, png_sha256=sha256(png)))
    shot_set = frames.ShotSet(path / shots[0].name, bundle, "redroid-pictures", tuple(shots))
    frames.write_manifest(shot_set)
    languages = media.run_tool(extract.TESSERACT, ["--list-langs"], run=text_run, timeout=15)
    if not set(extract.DEFAULT_LANG.split("+")).issubset(languages.splitlines()):
        raise Stop("tool_error", "pictures")
    extraction = extract.extract_text(shot_set, run=text_run)
    extract.write_text(extraction, bundle)
    row["files"] = {name: sha256(bundle / name) for name in BUNDLE_FILES}
    return bundle


def publish(args, selected, *, video):
    settings = args.settings
    kind = "video" if video else "pictures"
    digest = selected[0].digest if video else group_hash(c.digest for c in selected)
    row = dict(
        source="Redroid",
        kind=kind,
        title=args.title,
        author=args.author,
        card_date=args.card_date,
        sha256=digest,
        duration_s=selected[0].info.duration if video else None,
    )
    if hasattr(args, "before_publish"):
        args.before_publish()
        if video and row["duration_s"] > args.max_seconds:
            raise Stop("too_long", kind, duration_s=row["duration_s"])
    row["name"] = filename(row)
    previous = None
    for old in records(settings.capture_dir):
        if old["sha256"] == digest:
            if previous or old["kind"] != kind:
                raise Stop("conflict")
            previous = old
        elif old["name"] == row["name"]:
            raise Stop("conflict")
    path = destination(settings, previous or row)
    if previous:
        verify(path, previous)
        return dict(
            status="already_saved",
            kind=kind,
            path=str(path),
            sha256=digest,
            duration_s=previous["duration_s"],
        )
    if os.path.lexists(path):
        raise Stop("conflict")
    staged = selected[0].info.path if video else build_bundle(selected, path, row)
    row.update(getattr(args, "share", {}))
    row["saved_at"] = datetime.now(UTC).isoformat()
    log = CaptureLog(settings.capture_dir, name="redroid")
    if log.path.is_symlink():
        raise Stop("unsafe_path")
    if hasattr(args, "before_publish"):
        args.before_publish()
    if os.path.lexists(path):
        raise Stop("conflict")
    staged.rename(path)
    try:
        log.append(row)
    except BaseException as exc:
        path.rename(staged)
        if not isinstance(exc, Exception):
            raise
        raise Stop("tool_error") from exc
    return dict(
        status="saved", kind=kind, path=str(path), sha256=digest, duration_s=row["duration_s"]
    )


def staging(stack, root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Path(stack.enter_context(TemporaryDirectory(dir=root.absolute(), prefix=".redroid-")))


def _gray_crop(screen, filters, size, seek=()):
    output = ["-map", "0:v:0", "-fps_mode", "passthrough"] if seek else ["-frames:v", "1"]
    strip = binary(
        "ffmpeg",
        [
            "-nostdin",
            "-v",
            "error",
            *seek,
            "-i",
            str(screen),
            "-vf",
            filters,
            *output,
            "-pix_fmt",
            "gray",
            "-f",
            "rawvideo",
            "-",
        ],
    )
    if not strip or len(strip) % size or (not seek and len(strip) != size):
        raise Stop("tool_error")
    return strip


BAR_TOPS = (1584, 1610, 1618)  # Three, two or one line of text under the player controls.
BAR_HEIGHT = 25
BAR_BOTTOM = BAR_TOPS[-1] + BAR_HEIGHT


def bar_crop(screen):
    height = BAR_BOTTOM - BAR_TOPS[0]
    return _gray_crop(screen, f"crop=1168:{height}:0:{BAR_TOPS[0]},format=gray", 1168 * height)


def nearly_plain(screen):
    # A narrow candidate must not hide detail elsewhere in the visible band.
    pixels = _gray_crop(screen, _detail_crop(1168, 1140, 0, 240), 146 * 142)
    return pstdev(pixels) < 1


def _bar_level(column):
    background, bar = column[:4], column[4:]
    base = sum(background) / 4
    limit = min(30, (255 - base) / 4)
    if max(background) - min(background) > limit or max(bar) - min(bar) > limit:
        return -1, -1
    # The translucent white bar closes a fraction of the distance to white.
    lift = sum(bar) / 3 - base
    return lift / max(1, 255 - base), lift


def _bar_column(level):
    if abs(level) <= 0.04:
        return "-"
    if 0.05 <= level <= 0.17:
        return "U"
    if 0.28 <= level <= 0.46:
        return "P"
    return "?"


def _bar_layout(columns, total, gap):
    """Count visible pairs and score how well the segments and gaps align."""
    width = (len(columns) - (total - 1) * gap) / total
    segments = []
    pairs = score = 0
    end = 0
    for i in range(total):
        start = i * (width + gap)
        left, right = round(start), round(start + width)
        span = columns[left:right]
        between = columns[end:left]
        score += span.count("P") + span.count("U") + between.count("-")
        # Ignore blended edges. Check consecutive gaps before dropping unknowns.
        inside = span[2:-2]
        known = inside.replace("?", "")
        if len(known) < 5 or known.count("-") > 0.10 * len(known) or "-" * 8 in inside:
            segment = ""
        else:
            segment = inside.replace("-", "")
        if i and segments[-1] and segment:
            between = between.replace("?", "")
            if len(between) >= 3 and between.count("-") >= 0.80 * len(between):
                pairs += 1
        segments.append(segment)
        end = right
    return segments, pairs, score


def _finer_possible(levels, total, gap, limit):
    """Hidden gaps can make several pages look like one long segment."""
    for n in range(2 * total, limit + 1, total):
        multiple = n // total
        pitch = (len(levels) + gap) / n
        inked = 0
        for i in range(1, n):
            if i % multiple == 0:
                continue  # Shared with the coarser layout.
            end = i * pitch
            left, right = round(end - gap), round(end)
            before = median_low(levels[left - 10 : left - 2])
            hole = median_low(levels[left + 2 : right - 2])
            after = median_low(levels[right + 2 : right + 10])
            kinds = "".join(map(_bar_column, (before, hole, after)))
            spread = max(before, hole, after) - min(before, hole, after)
            if (kinds in ("PPP", "UUU") and spread <= 0.04) or (
                kinds in ("PPU", "PUU") and min(abs(before - hole), abs(after - hole)) <= 0.04
            ):
                inked += 1
        # Only a doubled layout puts exactly one new gap at each segment midpoint.
        if multiple == 2 and inked >= 3 and inked * 2 == total:
            continue
        if inked * 2 <= n - total:
            return True
    return False


def _bar_state(ink):
    if not ink:
        return "?"
    ink = ink.replace("?", "")
    played = ink.count("P")
    tolerance = max(2, len(ink) // 20)
    if len(ink) - played <= tolerance:
        return "P"
    if played <= tolerance:
        return "U"

    # Start with the split on the left and move one column across it at a time.
    errors = played
    for column in ink:
        errors += -1 if column == "P" else 1
        if errors <= tolerance:
            return "M"
    return "?"


def _bar_progress(segments, *, complete):
    states = "".join(_bar_state(ink) for ink in segments)
    if not re.fullmatch("P*M?U*", states.replace("?", "")):
        raise Stop("order_unconfirmed", "pictures")
    for i, ink in enumerate(segments):
        if (states[i] == "M" or "M" not in states) and re.search(r"P\?{8,}U", ink):
            if (i and states[i - 1] != "P") or (i + 1 < len(states) and states[i + 1] != "U"):
                raise Stop("order_unconfirmed", "pictures")
            if states[i] in "PU":
                return None
            if states[i] != "M" or "PP" not in ink or "UU" not in ink:
                raise Stop("order_unconfirmed", "pictures")
    if "M" not in states:
        return 1 if complete and states == "U" * len(segments) else None

    i = states.index("M")
    if not complete:
        if (i == 0 or states[i - 1] != "P") and segments[i].count("P") < 10:
            return None
        if (i + 1 == len(states) or states[i + 1] != "U") and segments[i].count("U") < 10:
            return None
    return i + 1


def read_bar(strip, count=0):
    rows = [strip[y * 1168 + 27 : y * 1168 + 1142] for y in (9, 10, 14, 15, 11, 12, 13)]
    samples = [_bar_level(column) for column in zip(*rows, strict=True)]
    columns = "".join(_bar_column(level) for level, _ in samples)
    if "-" not in columns or ("P" not in columns and "U" not in columns):
        return None

    levels = [level if lift >= 0.9 else -1 for level, lift in samples]  # Gaps can round to ink.
    best = {}
    gaps = range(11, 17)
    limit = (len(columns) + gaps.start) // (20 + gaps.start)
    for gap in gaps:
        for total in range(2, (len(columns) + gap) // (20 + gap) + 1):
            segments, pairs, score = _bar_layout(columns, total, gap)
            if not pairs:
                continue
            complete = pairs == total - 1 and not _finer_possible(levels, total, gap, limit)
            if total not in best or (complete, score) > best[total][:2]:
                best[total] = complete, score, segments

    if not best:
        return None
    confirmed = [total for total, (complete, _, _) in best.items() if complete]
    if len(confirmed) == 1:
        count = confirmed[0]
    if count in best:
        # Dark bottom borders can mimic ink. Check typical contrast above the bar
        # only after finding gaps, so near-white strips still count as suspect.
        lift = median(
            sum(column[4:]) / 3 - sum(column[:2]) / 2
            for ink, column in zip(columns, zip(*rows, strict=True), strict=True)
            if ink in "PU"
        )
        if lift < 0.9:
            raise Stop("order_unconfirmed", "pictures")
        complete = len(confirmed) == 1
        page = _bar_progress(best[count][2], complete=complete)
        if complete or page:
            return count, page
    raise Stop("order_unconfirmed", "pictures")


def read_screen_bar(band, count=0):
    """Read only the three known layouts, independently on every screenshot."""
    readings = []
    suspect = False
    for top in BAR_TOPS:
        offset = (top - BAR_TOPS[0]) * 1168
        strip = band[offset : offset + BAR_HEIGHT * 1168]
        try:
            reading = read_bar(strip, count)
        except Stop:
            suspect = True
        else:
            if reading is not None:
                readings.append(reading)
    if len(readings) == 1:
        return readings[0]
    if readings or suspect:
        raise Stop("order_unconfirmed", "pictures")
    return None


def scan(args):
    listing = json.loads(guest(args))
    if listing is None:
        return None
    if (
        not isinstance(listing, dict)
        or not is_digest(listing.get("root"))
        or not isinstance(listing.get("media_open"), bool)
    ):
        raise Stop("tool_error")
    for key in ("videos", "pictures", "late"):
        if key == "late" and key not in listing:
            continue
        entries = listing.get(key)
        if not isinstance(entries, list):
            raise Stop("tool_error")
        for item in entries:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("token"), str)
                or type(item.get("size")) is not int
                or (key == "pictures" and type(item.get("st_mtime_ns")) is not int)
            ):
                raise Stop("tool_error")
            if key != "pictures" and (
                not is_digest(item.get("identity"))
                or not all(type(item.get(k)) is int for k in ("need", "have"))
                or item.get("reason") not in ("hole", "size")
                or "duration_s" not in item
            ):
                raise Stop("tool_error")
            if key == "late" and (
                args.command != "redroid-run"
                or not re.fullmatch("video-[0-9a-f]{64}", item["token"])
                or not 0 < item["have"] == item["need"] == item["size"]
            ):
                raise Stop("tool_error")
    return listing


def observe(args, temp):
    """Capture first, score later so decoding does not set the sampling interval."""
    count = 0
    screens = {}
    pages = {}
    suspect = False
    unread_since_page = 0
    previous_page = None
    while True:
        screen = temp / f"screen-{len(screens)}.png"
        captured = time.monotonic()
        screenshot(args, screen)
        screens[screen] = captured
        band = bar_crop(screen)
        try:
            bar = read_screen_bar(band, count)
        except Stop:
            suspect = True
            unread_since_page += 1
            bar = None
        if len(screens) == 1:
            start = captured
            listing = scan(args)
        if bar:
            if not listing or listing.get("root_from_dir") or count and count != bar[0]:
                raise Stop("order_unconfirmed", "pictures")
            count, page = bar
            if page:
                if previous_page and page != previous_page:
                    skipped = (page - previous_page - 1) % count
                    if skipped > unread_since_page:
                        raise Stop("order_unconfirmed", "pictures")
                previous_page = page
                unread_since_page = 0
                pages[screen] = page
                if len(set(pages.values())) == count:
                    break
        elapsed = time.monotonic() - start
        if count:
            if elapsed >= 7 * count + 4:
                break
        elif captured - start >= 8:
            break
        time.sleep(min(1, 7 * count + 4 - elapsed) if count else 1)
    inactive = not listing or not count and not listing["media_open"]
    if inactive and (args.command != "redroid-run" or getattr(args, "notice", None)):
        raise Stop("no_active_media")
    if inactive or count or listing["pictures"] or args.opened_at_ns is not None:
        latest = scan(args)
        # Without a late video these failures used to return 5 before source checks.
        evidence_only = inactive and not (latest and latest.get("late"))
        check_pictures = (
            inactive
            and listing
            and latest
            and not listing.get("root_from_dir")
            and not latest.get("root_from_dir")
            and not latest["media_open"]
            and any(p["st_mtime_ns"] >= args.opened_at_ns for p in latest["pictures"])
        )
        if evidence_only and not check_pictures:
            raise Stop("no_active_media")
        if not listing:
            listing = dict(latest, media_open=False)
        if not latest or latest["root"] != listing["root"] or count and latest.get("root_from_dir"):
            if evidence_only:
                raise Stop("no_active_media")
            raise Stop("source_changed")
        # Directory lookup skips originals. Otherwise listed versions must still be present.
        if not latest.get("root_from_dir") and not {i["token"] for i in listing["pictures"]} <= {
            i["token"] for i in latest["pictures"]
        }:
            if evidence_only:
                raise Stop("no_active_media")
            raise Stop("source_changed", "pictures")
        listing["pictures"] = latest["pictures"]
        if check_pictures:
            listing["check_pictures"] = True
        videos = {v["identity"]: v for v in listing["videos"]}
        for item in latest["videos"]:
            previous = videos.get(item["identity"])
            # Keep the original transfer token once a video is complete.
            if not previous or previous["have"] < previous["need"]:
                videos[item["identity"]] = item
        listing["videos"] = list(videos.values())
        # A closed completion can rescue a partial, but never displace a complete
        # open version. Keep the original partial as the result if the retry loses.
        complete = {k for k, v in videos.items() if v["have"] == v["need"]}
        late = {v["identity"]: v for v in latest.get("late", ()) if v["identity"] not in complete}
        listing.pop("late", None)
        if late:
            listing["late"] = list(late.values())
        elif inactive and not check_pictures:
            raise Stop("no_active_media")
    return listing, screens, count, pages, suspect


def decode_image(source, png, *, run=text_run):
    raw = source.read_bytes()
    codec = []
    if raw.startswith(b"wxgf"):
        pos = raw.find(b"\0\0\0\1\x40\1")
        if pos < 0:
            raise Stop("unsupported", "pictures")
        source.write_bytes(raw[pos:])
        codec = ["-f", "hevc"]
    elif not raw.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
        raise Stop("unsupported", "pictures")
    media.run_tool(
        "ffmpeg",
        [
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            *codec,
            "-i",
            str(source),
            "-frames:v",
            "1",
            str(png),
        ],
        run=run,
        timeout=45,
    )
    if not png.is_file() or not png.stat().st_size:
        raise Stop("unsupported", "pictures")


def picture_candidates(args, items, directory, *, strict, error=None):
    batch = hasattr(args, "before_publish")

    def run(argv, **kwargs):
        if (result := text_run(argv, **kwargs)).returncode and batch:
            raise Stop("unsupported", "pictures")
        return result

    pictures = []
    for item in sorted(items, key=lambda p: p["token"]):
        raw = directory / f"{item['token']}.raw"
        digest = receive(args, item, raw)
        png = raw.with_suffix(".png")
        try:
            decode_image(raw, png, run=run)
            info = media.probe(png, run=run)
            if batch:
                _detail_filters(info)
            pictures.append(Candidate(info, digest))
        except (Stop, media.MediaError) as exc:
            if batch and isinstance(exc, Stop) and exc.reason == "unsupported":
                exc.kind = "pictures"
                if error:  # A later bad picture must not mask a tool failure.
                    continue
            if strict:
                raise
            error = exc
    return pictures, error


def choose_pages(pool, pictures, pages):
    def compare(screen):
        return match(screen, pictures=pictures)

    chosen = {}
    for number, page in zip(pages.values(), pool.map(compare, pages), strict=True):
        if number in chosen:
            if chosen[number] != page:
                raise Stop("order_unconfirmed", "pictures")
        elif page is not None and page in chosen.values():
            raise Stop("order_unconfirmed", "pictures")
        chosen[number] = page
    return [chosen[number] for number in sorted(chosen) if chosen[number] is not None]


def match_screens(
    pool, screens, pictures, videos, unread_bar, decode_error, *, batch=False, drain=False
):
    def compare(screen):
        moments = {}
        item = match(
            screen, pictures=pictures, videos=videos, unread_bar=unread_bar, moments=moments
        )
        return item, moments

    winner = None
    moments = {}
    matched = 0
    if drain:
        # Even a conflict on the first screen must finish before the picture-only pass.
        tasks = [pool.submit(compare, screen) for screen in screens]
        wait(tasks)
        results = (task.result() for task in tasks)
    else:
        results = pool.map(compare, screens)
    for item, observations in results:
        if item is None:
            continue
        if winner and item != winner:
            if item in videos or winner in videos:
                raise Stop("multiple_candidates")
            if not decode_error:
                raise Stop("order_unconfirmed", "pictures")
        winner = item
        matched += 1
        moments.update(observations)
    if decode_error and winner not in videos:
        if (
            batch
            and winner in pictures
            and isinstance(decode_error, Stop)
            and decode_error.reason == "unsupported"
        ):
            # Keep the matched page as evidence even when another image cannot be decoded.
            raise Stop("order_unconfirmed", "pictures")
        raise decode_error
    if winner in pictures and matched != len(screens):
        raise Stop("order_unconfirmed", "pictures")
    return winner, moments


def video_candidates(args, items, stack, *, late_root=None):
    late = late_root is not None
    directory = None
    videos = []
    partial = []
    for index, item in enumerate(items):
        if item["have"] < item["need"]:
            partial.append(item)
            continue
        if directory is None:
            directory = staging(stack, args.settings.download_dir)
        path = directory / f"{index}.mp4"
        try:
            digest = receive(args, item, path, late_root=late_root)
        except GuestError as exc:
            if late and exc.code in (22, 23):
                continue
            raise
        try:
            info = media.probe(path, run=text_run)
            if not math.isfinite(info.duration) or info.duration <= 0:
                raise Stop("unsupported", "video")
            if late:
                _detail_filters(info)
        except Stop as exc:
            if late and exc.reason == "unsupported":
                continue
            raise
        except media.MediaError as exc:
            if not late or exc.__cause__ is not None:
                raise
            # ffprobe can exit successfully without finding any streams.
            media.find_tool("ffprobe")
            continue
        videos.append(Candidate(info, digest, late))
    return videos, partial


def picture_rounds(args, items, stack, *, strict):
    recent, older = [], []
    for item in items:
        if args.opened_at_ns is None or item["st_mtime_ns"] >= args.opened_at_ns:
            recent.append(item)
        else:
            older.append(item)
    directory = staging(stack, args.settings.process_dir) if items else None
    pictures, error = picture_candidates(args, recent, directory, strict=strict)
    yield pictures, error
    # A run opened this post itself, so it asks for the slow comparison only when needed.
    if older and not args.recent_only:
        extra, error = picture_candidates(args, older, directory, strict=strict, error=error)
        # Replay the whole comparison in the same token order as an unfiltered scan.
        yield sorted(pictures + extra, key=lambda c: c.info.path), error


_EVIDENCE_ERRORS = (
    Stop,
    OSError,
    media.MediaError,
    subprocess.SubprocessError,
    ValueError,
    OverflowError,
)


def _picture_hit(pool, screens, recent):
    """One clear screen is evidence of a possible page, never permission to save it."""

    def compare(screen):
        try:
            return match(screen, pictures=recent) is not None
        except _EVIDENCE_ERRORS:
            return False

    # Drain the comparison tasks even when the first screenshot matches.
    return bool(recent) and sum(pool.map(compare, screens)) > 0


def _save(args, temp):
    listing, screens, count, pages, unread_bar = observe(args, temp)
    batch = hasattr(args, "before_publish")
    if batch:
        args.late_videos = listing.get("late", ())
    inactive = not count and not listing["media_open"]
    if unread_bar and len(set(pages.values())) < count:
        raise Stop("order_unconfirmed", "pictures")
    # Only whole screenshot comparisons overlap. Join workers before removing staged files.
    with ExitStack() as stack, ThreadPoolExecutor(max_workers=5) as pool:
        strict = bool(count) or (not inactive and not listing["videos"])
        rounds = picture_rounds(args, listing["pictures"], stack, strict=strict)
        if inactive and not listing.get("late"):
            try:
                recent, _ = next(rounds)
            except _EVIDENCE_ERRORS:
                raise Stop("no_active_media") from None
            args.picture_hit = _picture_hit(pool, screens, recent)
            raise Stop("no_active_media")
        if count:
            for pictures, _ in rounds:
                selected = choose_pages(pool, pictures, pages)
                if len(selected) == count:
                    break
            else:
                raise Stop("missing_pages", "pictures", have=len(selected), need=count)
            videos, _ = video_candidates(args, listing["videos"], stack)
            if videos and any(pool.map(lambda screen: match(screen, videos=videos), screens)):
                raise Stop("multiple_candidates")
            return publish(args, selected, video=False)

        videos, partial = video_candidates(args, listing["videos"], stack)
        recent = None
        for pictures, error in rounds:
            if inactive:
                if recent is None and listing.get("check_pictures"):
                    recent = pictures  # The old-picture fallback still competes with late video.
                continue
            try:
                winner, moments = match_screens(
                    pool, screens, pictures, videos, unread_bar, error, batch=batch
                )
            except Stop as exc:
                # A run retries the listed video instead of blaming an unreadable picture.
                if exc is not error or not listing["videos"] or not batch:
                    raise
                winner = None
                break
            if winner in videos:
                if follows_clock(screens, moments, winner.info.duration):
                    return publish(args, [winner], video=True)
                if error:
                    break
            elif winner:
                if partial:
                    raise Stop("multiple_candidates")
                return publish(args, [winner], video=False)
        if inactive:
            miss = Stop("no_active_media")
        elif len(partial) == 1:
            v = partial[0]
            miss = Stop(
                v["reason"], "video", have=v["have"], need=v["need"], duration_s=v["duration_s"]
            )
        elif partial:
            miss = Stop("multiple_candidates", "video")
        elif unread_bar and not winner:
            if not batch:
                raise Stop("order_unconfirmed", "pictures")
            # A suspect strip alone is too weak to disable video retries for this card.
            miss = Stop("no_match")
        else:
            miss = Stop("no_match", "video" if videos else "pictures")

        if not listing.get("late") or getattr(args, "notice", None):
            raise miss
        late, _ = video_candidates(args, listing["late"], stack, late_root=listing["root"])
        if late:
            try:
                winner, moments = match_screens(
                    pool,
                    screens,
                    pictures,
                    videos + late,
                    unread_bar,
                    error,
                    batch=True,
                    drain=bool(recent),
                )
            except Stop as exc:
                ambiguous = exc.reason in (
                    "close_scores",
                    "multiple_candidates",
                    "order_unconfirmed",
                )
                unsupported = exc.reason == "unsupported" and (exc is error or exc.kind == "video")
                if not (ambiguous or unsupported):
                    raise
            else:
                if winner in late and follows_clock(screens, moments, winner.info.duration):
                    return publish(args, [winner], video=True)
        if recent:
            args.picture_hit = _picture_hit(pool, screens, recent)
        raise miss
