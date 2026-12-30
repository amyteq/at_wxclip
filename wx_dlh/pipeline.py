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
import re
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from wx_dlh import downloader, workflow
from wx_dlh.capture import Event, Media
from wx_dlh.downloader import DownloadResult, Progress, human_size


def echo_line(line: str) -> None:
    print(line, flush=True)


def capture_failure(exc: Exception) -> str:
    """Transport exceptions can contain the full signed URL or key."""
    if isinstance(exc, downloader.HeaderMismatch):
        reason = (
            "The link and key may belong to different playbacks. "
            "Try playing the clip again with capture running."
        )
    elif isinstance(exc, downloader.DownloadError):
        reason = str(exc)
    else:
        reason = "Check the connection and output directory."
    return f"This clip was not downloaded. {reason}"


def download_capture(
    media: Media,
    dest: Path,
    capture_dir: Path,
    *,
    decode_key: str | None = None,
    resume: bool = True,
    overwrite: bool = False,
    user_agent: str = downloader.DEFAULT_USER_AGENT,
    timeout: float = downloader.DEFAULT_TIMEOUT,
    on_progress: Callable[[Progress], None] | None = None,
    download: Callable[..., DownloadResult] | None = None,
) -> DownloadResult:
    """Only a failed MP4 check with the recorded key warrants a history search."""
    transfer = download or downloader.download
    key = decode_key if decode_key is not None else media.decode_key

    def fetch(url: str, *, probed_size: int | None = None) -> DownloadResult:
        return transfer(
            url,
            dest,
            decode_key=key,
            expected_size=media.file_size,
            resume=resume and probed_size is None,
            overwrite=overwrite,
            require_mp4=True,
            probed_size=probed_size,
            user_agent=user_agent,
            timeout=timeout,
            on_progress=on_progress,
        )

    try:
        return fetch(media.download_url)
    except downloader.HeaderMismatch:
        if key != media.decode_key:
            raise
        for link in _history_links(media, capture_dir)[:3]:
            size = downloader.probe_mp4(link, key, user_agent=user_agent, timeout=timeout)
            if size is not None:
                return fetch(link, probed_size=size)
        raise


class CaptureRunner:
    """Turns capture events into finished files, and knows when it has enough.

    `stop_after` downloads are all it waits for; once they are in, `on_finished` fires and
    the caller can stop the proxy. Zero means never stop on its own.
    """

    def __init__(
        self,
        dest_dir: Path,
        *,
        capture_dir: Path = Path("captures"),
        index: int = 0,
        all_media: bool = False,
        max_size: int | None = None,
        stop_after: int = 1,
        overwrite: bool = False,
        resume: bool = True,
        user_agent: str = downloader.DEFAULT_USER_AGENT,
        timeout: float = downloader.DEFAULT_TIMEOUT,
        echo: Callable[[str], None] = echo_line,
        on_progress: Callable[[Media, Progress], None] | None = None,
        download: Callable[..., DownloadResult] = downloader.download,
        on_finished: Callable[[], None] | None = None,
    ) -> None:
        self.dest_dir = Path(dest_dir)
        self.capture_dir = Path(capture_dir)
        self.resume = resume
        self.user_agent = user_agent
        self.timeout = timeout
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
                self.echo("!! skipping clip with invalid decode_key")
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
            result = download_capture(
                media,
                dest,
                self.capture_dir,
                download=self.download,
                resume=self.resume,
                user_agent=self.user_agent,
                timeout=self.timeout,
                overwrite=self.overwrite,
                on_progress=(
                    (lambda progress, m=media: self.on_progress(m, progress))
                    if self.on_progress is not None
                    else None
                ),
            )
        except Exception as exc:  # a failed clip must not take the proxy down with it
            with self._lock:
                self._seen.discard(media.clip)
                self.failures.append((media, exc))
            self.echo(f"!! download failed: {capture_failure(exc)}")
            return
        self.results.append(result)
        self.echo(f"<- {result.summary()}")
        if result.looks_like_mp4:
            workflow.notify_saved(
                result.path, media.description, media.nickname, download_dir=self.dest_dir
            )
        if self.stop_after and len(self.results) == self.stop_after:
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
            lines += [f"  {capture_failure(exc)}" for _, exc in self.failures]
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


