"""Walk the verified English one-to-one Channels history on the owner's M5 tablet."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import shutil
import stat
import subprocess
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from unicodedata import category

from wx_dlh import media, redroid
from wx_dlh.config import _config_home

CHAT = "LauncherUI"
INFO = "SingleChatInfoUI"
FILTERS = "FTSChattingConvMultiTabUI"
GALLERY = "MsgHistoryGalleryUI"
PLAYER = "OccupyFinderUI25"
WIDTH, HEIGHT = 1168, 1866
TOP, END = 254, 1780
SHORT, TALL = 560, 960
CARD_WIDTH = 566
GRAY_ROW = bytes([237]) * CARD_WIDTH
RIGHT_GRAY_ROW = GRAY_ROW[:-30]  # The scroll thumb can cover the rightmost 30 pixels.
MIN_FREE = 5_000_000_000
PERMANENT = {"private", "expired", "removed"}
SUCCESS = {"saved", "already_saved"}
RETRY = {
    "size",
    "hole",
    "no_match",
    "close_scores",
    "multiple_candidates",
    "order_unconfirmed",
    "source_changed",
    "missing_pages",
    "unsupported",
    "no_active_media",
}


# A page that is still opening or scrolling can look like any of these for a moment.
SETTLING = {
    "foreground",
    "unexpected_page",
    "column_gap",
    "card_layout",
    "empty_gallery",
    "month",
    "stale_screen",
    "title",
}


class Stop(Exception):
    """Only fixed, local reason codes may reach the report."""


class Takeover(Exception):
    pass


def require(condition, reason="unexpected_page"):
    if not condition:
        raise Stop(reason)


class Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        flag = "_given_" + self.dest
        if hasattr(namespace, flag):
            parser.error(f"duplicate {option_string}")
        setattr(namespace, flag, True)
        setattr(namespace, self.dest, values)


def conversation(value):
    if not value.strip() or not value.isprintable():
        raise argparse.ArgumentTypeError("expected a conversation title")
    return value


def deadline(value):
    if re.fullmatch(
        r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?[0-5]\d)", value
    ):
        try:
            return datetime.fromisoformat(value).timestamp()
        except (ValueError, OSError, OverflowError):
            pass
    raise argparse.ArgumentTypeError("expected ISO 8601 date and time with UTC offset")


def positive(value):
    if not re.fullmatch("[0-9]+", value) or int(value) <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return int(value)


def nonnegative(value):
    if not re.fullmatch("[0-9]+", value):
        raise argparse.ArgumentTypeError("expected a non-negative integer")
    return int(value)


def pause(value):
    number = float(value)
    if number < 0 or not math.isfinite(number):
        raise argparse.ArgumentTypeError("expected finite non-negative seconds")
    return number


def loopback(value):
    if not re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]{0,4}", value) or int(value.split(":")[1]) > 65535:
        raise argparse.ArgumentTypeError("expected verified local 127.0.0.1:PORT")
    return value


def add_parser(sub, defaults, save):
    run = sub.add_parser(
        "redroid-run",
        help="save Channels cards from one owner-opened conversation",
        description="English WeChat 8.0.79 (3200), 1168x1866 at 227 dpi. Local use only. "
        "Copying Channels links replaces the tablet clipboard.",
        allow_abbrev=False,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    run.add_argument(
        "--conversation", action=Once, required=True, type=conversation, help="exact chat title"
    )
    run.add_argument(
        "--until",
        action=Once,
        required=True,
        type=deadline,
        help="ISO 8601 time with date and offset",
    )
    run.add_argument(
        "--opened-elsewhere",
        action=Once,
        type=nonnegative,
        metavar="N",
        help="cumulative openings outside redroid-run this night (0 or more). "
        "Only increases the stored total. Omit to keep it.",
    )
    for name, kind, default, hint in (
        ("count", positive, 160, "openings across libraries per local noon-to-noon window"),
        ("min-pause", pause, 5, "minimum pause in seconds"),
        ("max-pause", pause, 20, "maximum pause in seconds"),
        ("max-seconds", positive, 1800, "maximum video duration in seconds"),
        ("vm", redroid.target, save.get_default("vm"), "Lima instance"),
        ("tablet", redroid.target, save.get_default("tablet"), "Redroid container"),
        ("serial", loopback, save.get_default("serial"), "verified local ADB serial"),
    ):
        run.add_argument("--" + name, action=Once, type=kind, default=default, help=hint)
    run.set_defaults(settings=defaults)


def local_time():
    return datetime.fromtimestamp(time.time())


def night():
    return (local_time() - timedelta(hours=12)).date().isoformat()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def distance(a, b):
    return sum(abs(x - y) for x, y in zip(a, b, strict=True))


def similar(a, b):
    return distance(a, b) < 12 * 128


def private(path, *, directory=False, missing_ok=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing_ok:
            return False
        raise
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    require(
        kind
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600)
        and (directory or info.st_nlink == 1),
        "unsafe_path",
    )
    return True


def openings_directory(capture_dir):
    base = _config_home(os.environ)
    home = base / "wx-dlh"
    directory = home / "redroid"
    require(
        base.is_absolute()
        and not base.is_symlink()
        and not home.is_symlink()
        and not capture_dir.is_symlink(),
        "unsafe_path",
    )
    private(directory, directory=True, missing_ok=True)
    require(not directory.resolve().is_relative_to(capture_dir.resolve()), "unsafe_path")
    return directory


@contextmanager
def replacing(path):
    private(path.parent, directory=True)
    private(path, missing_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            yield output
            output.flush()
            os.fsync(output.fileno())
            output.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "conflict")
    return fields


class Openings:
    """One noon-to-noon limit, held under the shared and library locks."""

    def __init__(self, directory, args):
        self.window = night()
        self.path = directory / "openings.json"
        self.key = digest(os.fsencode(args.settings.capture_dir.resolve()))
        self.limit = args.count
        self.libraries = {}
        self.elsewhere = 0
        private(directory, directory=True)
        if private(self.path, missing_ok=True):
            self.load()
        if args.opened_elsewhere is not None:
            self.elsewhere = max(self.elsewhere, args.opened_elsewhere)
            self.write()
        else:
            # Navigation sends input. Test writes without replacing an expired record.
            with NamedTemporaryFile(dir=directory) as probe:
                probe.write(b"\0")
                probe.flush()
                os.fsync(probe.fileno())

    def load(self):
        try:
            with self.path.open("r+", encoding="utf-8") as stream:
                data = json.load(stream, object_pairs_hook=unique_fields)
            require(
                isinstance(data, dict) and data.keys() == {"night", "libraries", "elsewhere"},
                "conflict",
            )
            window, libraries, elsewhere = data["night"], data["libraries"], data["elsewhere"]
            require(
                date.fromisoformat(window).isoformat() == window
                and window <= self.window
                and isinstance(libraries, dict)
                and all(redroid.is_digest(key) for key in libraries)
                and all(type(n) is int and n >= 0 for n in (*libraries.values(), elsewhere)),
                "conflict",
            )
        except (ValueError, TypeError, RecursionError, OverflowError):
            raise Stop("conflict") from None
        if window == self.window:
            self.libraries, self.elsewhere = libraries, elsewhere

    def write(self):
        data = dict(night=self.window, libraries=self.libraries, elsewhere=self.elsewhere)
        with replacing(self.path) as output:
            output.write((json.dumps(data) + "\n").encode())

    def check(self, book):
        window = night()
        require(window >= self.window, "conflict")
        if window != self.window:
            self.window, self.libraries, self.elsewhere = window, {}, 0
        local = book.used(window)
        if local > self.libraries.get(self.key, 0):
            self.libraries[self.key] = local
            self.write()
        require(sum(self.libraries.values()) + self.elsewhere < self.limit, "count")
        return window

    def reserve(self, book):
        window = self.check(book)
        self.libraries[self.key] = self.libraries.get(self.key, 0) + 1
        self.write()
        return window


FIELDS = {
    "conversation",
    "text",
    "cover",
    "occurrence",
    "card_date",
    "date_precision",
    "run",
    "night",
    "night_count",
    "attempts",
    "updated_at",
    "kind",
    "duration_s",
    "max_seconds",
    "status",
    "reason",
    "sha256",
    "review",
}


def validate(row):
    if (
        not isinstance(row, dict)
        or row.keys() - redroid.SHARE_FIELDS != FIELDS
        or not redroid.valid_share(row)
    ):
        raise ValueError
    for key in ("conversation", "text"):
        if not redroid.is_digest(row[key]):
            raise ValueError
    for key in ("occurrence", "attempts", "night_count", "max_seconds"):
        if type(row[key]) is not int or row[key] < 1:
            raise ValueError
    cover = row["cover"]
    duration = row["duration_s"]
    status, reason = row["status"], row["reason"]
    if not (
        isinstance(cover, list)
        and len(cover) == 128
        and all(type(v) is int and 0 <= v <= 255 for v in cover)
        and row["night_count"] <= row["attempts"]
        and date.fromisoformat(row["night"]).isoformat() == row["night"]
        and date.fromisoformat(row["card_date"]).day == 1
        and row["card_date"].endswith("-01")
        and row["date_precision"] in ("month", "month_assumed")
        and uuid.UUID(row["run"]).hex == row["run"]
        and datetime.fromisoformat(row["updated_at"]).tzinfo
        and row["kind"] in (None, "video", "pictures")
        and (duration is None or type(duration) in (float, int) and 0 < duration < math.inf)
    ):
        raise ValueError
    review = row["review"]
    if status in SUCCESS:
        if (
            reason is not None
            or not redroid.is_digest(row["sha256"])
            or row["kind"] is None
            or review not in (None, "group_grew")
            and (status != "already_saved" or review != "first_already_saved")
        ):
            raise ValueError
        return
    if row["sha256"] is not None:
        raise ValueError
    if status == "skipped" and reason in ("possible_long", "too_long"):
        if (
            review not in (reason, "group_grew")
            or row["kind"] != "video"
            or not duration
            or duration <= row["max_seconds"]
        ):
            raise ValueError
        return
    if review not in (None, "group_grew") or not (
        status == "opening"
        and reason is None
        or status == "failed"
        and reason in RETRY | {"interrupted", "timeout", "bright_player"}
        or status == "skipped"
        and reason in PERMANENT
    ):
        raise ValueError


def library(settings):
    by_hash = {}
    paths = set()
    bundles = set()
    for item in redroid.records(settings.capture_dir):
        path = redroid.destination(settings, item)
        require(item["sha256"] not in by_hash and path not in paths, "conflict")
        paths.add(path)
        if item["kind"] == "video":
            bundles.add(settings.process_dir.absolute() / path.stem)
        by_hash[item["sha256"]] = item
    for root, ext in ((settings.download_dir, ".mp4"), (settings.process_dir, "")):
        for path in root.glob("????-??-??-*-*"):
            if re.fullmatch(r"\d{4}-\d\d-\d\d-.*-[a-f0-9]{10}" + re.escape(ext), path.name):
                require(path.absolute() in paths or path.absolute() in bundles, "conflict")
    return by_hash


def uncertain_month(row):
    # Older journals didn't distinguish relative headings. Keep the writer's offset.
    written = datetime.fromisoformat(row["updated_at"]).date()
    return row["date_precision"] == "month_assumed" or (
        written.replace(day=1).isoformat() == row["card_date"]
    )


def month_number(value):
    day = date.fromisoformat(value)
    return day.year * 12 + day.month


def next_match(candidates, used, *, adjacent=False):
    # Check even assigned siblings: cover similarity isn't transitive. Only a pair
    # of mutually similar rows with different text masks can share an ordinal.
    groups = {}
    for row in candidates:
        group = groups.setdefault(row["occurrence"], [])
        if group and (
            len(group) > 1
            or group[0]["text"] == row["text"]
            or not similar(group[0]["cover"], row["cover"])
        ):
            if adjacent:
                return None
            raise Stop("duplicate")
        group.append(row)
    # min keeps file order for ties. Looking up a row doesn't claim it.
    return min(
        (r for r in candidates if id(r) not in used), key=lambda r: r["occurrence"], default=None
    )


class Journal:
    def __init__(self, args, openings=None):
        self.openings = openings
        self.path = args.settings.capture_dir / ".redroid-run.jsonl"
        private(self.path.parent, directory=True)
        self.owner = digest(args.conversation.encode())
        self.rows = []
        self.run = uuid.uuid4().hex
        if private(self.path, missing_ok=True):
            try:
                with self.path.open("rb") as stream:
                    for line in stream:
                        row = json.loads(line)
                        validate(row)
                        if not line.endswith(b"\n"):
                            raise ValueError
                        self.append(row, reading=True)
                if not self.rows:
                    raise ValueError
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
                raise Stop("conflict") from None
        self.library = library(args.settings)
        for row in self.rows:
            if row["status"] in SUCCESS:
                item = self.library.get(row["sha256"])
                require(
                    item
                    and item["kind"] == row["kind"]
                    and item["duration_s"] == row["duration_s"],
                    "conflict",
                )

    def siblings(self, key, other_text=None):
        texts = {key["text"], other_text}
        return [
            row
            for row in self.rows
            if row["conversation"] == key["conversation"]
            and row["card_date"] == key["card_date"]
            and row["text"] in texts
            and similar(row["cover"], key["cover"])
        ]

    def find(self, key, *, other_text, used):
        return next_match(self.siblings(key, other_text), used)

    def adjacent(self, key, precision, used, *, other_text=None):
        month = month_number(key["card_date"])
        texts = {key["text"], other_text}
        candidates = [
            row
            for row in self.rows
            if id(row) not in used
            and row["conversation"] == key["conversation"]
            and row["text"] in texts
            and abs(month_number(row["card_date"]) - month) == 1
            and (
                row["status"] in SUCCESS
                or row["status"] == "skipped"
                and row["reason"] in PERMANENT
            )
            and (precision == "month_assumed" or uncertain_month(row))
            and similar(row["cover"], key["cover"])
        ]
        if len({r["card_date"] for r in candidates}) != 1:
            return None
        return next_match(candidates, used, adjacent=True)

    def append(self, row, *, reading=False, other_text=None):
        siblings = self.siblings(row)
        require(row["occurrence"] == len(siblings) + 1, "conflict" if reading else "duplicate")
        if not reading:
            group = siblings
            if other_text and other_text != row["text"]:
                group = self.siblings(row, other_text)
            if any(id(r) in self.prior for r in group):
                for entry in [*group, row]:
                    entry["review"] = "group_grew"
        self.rows.append(row)

    def used(self, window=None):
        window = window or night()
        return sum(row["night_count"] for row in self.rows if row.get("night") == window)

    def write(self, row, **changes):
        if row.get("review") == "group_grew":
            changes["review"] = "group_grew"
        row.update(changes, run=self.run, updated_at=local_time().astimezone().isoformat())
        validate(row)
        with replacing(self.path) as output:
            for entry in self.rows:
                output.write((json.dumps(entry, allow_nan=False) + "\n").encode())

    def reserve(self, row, limit):
        window = self.openings.reserve(self)
        self.write(
            row,
            status="opening",
            attempts=row.get("attempts", 0) + 1,
            night=window,
            night_count=1 + (row["night_count"] if row.get("night") == window else 0),
            max_seconds=limit,
            kind=None,
            duration_s=None,
            reason=None,
            review=None,
            sha256=None,
        )


def crop(gray, x, y, w, h):
    return b"".join(gray[i : i + w] for i in range(y * WIDTH + x, (y + h) * WIDTH + x, WIDTH))


DARK = bytes(int(v < 190) for v in range(256))
BLACK = bytes(int(v < 120) for v in range(256))
BG = bytes(int(abs(v - 237) <= 2) for v in range(256))
WHITE = bytes(int(v >= 248) for v in range(256))
ICON = bytes(int(v >= 200) for v in range(256))
INK = bytes(int(v >= 190) for v in range(256))
SHEET = bytes(int(abs(v - 247) <= 2) for v in range(256))


def undimmed_arrow(gray, *, min_background=0):
    """Reject a dimmed player and return the contrast of the 14x28 back arrow."""
    ink = off = 0
    for i in range(26):
        x = 38 - i if i < 13 else 12 + i
        ink += gray[(67 + i) * WIDTH + x]
        off += gray[(67 + i) * WIDTH + x - 12] + gray[(67 + i) * WIDTH + x + 12]
    ink, beside = ink / 26, off / 52
    # The undimmed arrow is white at 45% opacity.
    require(beside >= min_background and ink - 0.55 * beside >= 100)
    return ink - beside


def fraction(gray, mask, *box):
    return crop(gray, *box).translate(mask).count(1) / (box[2] * box[3])


def spans(lines):
    start = None
    for i, marked in enumerate([*lines, False]):
        if marked and start is None:
            start = i
        if not marked and start is not None:
            yield start, i
            start = None


def dots(gray):
    area = crop(gray, 1077, 52, 60, 46).translate(DARK)
    blobs = list(spans(any(area[x::60]) for x in range(60)))
    return (
        len(blobs) == 3
        and all(4 <= b - a <= 14 for a, b in blobs)
        and abs(sum(blobs[1]) / 2 - 30) <= 4
        and not any(area[: 12 * 60] + area[33 * 60 :])
    )


def icon_row(gray, top):
    """Project the whole row so a bridge, extra span or missing gap invalidates it."""
    left, width, height = 895, 260, 38
    ink = crop(gray, left, top, width, height).translate(INK)
    boxes = {}
    for a, b in spans(any(ink[i::width]) for i in range(width)):
        x, w = left + a, b - a
        center = x + w // 2
        column = min((921, 989, 1057, 1125), key=lambda c: abs(center - c))
        if abs(center - column) > 4 or not 26 <= w <= (38 if column == 1125 else 33):
            return {}
        rows = list(spans(any(ink[i + a : i + b]) for i in range(0, len(ink), width)))
        if len(rows) != 1:
            return {}
        y, end = rows[0]
        if not 24 <= end - y <= 34 or abs((y + end) // 2 - 19) > 4:
            return {}
        boxes[column] = x, top + y, w, end - y
    return boxes


def share_icon(gray, *, bright=False):
    # With no comments the same four controls move up together.
    for top in (1658, 1640):
        boxes = icon_row(gray, top)
        if len(boxes) != 4:
            continue
        if bright and not all(fraction(gray, ICON, *box) > 0.008 for box in boxes.values()):
            continue
        x, y, w, h = boxes[989]
        ink = crop(gray, x, y, w, h).translate(INK)
        # The arrow starts near the middle, ends at the lower left and points right.
        first, last, right = ink[:w], ink[-w:], ink[w - 1 :: w]
        if (
            26 <= h <= 33
            and not any(first[:11] + first[20:])
            and not any(last[4:])
            and not any(right[:9] + right[18:])
            and ink.count(1) < w * h // 2
        ):
            return x + w // 2, y + h // 2
    return None


@dataclass
class Card:
    x: int
    y: int
    end: int
    text: str = ""
    cover: list | None = None
    month: str = ""
    precision: str = ""
    plain: bool = False
    prior_cover: list | None = None
    prior_month: str = ""
    handled: bool = False
    top_known: bool = False
    other_text: str = ""

    @property
    def complete(self):
        return self.top_known and self.end < END and bool(self.text) and self.cover is not None

    def measure(self, gray, *, top_known):
        self.top_known = top_known
        h = self.end - self.y
        require(h <= TALL, "card_layout")
        if self.top_known and self.end < END:
            require(h >= SHORT, "card_layout")
            self.fingerprint(gray, self.cover_top(gray))
            sample = self.cover
        else:
            self.text, self.other_text, self.cover = "", "", None
            visible = min(h, SHORT - 136) if self.end == END else max(0, h - 136)
            sample = crop(gray, self.x + 20, self.y, 512, visible)[::17]
        self.plain = bool(sample) and max(sample) - min(sample) < 4

    def cover_top(self, gray):
        rows = range(self.y, self.end)
        return next(y for y in rows if not gray.startswith(RIGHT_GRAY_ROW, y * WIDTH + self.x))

    def fingerprint(self, gray, top):
        panel = self.end - 136
        mask = crop(gray, self.x + 52, panel, 480, 130).translate(BLACK)
        require(any(mask[-40 * 480 :]), "card_layout")
        self.text = digest(mask)
        # The physical left edges are 13 and 590. Keep the old crop for writing
        # and also read the same pixels as the other column for journal lookup.
        other = self.x + (53 if self.x == 12 else 51)
        self.other_text = digest(crop(gray, other, panel, 480, 130).translate(BLACK))
        remaining = panel - top
        if remaining < 88:
            # The cover can be entirely page gray. Anchor all eight blocks to the
            # title panel and the physical card edge, independent of the column.
            left = 13 if self.x == 12 else 590
            start, dy = panel - 88, 11
        else:
            # Keep the original sampling grid for existing journal entries.
            left, start, dy = self.x, top + 8, (remaining - 80) // 8
        self.cover = [
            sum(crop(gray, left + 20 + i * 32, start + j * dy, 32, dy)) // (32 * dy)
            for j in range(8)
            for i in range(16)
        ]

    def matches(self, other, *, aligned=False):
        return self.text == other.text and (
            aligned and (self.plain or other.plain) or similar(self.cover, other.cover)
        )


@dataclass
class Gallery:
    gray: bytes
    cards: list[Card]
    labels: list[int]
    origin: int = 0
    fixed: int = 223

    def stable(self, other):
        if self.fixed != other.fixed or self.labels != other.labels:
            return False
        if len(self.cards) != len(other.cards):
            return False
        for a, b in zip(self.cards, other.cards, strict=True):
            if (a.x, a.y, a.end) != (b.x, b.y, b.end):
                return False
            if a.complete != b.complete or a.complete and not a.matches(b):
                return False
        return self.samples(0, END - TOP) == other.samples(0, END - TOP)

    def samples(self, offset, height):
        # Ignore the scroll thumb and small overlays along the right of each column.
        start = (TOP + offset) * WIDTH
        return b"".join(
            self.gray[i + 32 : i + 435 : 9] + self.gray[i + 610 : i + 1013 : 9]
            for i in range(start, start + height * WIDTH, WIDTH * 7)
        )

    def gray_overlap(self, new, x, dy, start, stop):
        """Check a forward interval in new coordinates against both frames."""
        return start <= stop and all(
            gray_row(self.gray, x, y + dy) and gray_row(new.gray, x, y) for y in range(start, stop)
        )

    def aligned_pair(self, a, new, b, dy, swiped):
        if a.x != b.x or a.end - dy != min(END - dy, b.end):
            return False
        top = max(TOP, a.y - dy)
        if not self.gray_overlap(new, b.x, dy, top, b.y):
            return False
        if not (a.complete and b.complete):
            return True
        if top != b.y:
            # Compare the same visible slice before restoring a possibly clipped top.
            visible = Card(a.x, b.y + dy, a.end)
            visible.fingerprint(self.gray, b.cover_top(new.gray) + dy)
            return visible.matches(b)
        return a.matches(b, aligned=not swiped or a.plain)

    def shift_to(self, new, *, swiped=False):
        """Align both columns, including clipped cards. Never join on just one duplicate."""
        shifts = set()
        for a in self.cards:
            for b in new.cards:
                if a.x == b.x:
                    if b.y > TOP and a.y > TOP:
                        shifts.add(a.y - b.y)
                    if a.end < END and b.end < END:
                        shifts.add(a.end - b.end)
        valid = []
        for dy in shifts:
            # Also look for a plausible but unsafe full-row jump when a swipe seems
            # stationary. Identical repeated rows can make both explanations fit.
            if dy < 0 or dy > (END - TOP - SHORT if swiped else 0):
                continue
            old = sorted((a for a in self.cards if a.end > TOP + dy), key=lambda c: c.x)
            # A new card may have shown only gray at the very bottom of the old frame.
            current = sorted(
                (
                    b
                    for b in new.cards
                    if b.y < END - dy and not self.gray_overlap(new, b.x, dy, b.y, END - dy)
                ),
                key=lambda c: c.x,
            )
            if not old or len(old) != len(current):
                continue
            pairs = list(zip(old, current, strict=True))
            if all(self.aligned_pair(a, new, b, dy, swiped) for a, b in pairs):
                matches = [
                    self.shared(a, new, b, dy, swiped=swiped)
                    for a, b in pairs
                    if swiped or not b.plain
                ]
                if False not in matches:
                    valid.append((dy, pairs, any(matches)))
        require(len(valid) == 1, "lost_overlap")
        dy, pairs, anchored = valid[0]
        require((anchored or not swiped) and dy <= END - TOP - 894, "lost_overlap")
        for a, b in pairs:
            # Clamping to TOP established overlap, not the actual top of this card.
            top = max(TOP, a.y - dy)
            known = a.top_known and a.y - dy == top
            if top != b.y or (known and not b.top_known):
                b.y = top
                b.measure(new.gray, top_known=known)
                if a.complete and b.complete:
                    require(a.matches(b, aligned=not swiped or a.plain), "lost_overlap")
        # A short first segment must have been restored or clipped at TOP.
        for card in new.cards:
            if card.y > TOP and card.end < END:
                require(card.end - card.y >= SHORT, "card_layout")
        new.cards.sort(key=lambda c: (c.y, c.x))
        for a, b in pairs:
            if not (a.complete and b.complete):
                continue
            if b.plain:
                b.prior_cover = a.prior_cover if a.plain else a.cover
            if swiped or a.cover == b.cover:
                continue
            # A closer match across positions can reveal a swap despite identical text.
            change = distance(a.cover, b.cover)
            for c, d in pairs:
                if (
                    c.complete
                    and d.complete
                    and a.text in (c.text, c.other_text)
                    and a.plain == d.plain
                ):
                    moved = distance(a.cover, d.cover)
                    require(moved >= min(change, distance(c.cover, d.cover)), "lost_overlap")
        return dy, pairs

    def shared(self, a, new, b, dy, *, swiped):
        if a.plain:
            # A clipped card has no fingerprint, but its full title may still be visible.
            if not swiped or a.end >= END or b.end - 136 < TOP:
                return None
            before = crop(self.gray, a.x + 52, a.end - 136, 480, 130).translate(BLACK)
            after = crop(new.gray, b.x + 52, b.end - 136, 480, 130).translate(BLACK)
            if before != after:
                return False
            return True if any(before) else None
        start = max(TOP, a.y - dy)
        stop = a.end - dy
        if stop - start < 8:
            return None
        left = a.x + 20
        before, after = bytearray(), bytearray()
        for y in range(start + 3, stop, 13):
            i = y * WIDTH + left
            j = i + dy * WIDTH
            before.extend(self.gray[j : j + 400 : 23])
            after.extend(new.gray[i : i + 400 : 23])
        if distance(before, after) >= len(before) * 12:
            return False
        return True if all(max(s) - min(s) >= 4 for s in (before, after)) else None


def gray_row(gray, x, y):
    return gray.startswith(RIGHT_GRAY_ROW if x == 590 else GRAY_ROW, y * WIDTH + x)


def title_panel(gray, x, end):
    h = min(10, end - TOP)
    return h > 0 and fraction(gray, WHITE, x, end - h, CARD_WIDTH, h) >= 0.9


def column_segments(gray, x, ink, top):
    """Find visible runs, setting aside small month glyphs in the left margin."""
    beside_label = GRAY_ROW[165 - 12 :]
    end = TOP
    visible = []
    for y in range(TOP, END):
        occupied = not gray_row(gray, x, y)
        if x == 12 and (occupied or ink[y - top]):
            # Without a preceding title panel, dark pixels along the left edge
            # of a mostly gray cover are still part of the card.
            beside = (
                gray.startswith(beside_label, y * WIDTH + 165)
                and gray_row(gray, 590, y)
                and (end == TOP or title_panel(gray, x, end))
            )
            ink[y - top] = ink[y - top] and beside
            occupied = occupied and not beside
        if occupied:
            end = y + 1
        visible.append(occupied)
    return [(TOP + a, TOP + b) for a, b in spans(visible)]


def geometry(gray, *, first=False, aligning=False):
    require(fraction(gray, BG, 580, TOP, 8, END - TOP) >= 0.999, "column_gap")
    top = 195
    margin = crop(gray, 10, top, 155, END - top).translate(DARK)
    ink = [margin.count(1, i, i + 155) >= 2 for i in range(0, len(margin), 155)]
    columns = {x: column_segments(gray, x, ink, top) for x in (12, 590)}
    segments = sorted(segment for column in columns.values() for segment in column)
    require(segments, "empty_gallery")
    fixed = None
    labels = []
    for start, stop in spans(ink):
        y = top + start
        # The incoming month pushes the pinned one up. Only the lowest whole line applies.
        if y < segments[0][0]:
            if start and 15 <= stop - start <= 20:
                require(fixed or y <= 275, "month")
                fixed = y
            continue
        if labels and y - labels[-1] < 32:
            continue
        require(stop - start <= 42 and not any(a <= y < b for a, b in segments), "month")
        labels.append(y)
    if labels and ink[-1] and END - labels[-1] <= 42:
        labels.pop()
    require(fixed, "month")

    cards = []
    for x, column in columns.items():
        current = None
        for start, stop in column:
            end = current.end if current else TOP
            label = next((y for y in reversed(labels) if end <= y < start), None)
            if current:
                panel = title_panel(gray, x, end)
                if label is not None:
                    require(panel, "card_layout")
                elif panel and start - end >= 12:
                    # Exactly twelve rows belong to the gap, even under a gray cover.
                    start = end + 12
                    # No month label here: check the left margin too.
                    require(all(gray_row(gray, x, y) for y in range(end, start)), "card_layout")
                else:
                    current.end = stop
                    continue
            if label is not None:
                # A new month starts both columns together. Either cover can start gray.
                start = next(a for a, _ in segments if a > label)
            elif first and current is None and stop < END:
                start = segments[0][0]
            current = Card(x, start, stop)
            cards.append(current)
        # Without a title panel the last visible run may end inside a gray cover.
        if current and not title_panel(gray, x, current.end):
            current.end = END
    for card in cards:
        known = card.y > TOP and gray_row(gray, card.x, card.y - 1)
        # After a swipe only the title panel may stand out against the page.
        # Leave it incomplete until shift_to proves the top in both frames.
        if (
            aligning
            and not first
            and card.end < END
            and card.end - card.y < SHORT
            and card.y == columns[card.x][0][0]
            and not any(y < card.y for y in labels)
        ):
            known = False
        card.measure(gray, top_known=known)
    cards.sort(key=lambda c: (c.y, c.x))
    return Gallery(gray, cards, labels, fixed=fixed)


def month_label(value, current):
    value = value.strip("".join(c for c in value if c.isspace() or category(c).startswith("P")))
    if value in ("This week", "This month"):
        # Any of the preceding six days could be part of the visible week.
        assumed = value == "This week" and current.day <= 6
        return current.replace(day=1).isoformat(), "month_assumed" if assumed else "month"
    if re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", value) and not value.startswith("0000"):
        return value + "-01", "month"
    if not value or any(c.isdigit() for c in value):
        return None
    raise Stop("month")


class Screen:
    def __init__(self, args):
        self.current = args.tablet_date
        with TemporaryDirectory() as temp:
            path = Path(temp) / "screen.png"
            redroid.screenshot(args, path)
            self.start = time.monotonic()
            self.gray = redroid._gray_crop(path, "format=gray", WIDTH * HEIGHT)
        self.fresh(2)

    def fresh(self, limit=5):
        require(time.monotonic() - self.start <= limit, "stale_screen")

    def read(self, x, y, w, h, *, languages="eng", mode="7", tsv=False):
        self.fresh()
        pgm = f"P5\n{w} {h}\n255\n".encode() + crop(self.gray, x, y, w, h)
        tool = media.find_tool("tesseract")
        command = [tool, "stdin", "stdout", "-l", languages, "--psm", mode]
        if tsv:
            command.append("tsv")
        try:
            result = subprocess.run(
                command,
                input=pgm,
                capture_output=True,
                timeout=max(0.01, self.start + 5 - time.monotonic()),
            )
        except subprocess.TimeoutExpired:
            raise Stop("stale_screen") from None
        require(
            not result.returncode
            and b"Failed loading language" not in result.stderr
            and b"Error opening data file" not in result.stderr,
            "tool_error",
        )
        self.fresh()
        return result.stdout.decode().strip()

    def header(self):
        g = self.gray
        require(fraction(g, BG, 120, 36, 910, 7) >= 0.95)
        require(fraction(g, DARK, 24, 52, 40, 46) > 0.025)
        require(fraction(g, DARK, 450, 54, 268, 44) > 0.01)

    def launcher(self, expected):
        g = self.gray
        if not dots(g):
            require(re.fullmatch(r"WeChat( ?\(\d+\))?", self.read(380, 52, 408, 48)))
            require(fraction(g, DARK, 1080, 50, 56, 50) > 0.05)
            require(all(fraction(g, DARK, x, 1690, 90, 86) > 0.02 for x in (100, 390, 680, 970)))
            return "home"
        self.header()
        name = self.read(120, 52, 928, 48, languages="chi_sim+eng")
        require(name == expected and not re.search(r"\(\d+\)$", name), "title")
        require(dots(g) and fraction(g, WHITE, 160, 1710, 645, 32) > 0.8)
        return "chat"

    def info(self, expected):
        self.header()
        g = self.gray
        require(self.read(474, 50, 220, 50) == "Chat Info")
        require(fraction(g, WHITE, 300, 145, 820, 155) > 0.995)
        require(fraction(g, WHITE, 262, 155, 65, 100) > 0.995)
        require(fraction(g, DARK, 12, 156, 116, 101) > 0.05)
        require(0.01 < fraction(g, DARK, 138, 155, 110, 102) < 0.2)
        require(self.read(2, 260, 134, 34, languages="chi_sim+eng") == expected, "title")
        require(fraction(g, WHITE, 350, 345, 700, 45) > 0.98)
        require(fraction(g, DARK, 110, 351, 80, 35) > 0.04)
        require(self.read(6, 340, 340, 58) == "Search Chat History")

    def filters(self):
        require(fraction(self.gray, WHITE, 120, 55, 805, 42) > 0.8)
        require(self.read(1018, 48, 145, 58) == "Cancel")
        for x, w, title in (
            (270, 175, "Mini Program"),
            (484, 200, "Channels"),
            (725, 175, "Contact Card"),
        ):
            require(fraction(self.gray, DARK, x, 411, w, 40) > 0.03)
            require(self.read(x, 406, w, 47) == title)

    def gallery(self, *, first=False, aligning=False):
        self.header()
        require(fraction(self.gray, WHITE, 100, 140, 950, 40) > 0.8)
        layout = geometry(self.gray, first=first, aligning=aligning)
        self.fresh(2)
        require(self.read(492, 54, 130, 38) == "Channels")
        require(self.read(1015, 48, 148, 54) == "Select")
        months = []
        for y in [layout.fixed, *layout.labels]:
            box = (5, y - 14, 170, 40) if y == layout.fixed else (5, y - 6, 171, 40)
            months.append(month_label(self.read(*box), self.current))
        return layout, months

    def player(self):
        g = self.gray
        require(undimmed_arrow(g) >= 20)
        if (
            sum(g[100 * WIDTH : 1700 * WIDTH]) <= 3 * 1600 * WIDTH
            and fraction(g, DARK, 539, 276, 90, 91) > 0.65
            and sum(crop(g, 539, 276, 90, 91)) > 70 * 90 * 91
            and sum(crop(g, 250, 425, 668, 48)) > 668 * 48
        ):
            message = self.read(90, 420, 988, 56).lower()
            for reason, labels in (
                ("private", ("private video", "this video is private", "private")),
                ("expired", ("expired", "this video has expired")),
                (
                    "removed",
                    ("removed", "this video has been removed", "this video has been deleted"),
                ),
            ):
                if message in labels:
                    return reason, False
            raise Stop("unknown_notice")
        require(
            all(fraction(g, ICON, x - 24, 1570, 48, 138) > 0.008 for x in (921, 988, 1057, 1125))
        )
        try:
            band = g[redroid.BAR_TOPS[0] * WIDTH : redroid.BAR_BOTTOM * WIDTH]
            pictures = redroid.read_screen_bar(band) is not None
        except redroid.Stop:
            pictures = False
        return None, pictures

    def bright_player(self):
        """Positive evidence for a single BACK, never for tapping or saving."""
        g = self.gray
        require(0 < undimmed_arrow(g, min_background=210) < 20)
        require(share_icon(g, bright=True))
        require(sum(g[100 * WIDTH : 1570 * WIDTH]) > 3 * 1470 * WIDTH)

    def share_sheet(self):
        if (
            fraction(self.gray, SHEET, 20, 1262, 1128, 40) == 1
            and self.read(440, 1705, 288, 60) == "Cancel"
        ):
            return True
        require(self.player()[0] is None)
        return False

    def copy_target(self):
        words = self.read(0, 1390, WIDTH, 260, mode="6", tsv=True)
        targets = []
        previous = None
        for line in words.splitlines():
            fields = line.split("\t", 11)
            if fields[0] != "5":
                continue
            if len(fields) != 12 or not all(v.isdecimal() for v in fields[6:10]):
                return None
            x, y, w, h = map(int, fields[6:10])
            if previous and fields[11].lower() == "link" and previous[1:5] == fields[1:5]:
                left, top, width, height = map(int, previous[6:10])
                if (
                    0 <= x - left - width <= 14
                    and abs(top - y) <= 5
                    and 0 < w <= 60
                    and 0 < width <= 60
                    and 0 < h <= 30
                    and 0 < height <= 30
                    and x + w <= WIDTH
                    and max(y + h, top + height) <= 260
                ):
                    targets.append(
                        ((left + x + w) // 2, 1390 + (min(y, top) + max(y + h, top + height)) // 2)
                    )
            previous = fields if fields[11].lower() == "copy" else None
        return targets[0] if len(targets) == 1 else None


@contextmanager
def awake():
    with_stdin = dict(
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    child = subprocess.Popen(
        [media.find_tool("caffeinate"), "-i", "-w", str(os.getpid())], **with_stdin
    )
    try:
        yield child
    finally:
        if child.poll() is None:
            child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def check_battery():
    result = redroid.binary("pmset", ["-g", "batt"]).decode()
    source = re.search(r"Now drawing from '(AC Power|Battery Power)'", result)
    value = re.search(r"\b(\d{1,3})%;", result)
    require(source and value and int(value[1]) <= 100, "power_unknown")
    require(source[1] == "AC Power" or int(value[1]) >= 20, "low_battery")


def parcel(dump):
    """Reassemble only the hex words, ignoring the printable gutter."""
    result = re.fullmatch(rb"Result: Parcel\((.*)\)", dump.strip(), re.S)
    if not result:
        return None
    data = bytearray()
    lines = result[1].strip().splitlines()
    for line in lines:
        match = re.fullmatch(
            rb"(?:0x([0-9a-fA-F]{1,8}):\s*)?((?:[0-9a-fA-F]{8}\s+){1,4})'.*'", line.strip()
        )
        if not match:
            return None
        # Short replies, including an empty clipboard, can fit on one unnumbered line.
        if match[1] is None:
            if len(lines) != 1:
                return None
        elif int(match[1], 16) != len(data):
            return None
        for word in match[2].split():
            data.extend(int(word, 16).to_bytes(4, "little"))
    if len(data) < 8 or any(data[:4]):
        return None
    return bytes(data)


def copied(data):
    if not any(data[4:8]):
        return redroid.share(reason="empty")
    # Android writes the clip text as UTF-8. TextLinks may add a UTF-16LE copy later.
    # Every marker must belong to the same complete, word-aligned HTTPS string.
    link = None
    for marker in re.finditer(rb"://|:\0/\0/\0", data):
        unit, encoding = (1, "utf-8") if marker[0] == b"://" else (2, "utf-16-le")
        start = marker.start() - 5 * unit
        if start < 12 or start % 4:
            return redroid.share(reason="format")
        length = int.from_bytes(data[start - 4 : start], "little")
        end = start + unit * length
        if data[end : end + unit] != bytes(unit):
            return redroid.share(reason="format")
        value = data[start:end].decode(encoding, errors="replace")
        if not redroid.SHARE_LINK.fullmatch(value) or link is not None and link != value:
            return redroid.share(reason="format")
        link = value
    return redroid.share(link)


class Tablet:
    def __init__(self, args, child):
        self.args = args
        self.child = child
        self.waited = set()
        self.last_activity = None
        self.last_month = ""
        self.entered = False
        self.clipboard_denied = False

    def shell(self, *args):
        return redroid.binary("adb", ["-s", self.args.serial, "shell", *args]).decode().strip()

    def setup(self):
        package = self.shell("dumpsys", "package", "com.tencent.mm")
        require(
            re.search(r"\bversionCode=3200\b", package)
            and re.search(r"\bversionName=8\.0\.79(?:\s|$)", package)
            and self.shell("wm", "size").split()[-1:] == ["1168x1866"]
            and self.shell("wm", "density").split()[-1:] == ["227"],
            "environment",
        )

    def time_left(self):
        require(self.child.poll() is None, "awake")
        left = self.args.until - time.time()
        require(left > 0, "until")
        return left

    def check(self):
        self.time_left()
        check_battery()
        settings = self.args.settings
        for root in (settings.download_dir, settings.capture_dir, settings.process_dir):
            root = root.absolute()
            while not root.exists():
                root = root.parent
            require(shutil.disk_usage(root).free >= MIN_FREE, "mac_space")
        free = re.findall(
            r"(?m)^\S+\s+\d+\s+\d+\s+(\d+)\s+\d+%\s+/\S*$", self.shell("df", "-k", "/data")
        )
        require(len(free) == 1, "space_unknown")
        require(int(free[0]) * 1024 >= MIN_FREE, "vm_space")
        self.time_left()

    def wait(self, seconds):
        time.sleep(min(seconds, self.time_left()))
        self.check()

    def activity(self):
        data = self.shell("dumpsys", "activity", "activities")
        records = {
            m
            for line in data.splitlines()
            if re.match(r"\s*(?:mResumedActivity|topResumedActivity|ResumedActivity)\s*[:=]", line)
            for m in re.findall(r"\bu\d+ ([\w.]+)/([\w.$]+)\b", line)
        }
        require(len(records) == 1, "foreground")
        package, name = records.pop()
        require(package == "com.tencent.mm", "foreground")
        return name.split(".")[-1]

    def expect(self, page):
        actual = self.last_activity = self.activity()
        if actual == CHAT and page != CHAT and self.entered:
            Screen(self.args).launcher(self.args.conversation)
            raise Takeover
        require(page == actual, "foreground")

    def screen(self, page):
        self.time_left()
        self.expect(page)
        return Screen(self.args)

    def arrive(self, page, look, *, retry=SETTLING, on_timeout=None):
        """Read only. Give a page time to open before calling it unknown."""
        start = time.monotonic()
        reached = False
        while True:
            screen = None
            try:
                screen = self.screen(page)
                return screen, look(screen)
            except Stop as exc:
                if str(exc) not in retry:
                    raise
                reached |= self.last_activity == page
                # Takeover OCR can time out after we have already seen a different activity.
                if reached and (str(exc) == "foreground" or self.last_activity != page):
                    on_timeout = None
                if time.monotonic() - start > 10:
                    if on_timeout and screen and str(exc) == "unexpected_page":
                        on_timeout(screen)
                        return screen, None
                    raise
            self.wait(1)

    def send(self, page, screen, *action, opening=False):
        self.check()
        self.expect(page)
        screen.fresh()
        if opening:
            stamp = redroid.binary(
                "limactl",
                [
                    "shell",
                    "--workdir",
                    "/",
                    self.args.vm,
                    "python3",
                    "-I",
                    "-c",
                    "import time; print(time.time_ns())",
                ],
            ).strip()
            require(stamp.isdigit(), "vm_clock")
            self.args.opened_at_ns = int(stamp)
        self.time_left()
        screen.fresh()
        require(not self.shell("input", *map(str, action)), "input_failed")
        self.wait(1)

    def enter(self):
        self.entered = False
        self.last_month = ""
        self.args.tablet_date = None
        title = self.args.conversation
        s, page = self.arrive(CHAT, lambda s: s.launcher(title))
        require(page == "chat")
        self.send(CHAT, s, "tap", 1107, 74)
        s, _ = self.arrive(INFO, lambda s: s.info(title))
        self.entered = True
        self.send(INFO, s, "tap", 150, 368)
        s, _ = self.arrive(FILTERS, Screen.filters)
        self.send(FILTERS, s, "tap", 584, 429)
        value = self.shell("date", "+%Y-%m-%d")
        try:
            day = date.fromisoformat(value)
        except ValueError:
            raise Stop("month") from None
        require(day.isoformat() == value, "month")
        self.args.tablet_date = day

    def date_cards(self, layout, months, last, pairs):
        for a, b in pairs:
            b.prior_month = a.month if a.precision == "month" else a.prior_month
            b.handled = a.handled
        previous = self.last_month
        latest = self.args.tablet_date.replace(day=1).isoformat()
        for index, reading in enumerate(months):
            value, precision = reading or ("", "month_assumed")
            cards = [c for c in layout.cards if sum(y < c.y for y in layout.labels) == index]
            known = [a for a, b in pairs if b in cards]
            overlap = next((c.prior_month for c in cards if c.prior_month), "")
            if value > latest or overlap and value != overlap:
                months[index] = None
                value, precision = "", "month_assumed"
            confirmed = overlap or value
            latest = confirmed or latest
            previous = confirmed or (last[index][0] if last[index] else previous)
            month = confirmed or (known[0].month if known else previous)
            for card in cards:
                card.month = month
                card.precision = precision
        for a, b in pairs:
            if a.handled and a.precision == "month_assumed":
                b.month, b.precision = a.month, a.precision
            elif a.complete and b.complete and a.precision == "month":
                require(a.month == b.month, "lost_overlap")
        return previous

    def stable(self, prior=None, *, swiped=False):
        start = time.monotonic()
        old = last = None
        view = slice(TOP * WIDTH, END * WIDTH)
        while True:
            reason = "loading"
            try:
                screen = self.screen(GALLERY)
                # A gray top can leave less than SHORT visible before shift_to can restore it.
                first = prior is None or (
                    prior.origin == 0 and (not swiped or prior.gray[view] == screen.gray[view])
                )
                new, months = screen.gallery(first=first, aligning=prior is not None)
                # Align each reading first so both frames have the same top evidence
                # and compare complete fingerprints even at the first visible row.
                dy, pairs = prior.shift_to(new, swiped=swiped) if prior else (0, [])
                same = old and old.stable(new)
                if not same or last is None:
                    last, unclear = [None] * len(months), 0
                plain = [c for c in new.cards if c.plain]
                waiting = bool(plain) and time.monotonic() - start < 15
                new.origin = prior.origin + dy if prior else 0
                previous = self.date_cards(new, months, last, pairs)
                unclear = unclear + 1 if None in months else 0
                if (
                    same
                    and (not unclear or unclear >= 3)
                    and all(not m or last[i] == m for i, m in enumerate(months))
                ):
                    if not all(c.month for c in new.cards):
                        break
                    accepted = [b for a, b in pairs if a.plain or swiped and a.complete]
                    covers = {
                        (c.x, new.origin + c.y, c.month, c.text) for c in plain if c not in accepted
                    }
                    if not waiting or covers <= self.waited:
                        screen.fresh()
                        self.waited.update(covers)
                        self.last_month = previous
                        return screen, new
                old, last = new, [m or last[i] for i, m in enumerate(months)]
            except Stop as exc:
                reason = str(exc)
                if reason == "lost_overlap":
                    waiting = time.monotonic() - start < 15 and any(c.plain for c in new.cards)
                    if old and old.stable(new) and not waiting:
                        raise
                    old, last = new, None
                elif reason in SETTLING:
                    old = last = None
                else:
                    raise
            require(time.monotonic() - start < 45, reason)
            self.wait(1)
        raise Stop("month")

    def player(self):
        screen, (notice, pictures) = self.arrive(PLAYER, Screen.player)
        screen.fresh()
        return screen, notice, pictures

    def clipboard(self):
        if self.clipboard_denied:
            return None
        self.time_left()
        command = ["service", "call", "clipboard", "4", "s16", "com.android.shell", "i32", "0"]
        try:
            data = parcel(redroid.binary("adb", ["-s", self.args.serial, "shell", *command]))
        except (redroid.Stop, OSError, media.MediaError, subprocess.SubprocessError):
            return None
        if data is None:
            self.clipboard_denied = True
        return data

    def poll_clipboard(self, before):
        deadline = time.monotonic() + 5
        old_link = copied(before)["share_link"]
        while time.monotonic() < deadline:
            data = self.clipboard()
            if data is None:
                return redroid.share(reason="denied")
            if data != before:
                result = copied(data)
                if not old_link or result["share_link"] != old_link:
                    return result
            self.wait(0.5)
        return redroid.share(reason="stale")

    def copy_link(self, progress):
        before = self.clipboard()
        if before is None:
            return redroid.share(reason="denied")
        screen, notice, _ = self.player()
        if notice or not (target := share_icon(screen.gray)):
            return redroid.share(reason="icon")
        try:
            self.send(PLAYER, screen, "tap", *target)
        except Stop as exc:
            if str(exc) == "stale_screen":
                return redroid.share(reason="icon")
            raise

        deadline = time.monotonic() + 10
        result = redroid.share(reason="menu")
        for opening in (True, False):
            while True:
                screen, sheet = self.arrive(PLAYER, Screen.share_sheet)
                if sheet == opening or time.monotonic() >= deadline:
                    break
                self.wait(1)
            if not sheet:
                return result
            for attempt in range(2):
                try:
                    target = screen.copy_target() if opening else None
                    action = ("tap", *target) if target else ("keyevent", "BACK")
                    self.send(PLAYER, screen, *action)
                    break
                except Stop as exc:
                    if attempt or str(exc) != "stale_screen":
                        raise
                    screen, sheet = self.arrive(
                        PLAYER, Screen.share_sheet, retry=SETTLING - {"stale_screen"}
                    )
                    if not sheet:
                        return result
            if not target:
                break
            deadline = progress.save_after = time.monotonic() + 10
            result = self.poll_clipboard(before)
        self.arrive(PLAYER, lambda s: require(not s.share_sheet()))
        return redroid.share(reason="menu" if opening else "stale")

    def before_publish(self):
        self.check()
        _, notice, _ = self.player()
        require(not notice)
        self.time_left()

    def back(self):
        screen, _ = self.arrive(PLAYER, lambda s: undimmed_arrow(s.gray))
        self.send(PLAYER, screen, "keyevent", "BACK")


class Progress:
    """Track high-water marks independently of listing order or save wall time."""

    def __init__(self):
        self.start = self.idle = time.monotonic()
        self.save_after = self.start
        self.budget = 300
        self.pages = 0
        self.high = {}
        self.first = {}
        self.late = {}
        self.seen_late = set()
        self.samples = []
        self.frames = []
        self.pictures = False
        self.recent_pictures = False
        self.hole = None
        self.miss = None

    def left(self):
        now = time.monotonic()
        return min(self.start + self.budget - now, self.idle + 90 - now)

    def note_late(self, items):
        for item in items:
            key = item["identity"]
            self.late[key] = item
            if key not in self.seen_late:
                self.seen_late.add(key)
                self.idle = time.monotonic()

    def observe(self, tablet):
        screen, notice, pictures = tablet.player()
        self.pictures |= pictures
        # Compare only the scene, clear of the controls and clipboard overlay.
        frame = None
        gray = getattr(screen, "gray", None)
        if gray and not notice and len(gray) == WIDTH * HEIGHT:
            frame = [
                sum(crop(gray, x, y, 40, 40))
                for y in range(600, 1200, 40)
                for x in range(304, 864, 40)
            ]
        self.frames = [*self.frames[-2:], frame]
        try:
            listing = redroid.scan(tablet.args)
        except redroid.Stop as exc:
            if exc.reason not in ("source_changed", "multiple_candidates"):
                raise
            listing = None
        self.late.clear()
        if listing:
            self.note_late(listing.get("late", ()))
            self.recent_pictures |= any(
                p["st_mtime_ns"] >= tablet.args.opened_at_ns for p in listing.get("pictures", ())
            )
        videos = {item["identity"]: item for item in listing["videos"]} if listing else {}
        for identity, item in videos.items():
            seconds = item["duration_s"]
            require(
                seconds is None or type(seconds) in (int, float) and 0 <= seconds < math.inf,
                "tool_error",
            )
            self.first.setdefault(identity, item["have"])
            if item["have"] > self.high.get(identity, 0):
                self.high[identity] = item["have"]
                self.idle = time.monotonic()
        self.samples.append((time.monotonic(), videos))
        self.samples = self.samples[-3:]
        return notice

    def moving(self):
        if len(self.frames) != 3 or None in self.frames:
            return False
        # Compare block means without rounding at the threshold.
        return any(max(cell) - min(cell) >= 8 * 40 * 40 for cell in zip(*self.frames, strict=True))

    def growing(self, limit, *, initial=False):
        if self.pictures or len(self.samples) != 3:
            return None
        (_, first), (second, middle), (end, last) = self.samples
        if first.keys() != middle.keys() or first.keys() != last.keys() or len(first) not in (1, 2):
            return None
        for key, c in last.items():
            a, b = first[key], middle[key]
            seconds = c["duration_s"]
            if not (
                seconds
                and a["duration_s"] == b["duration_s"] == seconds
                and a["need"] == b["need"] == c["need"]
                and a["have"] <= b["have"] <= c["have"] < c["need"]
                and a["have"] < c["have"]
            ):
                continue
            if self.late and seconds > limit:
                continue
            # Relax only for a lone over-limit video. Recent originals get a comparison
            # before relying on a stall: the picture bar may appear only during save.
            if len(last) == 1 and seconds > limit and not (initial and self.recent_pictures):
                return seconds
            if not a["have"] < b["have"] < c["have"]:
                continue
            others = [k for k in last if k != key]
            if not others or (
                c["have"] > 5_000_000
                and end - second <= 25
                and self.moving()
                and all(
                    first[k]["have"] == middle[k]["have"] == last[k]["have"] <= 5_000_000
                    and first[k]["need"] == middle[k]["need"] == last[k]["need"]
                    and first[k]["duration_s"] == middle[k]["duration_s"] == last[k]["duration_s"]
                    and last[k]["have"] < last[k]["need"]
                    for k in others
                )
            ):
                return seconds
        return None

    def unfinished(self, result):
        """Give a still frame another comparison before blaming a growing preload."""
        prior, self.miss = self.miss, None
        opened = self.samples[-1][1]
        videos = self.late | opened
        keys = [k for k, item in videos.items() if item["need"] == result["need"]]
        if (
            result["reason"] in ("size", "hole")
            and result["duration_s"]
            and not self.pictures
            and len(keys) == 1
            and keys[0] in opened
            and opened[keys[0]]["have"] < result["need"]
            and result["have"] > max(self.first[keys[0]], 5_000_000)
            and all(v["have"] >= v["need"] for k, v in videos.items() if k != keys[0])
        ):
            key = keys[0], result["need"], result["duration_s"], videos.keys()
            now = time.monotonic()
            self.miss = key, now, result["have"]
            if (
                prior
                and prior[0] == key
                and now - prior[1] >= 15
                and result["have"] > prior[2]
                and (len(videos) == 1 and not self.late or self.moving())
            ):
                return result["duration_s"]
        return None

    def stuck(self, result):
        videos = self.samples[-1][1]
        prior = self.hole
        self.hole = None
        if len(videos) == 1 and not self.pictures and result["reason"] == "hole":
            key, item = next(iter(videos.items()))
            if (
                item["reason"] == "hole"
                and item["have"] == result["have"]
                and item["need"] == result["need"]
            ):
                self.hole = (key, item["have"], item["need"])
        return self.hole is not None and self.hole == prior


def outcome(status, reason=None, *, kind=None, duration_s=None, sha256=None, review=None):
    return dict(
        status=status, reason=reason, kind=kind, duration_s=duration_s, sha256=sha256, review=review
    )


def playback(tablet, progress, reopened):
    start = time.monotonic()
    args = tablet.args
    for offset in (10, 20, 30):
        due = start + offset
        tablet.wait(max(0, min(progress.left(), due - time.monotonic())))
        if progress.left() <= 0:
            return outcome("failed", "timeout")
        notice = progress.observe(tablet)
        if offset < 30 and not reopened and not notice and args.share["share_reason"] == "icon":
            args.share = tablet.copy_link(progress)

    def long(seconds):
        if seconds and seconds > args.max_seconds:
            return outcome(
                "skipped", "possible_long", kind="video", duration_s=seconds, review="possible_long"
            )

    delay = min(progress.left(), progress.save_after - time.monotonic())
    if delay > 0:
        tablet.wait(delay)
    limited = Counter()
    args.recent_only = True
    tries = 0
    reason = "timeout"
    info = {}
    while progress.left() > 0:
        tablet.check()
        _, before, pictures = tablet.player()
        progress.pictures |= pictures
        # The clipboard overlay can hide the picture bar during the third scan.
        if not tries and (skipped := long(progress.growing(args.max_seconds, initial=True))):
            return skipped
        tablet.time_left()
        args.notice = before
        args.late_videos = ()
        began = time.monotonic()
        code, result = redroid.save_result(args)
        progress.idle += time.monotonic() - began
        progress.note_late(args.late_videos)
        reason = result["reason"]
        tries += 1
        if result["kind"] != "video" and reason != "multiple_candidates" or tries >= 3:
            args.recent_only = False
        info = dict(kind=result["kind"], duration_s=result["duration_s"])
        if code == 0 and result["status"] in SUCCESS:
            return outcome(result["status"], sha256=result["sha256"], **info)
        if code == 1 and reason == "too_long":
            return outcome("skipped", reason, review=reason, **info)
        tablet.check()
        _, after, pictures = tablet.player()
        progress.pictures |= pictures
        if code == 5 and before and before == after:
            return outcome("skipped", before)
        if reason not in RETRY or reason == "unsupported" and result["kind"] != "pictures":
            raise Stop(reason if reason else "unknown_result")
        if reason in ("missing_pages", "unsupported"):
            limited[reason] += 1
            if limited[reason] >= 2:
                break
        if reason in ("missing_pages", "order_unconfirmed"):
            progress.pictures = True
            if (result["have"] or 0) > progress.pages:
                progress.pages = result["have"]
                progress.idle = time.monotonic()
        if skipped := long(progress.unfinished(result)):
            return skipped
        if progress.stuck(result) and not reopened:
            return None
        if progress.left() <= 0:
            break
        tablet.wait(min(15, progress.left()))
        if progress.left() > 0:
            progress.observe(tablet)
            seconds = None if reason == "unsupported" else progress.growing(args.max_seconds)
            if skipped := long(seconds):
                return skipped
            if seconds and len(progress.samples[-1][1]) == 1:
                progress.budget = max(180, seconds * 2 + 60)
    if reason == "no_active_media" and not before and not after and args.picture_hit:
        return outcome("failed", "order_unconfirmed", kind="pictures")
    return outcome("failed", reason, **info)


class Run:
    def __init__(self, args):
        self.args = args
        self.results = {}
        self.assumed = set()
        self.failures = 0
        self.opened = False
        self.pending = None

    def report(self, stop):
        counts = Counter()
        reasons = Counter()
        links = Counter()
        items = []
        for index, (row, result) in enumerate(self.results.values(), 1):
            status = result["status"]
            counts[status] += 1
            if "share_reason" in row:
                links[row["share_reason"] or "copied"] += 1
            flags = [result["reason"], row.get("review"), result["review"]]
            if row["date_precision"] == "month_assumed" or id(row) in self.assumed:
                flags.append("month_assumed")
            for reason in dict.fromkeys(flags):
                if not reason:
                    continue
                reasons[reason] += 1
                items.append(dict(card=index, month=row["card_date"][:7], reason=reason))
        if self.pending:
            items.append(dict(card=len(self.results) + 1, month=self.pending, reason=stop))
        return dict(
            stop=stop,
            bottom=stop == "bottom",
            seen=len(self.results),
            saved=counts["saved"],
            already_saved=counts["already_saved"],
            skipped=counts["skipped"],
            failed=counts["failed"],
            reasons=reasons,
            links=links,
            items=items,
        )

    def check_count(self):
        self.openings.check(self.book)

    def identify(self, card):
        key = dict(
            conversation=self.book.owner,
            card_date=card.month,
            text=card.text,
            cover=card.prior_cover or card.cover,
        )
        row = self.book.find(key, other_text=card.other_text, used=self.assigned)
        if row is None:
            row = self.book.adjacent(key, card.precision, self.assigned, other_text=card.other_text)
        if row is not None:
            return row
        # Stored ordinals still belong to a single primary mask.
        return dict(key, occurrence=len(self.book.siblings(key)) + 1, date_precision=card.precision)

    def completed(self, row, card):
        if id(row) not in self.results:
            status = row.get("status")
            if status in SUCCESS:
                record = self.book.library[row["sha256"]]
                redroid.verify(redroid.destination(self.args.settings, record), record)
                self.results[id(row)] = (row, dict(row, status="already_saved"))
                self.failures = 0
            elif status == "skipped" and (
                row["reason"] in PERMANENT
                or row["reason"] == "too_long"
                and row["duration_s"] > self.args.max_seconds
            ):
                self.results[id(row)] = (row, row.copy())
            else:
                return False
        if card.precision == "month_assumed" or uncertain_month(row):
            self.assumed.add(id(row))
        return True

    def process(self, card, layout):
        args, tablet = self.args, self.tablet
        progress = None
        for reopened in (False, True):
            self.check_count()
            if self.opened:
                pause = random.uniform(args.min_pause, args.max_pause)
                tablet.wait(pause)
                if reopened:
                    # Only the requested sleep is idle-free. The checks in wait still count.
                    progress.idle += pause
            target = card
            for attempt in range(2):
                screen, layout = tablet.stable(layout)
                targets = [
                    c
                    for c in layout.cards
                    if c.x == target.x
                    and c.y == target.y
                    and c.complete
                    and target.matches(c, aligned=not attempt)
                ]
                require(len(targets) == 1, "lost_overlap")
                target = targets[0]
                if not reopened:
                    self.pending = target.month[:7]
                    row = self.identify(target)
                    if self.completed(row, target):
                        target.handled = True
                        return row, layout
                try:
                    title = screen.read(
                        target.x + 50, target.end - 136, 490, 90, languages="chi_sim+eng", mode="6"
                    )
                    author = screen.read(
                        target.x + 50, target.end - 46, 490, 40, languages="chi_sim+eng"
                    )
                    break
                except Stop as exc:
                    if attempt or str(exc) != "stale_screen":
                        raise
            target.handled = True
            if not reopened:
                fresh = not row.get("attempts")
                args.share = redroid.share(row.get("share_link"), reason="icon")
            row["date_precision"] = target.precision
            args.card_date = row["card_date"]
            args.title, args.author = title, author
            tablet.check()
            tablet.expect(GALLERY)
            self.check_count()
            if fresh and not reopened:
                self.book.append(row, other_text=target.other_text)
            self.book.reserve(row, args.max_seconds)
            self.results[id(row)] = (row, outcome("failed", "interrupted"))
            self.pending = None
            tablet.send(
                GALLERY,
                screen,
                "tap",
                target.x + 283,
                (target.y + target.end - 136) // 2,
                opening=True,
            )
            self.opened = True
            if not progress:
                progress = Progress()
            screen, state = tablet.arrive(
                PLAYER, Screen.player, on_timeout=None if reopened else Screen.bright_player
            )
            screen.fresh()
            bright = state is None
            if bright:
                result = outcome("failed", "bright_player")
            else:
                result = playback(tablet, progress, reopened)
            if result:
                if fresh and result["status"] == "already_saved":
                    result["review"] = "first_already_saved"
                self.results[id(row)] = (row, result)
                self.book.write(row, **result, **args.share)
                if result["status"] == "failed":
                    self.failures += 1
                elif result["status"] in SUCCESS:
                    self.failures = 0
            tablet.check()
            require(self.failures < 5, "failures")
            if bright:
                screen = tablet.screen(PLAYER)
                screen.bright_player()
                tablet.send(PLAYER, screen, "keyevent", "BACK")
            else:
                tablet.back()
            _, layout = tablet.stable(layout)
            self.check_count()
            if result:
                return row, layout
        raise Stop("unknown_result")

    def walk(self):
        self.tablet.enter()
        self.book.prior = {id(row) for row in self.book.rows}
        # Takeover restarts the scan and its assignments, but keeps reported results.
        self.assigned = {}
        positions = {}
        still = 0
        screen, layout = self.tablet.stable()
        while True:
            pending = moved = False
            for index in range(len(layout.cards)):
                card = layout.cards[index]
                if not card.top_known:
                    self.pending = card.month[:7]
                    require(
                        any(
                            x == card.x and y + h == layout.origin + card.end
                            for (x, y), h in positions.items()
                        ),
                        "cut_top",
                    )
                    self.pending = None
                    continue
                if not card.complete:
                    pending = pending or card.month[:7]
                    continue
                pos = card.x, layout.origin + card.y
                if pos in positions:
                    continue
                if pending:
                    continue
                self.pending = card.month[:7]
                row = self.identify(card)
                positions[pos] = card.end - card.y
                if self.completed(row, card):
                    card.handled = True
                else:
                    row, layout = self.process(card, layout)
                    moved = True
                self.assigned[id(row)] = row
                self.pending = None
            if still >= 3:
                self.pending = pending
                require(not pending, "cut_bottom")
                return
            if moved or time.monotonic() - screen.start > 3:
                screen, layout = self.tablet.stable(layout)
            self.tablet.send(GALLERY, screen, "swipe", 584, 1450, 584, 930, 900)
            screen, new = self.tablet.stable(layout, swiped=True)
            still = still + 1 if new.origin == layout.origin else 0
            layout = new

    def execute(self, directory):
        self.openings = Openings(directory, self.args)
        self.book = Journal(self.args, self.openings)
        self.check_count()
        # A loopback device serial alone does not constrain an overridden ADB server.
        server = os.environ.get("ADB_SERVER_SOCKET", "")
        require(
            (not server or re.fullmatch(r"tcp:127\.0\.0\.1:[0-9]{1,5}", server))
            and os.environ.get("ANDROID_ADB_SERVER_ADDRESS", "") in ("", "127.0.0.1"),
            "adb_server",
        )
        with awake() as child:
            self.tablet = Tablet(self.args, child)
            self.args.before_publish = self.tablet.before_publish
            self.tablet.check()
            self.tablet.setup()
            for attempt in range(11):
                try:
                    self.walk()
                    return "bottom"
                except Takeover:
                    self.pending = None
                    require(attempt < 10, "takeovers")
                    self.tablet.wait(120)
                    self.check_count()


def command(args):
    run = Run(args)
    mask = os.umask(0o077)
    try:
        require(args.until > time.time(), "until")
        directory = openings_directory(args.settings.capture_dir)
        with redroid.writer(directory), redroid.writer(args.settings.capture_dir):
            reason = run.execute(directory)
    except Stop as exc:
        reason = str(exc)
    except redroid.Stop as exc:
        reason = exc.reason
    except KeyboardInterrupt:
        reason = "interrupted"
    except (OSError, media.MediaError, subprocess.SubprocessError, ValueError, OverflowError):
        reason = "tool_error"
    finally:
        os.umask(mask)
    print(json.dumps(run.report(reason), allow_nan=False))
    return 0 if reason in ("until", "count", "bottom") else 1
