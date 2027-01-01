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

CHAT = "LauncherUI"
INFO = "SingleChatInfoUI"
FILTERS = "FTSChattingConvMultiTabUI"
GALLERY = "MsgHistoryGalleryUI"
PLAYER = "OccupyFinderUI25"
WIDTH, HEIGHT = 1168, 1866
TOP, END = 254, 1780
SHORT, TALL = 560, 960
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
    for name, kind, default, hint in (
        ("count", positive, 160, "openings per local noon-to-noon window"),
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


def private(path, *, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    require(
        kind
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600)
        and (directory or info.st_nlink == 1),
        "unsafe_path",
    )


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


class Journal:
    def __init__(self, args):
        self.path = args.settings.capture_dir / ".redroid-run.jsonl"
        private(self.path.parent, directory=True)
        self.owner = digest(args.conversation.encode())
        self.rows = []
        self.run = uuid.uuid4().hex
        if os.path.lexists(self.path):
            private(self.path)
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

    def siblings(self, key):
        return [
            row
            for row in self.rows
            if all(row[k] == key[k] for k in ("conversation", "card_date", "text"))
            and similar(row["cover"], key["cover"])
        ]

    def find(self, key):
        matches = [r for r in self.siblings(key) if r["occurrence"] == key["occurrence"]]
        require(len(matches) <= 1, "duplicate")
        return matches[0] if matches else None

    def append(self, row, *, reading=False):
        siblings = self.siblings(row)
        require(row["occurrence"] == len(siblings) + 1, "conflict" if reading else "duplicate")
        if not reading and any(id(r) in self.prior for r in siblings):
            for entry in [*siblings, row]:
                entry["review"] = "group_grew"
        self.rows.append(row)

    def used(self):
        window = night()
        return sum(row["night_count"] for row in self.rows if row["night"] == window)

    def write(self, row, **changes):
        if row.get("review") == "group_grew":
            changes["review"] = "group_grew"
        row.update(changes, run=self.run, updated_at=local_time().astimezone().isoformat())
        validate(row)
        private(self.path.parent, directory=True)
        if os.path.lexists(self.path):
            private(self.path)
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as output:
            temp = Path(output.name)
            try:
                for entry in self.rows:
                    output.write((json.dumps(entry, allow_nan=False) + "\n").encode())
                output.flush()
                os.fsync(output.fileno())
                output.close()
                os.replace(temp, self.path)
            finally:
                temp.unlink(missing_ok=True)

    def reserve(self, row, limit):
        window = night()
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
# The page between two cards has exactly this gray. A pale cover only comes near it.
PAGE = bytes(int(v == 237) for v in range(256))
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

    @property
    def complete(self):
        return self.y >= 258 and self.end < END and bool(self.text)

    def fingerprint(self, gray):
        mask = crop(gray, self.x + 52, self.end - 136, 480, 130).translate(BLACK)
        require(any(mask[-40 * 480 :]), "card_layout")
        self.text = digest(mask)
        # Keep the moving right edge and the lower-right like counter out of the sample.
        dy = (self.end - 136 - self.y - 80) // 8
        self.cover = [
            sum(crop(gray, self.x + 20 + i * 32, self.y + 8 + j * dy, 32, dy)) // (32 * dy)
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
            if a.complete and (not b.complete or not a.matches(b)):
                return False
        return self.samples(0, END - TOP) == other.samples(0, END - TOP)

    def samples(self, offset, height):
        # Ignore the scroll thumb and small overlays along the right of each column.
        start = (TOP + offset) * WIDTH
        return b"".join(
            self.gray[i + 32 : i + 435 : 9] + self.gray[i + 610 : i + 1013 : 9]
            for i in range(start, start + height * WIDTH, WIDTH * 7)
        )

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
            current = sorted((b for b in new.cards if b.y < END - dy), key=lambda c: c.x)
            if not old or len(old) != len(current):
                continue
            pairs = list(zip(old, current, strict=True))
            if all(
                a.x == b.x
                and max(TOP, a.y - dy) == b.y
                and a.end - dy == min(END - dy, b.end)
                and (not (a.complete and b.complete) or a.matches(b, aligned=not swiped or a.plain))
                for a, b in pairs
            ):
                matches = [self.shared(a, new, b, dy) for a, b in pairs if swiped or not b.plain]
                if False not in matches:
                    valid.append((dy, pairs, any(matches)))
        require(len(valid) == 1, "lost_overlap")
        dy, pairs, anchored = valid[0]
        require((anchored or not swiped) and dy <= END - TOP - 894, "lost_overlap")
        for a, b in pairs:
            if not a.complete:
                continue
            if b.plain:
                b.prior_cover = a.prior_cover if a.plain else a.cover
            if swiped or a.cover == b.cover:
                continue
            # A closer match across positions can reveal a swap despite identical text.
            change = distance(a.cover, b.cover)
            for c, d in pairs:
                if a.text == c.text and a.plain == d.plain:
                    moved = distance(a.cover, d.cover)
                    require(moved >= min(change, distance(c.cover, d.cover)), "lost_overlap")
        return dy, pairs

    def shared(self, a, new, b, dy):
        start = max(TOP, a.y - dy)
        stop = a.end - dy
        if a.plain or stop - start < 8:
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


def geometry(gray):
    require(fraction(gray, BG, 580, TOP, 8, END - TOP) >= 0.999, "column_gap")
    cards = []
    for x in (12, 590):
        # Leave the month column out. A cover can have a few gray scan lines.
        body = crop(gray, x + 175, TOP, 360, END - TOP).translate(PAGE)
        lines = [body.count(1, i, i + 360) < 360 for i in range(0, len(body), 360)]
        for start, stop in spans(not line for line in lines):
            if start and stop < len(lines) and stop - start < 8:
                lines[start:stop] = [True] * (stop - start)
        for start, stop in spans(lines):
            y, end = TOP + start, TOP + stop
            h = end - y
            if y > TOP and end < END:
                require(SHORT <= h <= TALL, "card_layout")
            require(h <= TALL, "card_layout")
            if h >= 50:
                require(fraction(gray, PAGE, x + 6, y, 18, h) < 0.5, "card_layout")
                require(fraction(gray, PAGE, x + 530, y, 18, h) < 0.5, "card_layout")
            card = Card(x, y, end)
            if y >= 258 and end < END:
                card.fingerprint(gray)
                sample = card.cover
            else:
                visible = min(h, SHORT - 136) if end == END else max(0, h - 136)
                sample = crop(gray, x + 20, y, 512, visible)[::17]
            card.plain = bool(sample) and max(sample) - min(sample) < 4
            cards.append(card)
    cards.sort(key=lambda c: (c.y, c.x))
    require(cards, "empty_gallery")
    # Small glyphs can occupy only a few pixels per line, even in a legible label.
    top = 195
    margin = crop(gray, 10, top, 155, END - top).translate(DARK)
    ink = [margin.count(1, i, i + 155) >= 2 for i in range(0, len(margin), 155)]
    for card in cards:
        if card.x == 12:
            ink[card.y - top : card.end - top] = [False] * (card.end - card.y)
    fixed = None
    labels = []
    for start, stop in spans(ink):
        y = top + start
        # The incoming month pushes the pinned one up. Only the lowest whole line applies.
        if y < cards[0].y:
            if start and 15 <= stop - start <= 20:
                require(fixed or y <= 275, "month")
                fixed = y
            continue
        if labels and y - labels[-1] < 32:
            continue
        require(stop - start <= 42 and not any(c.y <= y < c.end for c in cards), "month")
        labels.append(y)
    if labels and ink[-1] and END - labels[-1] <= 42:
        labels.pop()
    require(fixed, "month")
    return Gallery(gray, cards, labels, fixed=fixed)


def month_label(value, current):
    value = value.strip("".join(c for c in value if c.isspace() or category(c).startswith("P")))
    if value in ("This week", "This month"):
        return current
    if re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", value) and not value.startswith("0000"):
        return value + "-01"
    if not value or any(c.isdigit() for c in value):
        return ""
    raise Stop("month")


class Screen:
    def __init__(self, args):
        self.current = args.run_month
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

    def gallery(self):
        self.header()
        require(fraction(self.gray, WHITE, 100, 140, 950, 40) > 0.8)
        layout = geometry(self.gray)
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
            pictures = redroid.read_bar(g[1618 * WIDTH : 1643 * WIDTH]) is not None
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
        title = self.args.conversation
        s, page = self.arrive(CHAT, lambda s: s.launcher(title))
        require(page == "chat")
        self.send(CHAT, s, "tap", 1107, 74)
        s, _ = self.arrive(INFO, lambda s: s.info(title))
        self.entered = True
        self.send(INFO, s, "tap", 150, 368)
        s, _ = self.arrive(FILTERS, Screen.filters)
        self.send(FILTERS, s, "tap", 584, 429)

    def gallery(self):
        screen = self.screen(GALLERY)
        return screen, *screen.gallery()

    def date_cards(self, layout, months, last, pairs):
        for a, b in pairs:
            b.prior_month = a.month if a.precision == "month" else a.prior_month
            b.handled = a.handled
        previous = self.last_month
        latest = self.args.run_month
        for index, value in enumerate(months):
            cards = [c for c in layout.cards if sum(y < c.y for y in layout.labels) == index]
            known = [a for a, b in pairs if b in cards]
            overlap = next((c.prior_month for c in cards if c.prior_month), "")
            if value > latest or overlap and value != overlap:
                months[index] = value = ""
            confirmed = overlap or value
            latest = confirmed or latest
            previous = confirmed or last[index] or previous
            month = confirmed or (known[0].month if known else previous)
            for card in cards:
                card.month = month
                card.precision = "month" if value else "month_assumed"
        for a, b in pairs:
            if a.handled and a.precision == "month_assumed":
                b.month, b.precision = a.month, a.precision
            elif a.complete and b.complete and a.precision == "month":
                require(a.month == b.month, "lost_overlap")
        return previous

    def stable(self, prior=None, *, swiped=False):
        start = time.monotonic()
        old = last = None
        while True:
            reason = "loading"
            waiting = False
            try:
                screen, new, months = self.gallery()
                same = old and old.stable(new)
                if not same:
                    last, unclear = [""] * len(months), 0
                plain = [c for c in new.cards if c.plain]
                waiting = bool(plain) and time.monotonic() - start < 15
                dy, pairs = prior.shift_to(new, swiped=swiped) if prior else (0, [])
                new.origin = prior.origin + dy if prior else 0
                previous = self.date_cards(new, months, last, pairs)
                unclear = unclear + 1 if "" in months else 0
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
                if reason == "lost_overlap" and (not same or waiting):
                    old = new
                elif reason in SETTLING:
                    old = None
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
            if seconds and 0 < seconds <= args.max_seconds and len(progress.samples[-1][1]) == 1:
                progress.budget = max(180, seconds * 2 + 60)
    return outcome("failed", reason, **info)


class Run:
    def __init__(self, args):
        self.args = args
        args.run_month = local_time().strftime("%Y-%m-01")
        self.results = {}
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
            for reason in dict.fromkeys((result["reason"], row.get("review"), result["review"])):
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
        require(self.book.used() < self.args.count, "count")

    def identify(self, card):
        cover = card.prior_cover or card.cover
        matches = [
            r
            for r in self.ordered
            if r["card_date"] == card.month
            and r["text"] == card.text
            and similar(r["cover"], cover)
        ]
        key = dict(
            conversation=self.book.owner,
            card_date=card.month,
            text=card.text,
            cover=cover,
            occurrence=len(matches) + 1,
        )
        row = self.book.find(key) or dict(key, date_precision=card.precision)
        require(not any(r is row for r in self.ordered), "duplicate")
        return row

    def completed(self, row):
        if id(row) in self.results:
            return True
        status = row.get("status")
        if status in SUCCESS:
            record = self.book.library[row["sha256"]]
            redroid.verify(redroid.destination(self.args.settings, record), record)
            self.results[id(row)] = (row, dict(row, status="already_saved"))
            self.failures = 0
            return True
        if status == "skipped" and (
            row["reason"] in PERMANENT
            or row["reason"] == "too_long"
            and row["duration_s"] > self.args.max_seconds
        ):
            self.results[id(row)] = (row, row.copy())
            return True
        return False

    def process(self, row, card, layout):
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
                if not reopened and target.month != row["card_date"]:
                    self.pending = target.month[:7]
                    row = self.identify(target)
                    if self.completed(row):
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
                self.book.append(row)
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
        self.ordered = []
        positions = {}
        still = 0
        screen, layout = self.tablet.stable()
        while True:
            pending = moved = False
            for index in range(len(layout.cards)):
                card = layout.cards[index]
                if card.y < 258:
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
                if self.completed(row):
                    card.handled = True
                else:
                    row, layout = self.process(row, card, layout)
                    moved = True
                self.ordered.append(row)
                self.pending = None
            if still >= 3:
                self.pending = pending
                require(not pending, "cut_bottom")
                return
            if moved or time.monotonic() - screen.start > 3:
                screen, layout = self.tablet.stable(layout)
            self.tablet.send(GALLERY, screen, "swipe", 584, 1450, 584, 880, 900)
            screen, new = self.tablet.stable(layout, swiped=True)
            still = still + 1 if new.origin == layout.origin else 0
            layout = new

    def execute(self, child):
        # A loopback device serial alone does not constrain an overridden ADB server.
        server = os.environ.get("ADB_SERVER_SOCKET", "")
        require(
            (not server or re.fullmatch(r"tcp:127\.0\.0\.1:[0-9]{1,5}", server))
            and os.environ.get("ANDROID_ADB_SERVER_ADDRESS", "") in ("", "127.0.0.1"),
            "adb_server",
        )
        self.tablet = Tablet(self.args, child)
        self.args.before_publish = self.tablet.before_publish
        self.book = Journal(self.args)
        self.check_count()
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
        with redroid.writer(args.settings.capture_dir), awake() as child:
            reason = run.execute(child)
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