def _jsonl_records(path: Path) -> Iterator[dict]:
    """A damaged physical line must not hide the next record or an earlier one."""
    with path.open("rb") as stream:
        for line in stream:
            try:
                record = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError):
                continue
            if isinstance(record, dict):
                yield record


def read_capture_log(path: Path) -> list[dict]:
    """Skip damaged rows, but surface errors opening the selected log."""
    return list(_jsonl_records(Path(path)))


_FINDER_HOST = re.compile(r"finder[a-z0-9]{0,57}\.video\.qq\.com")
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_BAD_TARGET = re.compile(r"[^\x21-\x7e]|[\\#]|%(?![0-9a-fA-F]{2})")
# WeChat's player adds this to each connection. The signed link stays the same.
_PLAYER_TAG = re.compile(r"&_pUid_=[^&]*")


def _clip_id(query: str) -> str | None:
    try:
        values = parse_qs(query, keep_blank_values=True, errors="strict").get("encfilekey", [])
    except UnicodeError:
        return None
    return values[0] if len(values) == 1 and values[0].strip() else None


def _recorded_link(row: dict, selected_host: str, clip_id: str) -> str | None:
    """Accept only successful proxy GETs. Never re-encode a signed request target."""
    if (
        row.get("kind") != "flow"
        or row.get("method") != "GET"
        or row.get("status") not in (200, 206)
    ):
        return None
    content_type = row.get("content_type", "")
    if not isinstance(content_type, str):
        return None
    mime = content_type.partition(";")[0].strip().lower()
    if (
        mime
        and not mime.startswith("video/")
        and mime not in ("application/octet-stream", "binary/octet-stream", "application/mp4")
    ):
        return None
    host, path = row.get("host"), row.get("path")
    if not isinstance(host, str) or not host.isascii() or not isinstance(path, str):
        return None
    host = host.lower()
    if host != selected_host and not (
        _FINDER_HOST.fullmatch(selected_host) and _FINDER_HOST.fullmatch(host)
    ):
        return None
    if not path.startswith("/") or path.startswith("//") or _BAD_TARGET.search(path):
        return None
    if _clip_id(path.partition("?")[2]) != clip_id:
        return None
    return f"https://{host}{path}"


def _history_links(media: Media, capture_dir: Path) -> list[str]:
    """Keep the most recent sighting of each distinct signed link for this clip."""
    try:
        selected = urlsplit(media.download_url)
    except ValueError:
        return []
    clip_id = _clip_id(selected.query)
    host = selected.netloc.lower()
    if not clip_id or not all(_HOST_LABEL.fullmatch(label) for label in host.split(".")):
        return []
    current = _PLAYER_TAG.sub("", f"{selected.path}?{selected.query}")
    latest: dict[str, tuple[datetime, str, int, str]] = {}
    for log in capture_dir.glob("traffic-*.jsonl"):
        try:
            if log.is_symlink() or not log.is_file():
                continue
            modified = datetime.fromtimestamp(log.stat().st_mtime, UTC)
            for line, row in enumerate(_jsonl_records(log)):
                link = _recorded_link(row, host, clip_id)
                if not link:
                    continue
                signed = _PLAYER_TAG.sub("", row["path"])
                if signed == current:
                    continue
                at = _timestamp(row["at"]) if "at" in row else modified
                if at is None:
                    continue
                rank = at, log.name, line, link
                if signed not in latest or rank > latest[signed]:
                    latest[signed] = rank
        except OSError:
            continue  # Optional history can disappear or be unreadable.
    return [link for *_, link in sorted(latest.values(), reverse=True)]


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


def _timestamp(received_at: object) -> datetime | None:
    if not isinstance(received_at, str):
        return None
    try:
        timestamp = datetime.fromisoformat(received_at)
        if timestamp.tzinfo is None:
            return None
        return timestamp.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def capture_rows(records: Iterable[dict], *, only_valid: bool = True) -> Iterator[CaptureRow]:
    """Keep repeated URLs paired with their own event in the caller's record order."""
    for record in records:
        entries = media_from_log([record], only_valid=only_valid)
        if not entries:
            continue
        timestamp = _timestamp(record.get("received_at"))
        capture_time = timestamp.strftime("%Y-%m-%d %H:%M:%S UTC") if timestamp else None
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
