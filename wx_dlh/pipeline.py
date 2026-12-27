"""From a capture event to a playable file: pick the media, download it, decrypt it.

`wx-dlh capture` is `wx-dlh proxy` with this bolted on. The proxy hands every event the
hook script posts to `CaptureRunner.on_event`, which runs in mitmproxy's event loop, so
all it does is choose and enqueue; the downloading happens on one worker thread, one file
at a time, because two 585 MB downloads racing each other help nobody.

The decrypt worker reports one clip at a time. A page capture can carry the whole feed -
eight `media[]` entries on the machine this was measured on, not the one the reference
implementation assumes - and only the operator knows which one they just played. The
default is therefore the same as the reference implementation's, `media[0]`, with
`--index` and `--all` for the times it is not.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from wx_dlh import downloader
from wx_dlh.capture import Event, Media
from wx_dlh.downloader import DownloadResult, Progress, human_size


def echo_line(line: str) -> None:
    print(line, flush=True)


class CaptureRunner:
    """Turns capture events into finished files, and knows when it has enough.

    `stop_after` downloads are all it waits for; once they are in, `on_finished` fires and
    the caller can stop the proxy. Zero means never stop on its own.
    """

    def __init__(
        self,
        dest_dir: Path,
        *,
        index: int = 0,
        all_media: bool = False,
        max_size: int | None = None,
        stop_after: int = 1,
        overwrite: bool = False,
        echo: Callable[[str], None] = echo_line,
        on_progress: Callable[[Media, Progress], None] | None = None,
        download: Callable[..., DownloadResult] = downloader.download,
        on_finished: Callable[[], None] | None = None,
    ) -> None:
        self.dest_dir = Path(dest_dir)
        self.index = index
        self.all_media = all_media
        self.max_size = max_size
        self.stop_after = stop_after
        self.overwrite = overwrite
        self.echo = echo
        self.on_progress = on_progress
        self.download = download
        self.on_finished = on_finished

        self.results: list[DownloadResult] = []
        self.failures: list[tuple[Media, Exception]] = []
        self.finished = threading.Event()
        self._seen: set[str] = set()
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wx-dlh-download")

    # -- selection -----------------------------------------------------------------------

    def choose(self, event: Event) -> list[Media]:
        """Which of an event's media entries to fetch, ignoring ones already taken.

        Deduplication is by `Media.clip`: `url_token` is reissued for every capture of the
        same clip, so the full download URL would look new each time round the feed, and
        the page and the decrypt worker can name different hosts for it.
        """
        available = list(event.captures)
        if not available:
            return []
        if self.all_media:
            wanted = available
        elif self.index < len(available):
            wanted = [available[self.index]]
        else:
            self.echo(
                f"!! --index {self.index} but this capture carried "
                f"{len(available)} media entries; skipping"
            )
            return []

        chosen = []
        for media in wanted:
            if not media.decode_key_ok:
                self.echo(f"!! skipping {media.url[:80]}: decode_key {media.decode_key!r} is bad")
                continue
            if self.max_size is not None:
                if media.file_size is None:
                    self.echo("-- skipping clip with unknown size (--max-size is set)")
                    continue
                if media.file_size > self.max_size:
                    self.echo(
                        f"-- skipping {human_size(media.file_size)} clip "
                        f"(over --max-size {human_size(self.max_size)})"
                    )
                    continue
            with self._lock:
                if media.clip in self._seen:
                    continue
                self._seen.add(media.clip)
            chosen.append(media)
        return chosen

    def destination(self, media: Media) -> Path:
        """Where a clip lands. The name is derived from the clip, not from the clock, so
        capturing the same video twice finds the file already there instead of fetching
        it again."""
        return self.dest_dir / downloader.suggest_filename(
            media.url, description=media.description, nickname=media.nickname
        )

    # -- the proxy's entry point ---------------------------------------------------------

    def on_event(self, event: Event) -> None:
        """Called from the proxy's event loop: choose and enqueue, never block."""
        for media in self.choose(event):
            self._pool.submit(self._fetch, media)

    def _fetch(self, media: Media) -> None:
        if not self.all_media and self.finished.is_set():
            return
        dest = self.destination(media)
        if dest.exists() and not self.overwrite:
            self.echo(f"-- already downloaded: {dest}")
            return
        size = f" ({human_size(media.file_size)})" if media.file_size else ""
        self.echo(f"-> downloading{size} to {dest}")
        try:
            result = self.download(
                media.download_url,
                dest,
                decode_key=media.decode_key,
                expected_size=media.file_size,
                overwrite=self.overwrite,
                on_progress=(
                    (lambda progress, m=media: self.on_progress(m, progress))
                    if self.on_progress is not None
                    else None
                ),
            )
        except Exception as exc:  # a failed clip must not take the proxy down with it
            self.failures.append((media, exc))
            self.echo(f"!! download failed: {exc}")
            return
        self.results.append(result)
        self.echo(f"<- {result.summary()}")
        if not result.looks_like_mp4:
            self.echo("!! the decrypted head is not an mp4 box - the decode_key looks wrong")
        if self.stop_after and len(self.results) >= self.stop_after:
            self.finished.set()
            if self.on_finished is not None:
                self.on_finished()

    # -- lifecycle -----------------------------------------------------------------------

    def wait(self, timeout: float | None = None) -> bool:
        return self.finished.wait(timeout)

    def close(self) -> None:
        """Let the download in flight finish; the file on disk is worth the wait."""
        self._pool.shutdown(wait=True)

    def summary(self) -> str:
        lines = [f"downloaded {len(self.results)} file(s)"]
        lines += [f"  {result.path}" for result in self.results]
        if self.failures:
            lines.append(f"{len(self.failures)} failed:")
            lines += [f"  {media.url[:80]}: {exc}" for media, exc in self.failures]
        return "\n".join(lines)


def capture_logs(capture_dir: Path, name: str = "captures") -> list[Path]:
    """Every `captures/<name>-*.jsonl`, most recently written first.

    The CLI numbers only the newest log. Titles can come from any log.
    """
    mtimes = {}
    for path in Path(capture_dir).glob(f"{name}-*.jsonl"):
        try:
            mtimes[path] = path.stat().st_mtime
        except FileNotFoundError:  # Removed between directory listing and stat.
            continue
    return sorted(mtimes, key=mtimes.__getitem__, reverse=True)


def newest_capture_log(capture_dir: Path, name: str = "captures") -> Path | None:
    """The most recently written `captures/captures-*.jsonl`, if there is one."""
    logs = capture_logs(capture_dir, name)
    return logs[0] if logs else None


def read_capture_log(path: Path) -> list[dict]:
    """Skip damaged UTF-8 or JSON lines and let the caller handle file errors."""
    records = []
    with Path(path).open("rb") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                record = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(record, dict):
                records.append(record)
    return records


def media_from_log(records: Sequence[dict], *, only_valid: bool = True) -> list[Media]:
    """Every media entry in a `captures/captures-*.jsonl` feed, in the order recorded.

    This is how `wx-dlh download --from-capture` finds a URL again without making the
    operator copy a 600-character link out of a log by hand.
    """
    out: list[Media] = []
    for record in records:
        for payload in record.get("media") or []:
            if not isinstance(payload, dict):
                continue
            media = Media.from_payload(payload)
            if only_valid and not (media.url and media.decode_key_ok):
                continue
            out.append(media)
    return out


@dataclass
class CaptureRow:
    """A media entry and the display details of the event that supplied it."""

    media: Media
    capture_time: str | None
    liteapp: bool


def _capture_time(received_at: object) -> str | None:
    """Display the proxy's receipt time without assuming the reader's local time zone."""
    if not isinstance(received_at, str):
        return None
    try:
        timestamp = datetime.fromisoformat(received_at)
        if timestamp.tzinfo is None:
            return None
        return timestamp.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (ValueError, OverflowError):
        return None


def capture_rows(records: Iterable[dict], *, only_valid: bool = True) -> Iterator[CaptureRow]:
    """Keep repeated URLs paired with their own event in the caller's record order."""
    for record in records:
        entries = media_from_log([record], only_valid=only_valid)
        if not entries:
            continue
        capture_time = _capture_time(record.get("received_at"))
        liteapp = record.get("api") == "decrypt-worker:CUT"
        for media in entries:
            yield CaptureRow(media, capture_time, liteapp)


def _recent_rows(capture_dir: Path) -> Iterator[CaptureRow]:
    """Newest readable logs and events first, preserving feed order inside each event."""
    for log in capture_logs(capture_dir):
        try:
            records = read_capture_log(log)
        except OSError:
            continue
        for row in capture_rows(reversed(records), only_valid=False):
            if row.media.url:
                yield row


def _borrow_title(media: Media, source: Media) -> Media:
    """Keep the first nonempty description/nickname pair together."""
    if media.description or media.nickname or not (source.description or source.nickname):
        return media
    return replace(media, description=source.description, nickname=source.nickname)


def latest_rows(capture_dir: Path) -> list[CaptureRow]:
    """Keep the newest row per bare URL (including host), borrowing only missing titles."""
    by_url: dict[str, CaptureRow] = {}
    for row in _recent_rows(capture_dir):
        newest = by_url.setdefault(row.media.url, row)
        newest.media = _borrow_title(newest.media, row.media)
    return list(by_url.values())


def with_capture_title(media: Media, capture_dir: Path) -> Media:
    """Fill a selected CLI row's missing title without changing its download details."""
    if media.description or media.nickname:
        return media
    for row in _recent_rows(capture_dir):
        if row.media.url == media.url:
            media = _borrow_title(media, row.media)
            if media.description or media.nickname:
                break
    return media
