"""Download directly unless WX_DLH_OUTBOUND_PROXY selects an outbound proxy.

Three observations from `evals/jsapi-response-linux-20260911.md` shape the transfer:

* `file_size` ran from 3.8 MB to 585 MB in one capture, so the body is streamed to disk
  in chunks and never held in memory - the M0 one-shot tool read it whole and must not be
  copied here;
* the response is one whole file, not a playlist, so a byte range resumes it cleanly;
* only the first 128 KiB are encrypted. A partial may come from another playback,
  so downloads with MP4 validation compare this prefix before resuming.

Downloads land on a `.part` file and are renamed into place once complete, so an
interrupted run leaves something resumable and never something that looks finished.
"""

from __future__ import annotations

import hashlib
import http.client
import os
import re
import socket
import ssl
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from wx_dlh.decrypt import HEAD_SAMPLE, HeadDecryptor, looks_like_mp4
from wx_dlh.keystream import HEAD_BYTES

#: The reference implementation asks as desktop Chrome. Keep it: the CDN is not obliged
#: to serve a default urllib user agent, and this is the combination known to work.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/100.0.4896.127 Safari/537.36"
)

#: Read size. Small enough that progress moves, large enough to stay out of the way.
CHUNK_SIZE = 1 << 16

#: Suffix of the file being written. Renamed away only once the byte count checks out.
PART_SUFFIX = ".part"

DEFAULT_TIMEOUT = 30.0
_HEAD_RANGE = f"bytes=0-{HEAD_BYTES - 1}"
_MP4_HEADER_SIZE = 8  # The ftyp box type ends at byte eight.
_PROXY_REFUSED = "Download could not reach the server. The outbound proxy refused the connection."

_UNSAFE_NAME = re.compile(r"[^\w.\- ]+", re.UNICODE)
_RUNS_OF_SPACE = re.compile(r"\s+")


class DownloadError(RuntimeError):
    """The download could not be completed. A `.part` file may be left to resume from."""


class HeaderMismatch(DownloadError):
    """The transfer failed its MP4 check before publication."""


def slugify(text: str, *, limit: int = 60) -> str:
    """A file-name fragment: keeps letters (Chinese included), drops everything else."""
    cleaned = _RUNS_OF_SPACE.sub(" ", _UNSAFE_NAME.sub(" ", text)).strip()
    return cleaned.replace(" ", "-")[:limit].strip("-.")


def suggest_filename(
    url: str, *, description: str = "", nickname: str = "", suffix: str = ".mp4"
) -> str:
    """Name a clip by what it is, and end every name with a digest of its URL.

    The digest is not decoration. It makes the name unique (two clips can share a
    description) and stable (the same clip captured again gets the same name), which is
    what lets a second `wx-dlh capture` say "already downloaded" instead of fetching 585 MB
    again. Both `description` and `nickname` came back empty on Linux, so `video-<digest>`
    is the common case rather than the exception.

    Pass the media's bare `url`, never `download_url`: the token is reissued on every
    capture of the same video, and hashing it would give one clip a new name each time.
    """
    digest = hashlib.sha1(url.encode("utf-8"), usedforsecurity=False).hexdigest()[:10]
    for candidate in (description, nickname):
        slug = slugify(candidate)
        if slug:
            return f"{slug}-{digest}{suffix}"
    return f"video-{digest}{suffix}"


@dataclass(frozen=True)
class Progress:
    """Where a running download has got to."""

    downloaded: int
    total: int | None
    resumed_from: int
    elapsed: float

    @property
    def fraction(self) -> float | None:
        if not self.total:
            return None
        return min(1.0, self.downloaded / self.total)

    @property
    def bytes_per_second(self) -> float:
        fresh = self.downloaded - self.resumed_from
        return fresh / self.elapsed if self.elapsed > 0 else 0.0

    def line(self) -> str:
        """One terminal line, meant to be reprinted over itself."""
        done = human_size(self.downloaded)
        rate = f"{human_size(int(self.bytes_per_second))}/s"
        if self.total:
            return f"{self.fraction:6.1%}  {done} / {human_size(self.total)}  {rate}"
        return f"        {done}  {rate}"


#: Suffixes `--max-size` understands. Both `100M` and `100MiB` mean 1024-based megabytes;
#: nothing here is measured precisely enough for the decimal reading to be worth the
#: confusion.
_SIZE_UNITS = {
    "": 1,
    "b": 1,
    "k": 1 << 10,
    "kb": 1 << 10,
    "kib": 1 << 10,
    "m": 1 << 20,
    "mb": 1 << 20,
    "mib": 1 << 20,
    "g": 1 << 30,
    "gb": 1 << 30,
    "gib": 1 << 30,
}


def parse_size(text: str) -> int:
    """`"600m"` -> 629145600. Raises ValueError on anything else."""
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]*)\s*", text)
    unit = _SIZE_UNITS.get(match.group(2).lower()) if match else None
    if unit is None:
        raise ValueError(f"{text!r} is not a size; try 600m, 2g or a plain byte count")
    return int(float(match.group(1)) * unit)


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GiB"  # pragma: no cover - the loop above always returns


@dataclass(frozen=True)
class DownloadResult:
    """A finished file, and enough detail to tell whether it is the right one."""

    path: Path
    size: int
    resumed_from: int
    decrypted: int
    head: bytes
    elapsed: float
    expected_size: int | None = None

    @property
    def looks_like_mp4(self) -> bool:
        """False either because nothing was decrypted or because the key was wrong."""
        return looks_like_mp4(self.head)

    @property
    def size_matches(self) -> bool | None:
        """None when the capture did not say how large the file should be."""
        if self.expected_size is None:
            return None
        return self.size == self.expected_size

    def summary(self) -> str:
        parts = [f"{self.path}: {human_size(self.size)} ({self.size} bytes)"]
        if self.resumed_from:
            parts.append(f"resumed from {human_size(self.resumed_from)}")
        if self.decrypted and self.looks_like_mp4:
            parts.append(f"decrypted {self.decrypted} bytes, head {self.head.hex()} (mp4)")
        if self.size_matches is False:
            parts.append(f"!! file_size said {self.expected_size}")
        return "\n  ".join(parts)


def _content_length(headers: Any) -> int | None:
    raw = headers.get("Content-Length", headers.get("content-length"))
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _opener(*, allow_redirects: bool) -> urllib.request.OpenerDirector:
    proxy = os.environ.get("WX_DLH_OUTBOUND_PROXY")
    proxies = {"http": proxy, "https": proxy} if proxy else {}
    handlers = [urllib.request.ProxyHandler(proxies)]
    if not allow_redirects:
        handlers.append(_NoRedirect())
    return urllib.request.build_opener(*handlers)


def _interrupted(reason: str, part: Path | None) -> DownloadError:
    if part and part.is_file():
        reason += " The .part file was kept."
    return DownloadError(reason)


def _transport_error(
    exc: Exception, part: Path | None, *, reading: bool = False, proxied: bool = False
) -> DownloadError:
    cause = getattr(exc, "reason", exc)
    if tunnel := re.match(r"Tunnel connection failed: ([0-9]{3})(?:\s|$)", str(cause)):
        reason = f"The outbound proxy tunnel failed (HTTP {tunnel[1]})."
        if tunnel[1] in ("502", "504"):
            reason += " The proxy could not reach the media server."
    elif proxied and isinstance(cause, ConnectionRefusedError):
        reason = _PROXY_REFUSED
    elif proxied and isinstance(cause, socket.gaierror):
        reason = "Could not resolve the outbound proxy name. Check WX_DLH_OUTBOUND_PROXY."
    elif isinstance(cause, socket.gaierror):
        reason = "Could not resolve the server name. Check DNS."
    elif isinstance(cause, ssl.SSLCertVerificationError):
        reason = "TLS certificate verification failed."
    elif isinstance(cause, TimeoutError):
        reason = "The network request timed out."
    elif reading:
        reason = "Network transfer interrupted."
    else:
        reason = "Download could not reach the media server."
    return _interrupted(reason, part)


def _read(response: Any, size: int, part: Path | None) -> bytes:
    try:
        return response.read(size)
    except (OSError, http.client.HTTPException) as exc:
        raise _transport_error(exc, part, reading=True) from None


def _read_up_to(response: Any, limit: int, part: Path | None = None) -> bytes:
    data = bytearray()
    while len(data) < limit:
        chunk = _read(response, min(CHUNK_SIZE, limit - len(data)), part)
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def _range_size(headers: Any, start: int, part: Path | None, *, probe: bool = False) -> int:
    raw = headers.get("Content-Range", headers.get("content-range", ""))
    match = re.fullmatch(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)", raw, re.IGNORECASE)
    if not match:
        raise _interrupted("Missing media range.", part)
    first, last, size = map(int, match.groups())
    end = min(HEAD_BYTES, size) if probe else size
    if (
        first != start
        or first > last
        or last + 1 != end
        or _content_length(headers) not in (None, end - start)
    ):
        raise _interrupted("Incomplete media range.", part)
    return size


def _range_head(response: Any, key: str, part: Path | None = None) -> tuple[bytes, int]:
    size = _range_size(response.headers, 0, part, probe=True)
    count = min(HEAD_BYTES, size)
    body = _read_up_to(response, count, part)
    if len(body) != count:
        raise _interrupted("The header transfer was interrupted.", part)
    return HeadDecryptor(key).update(body), size


def probe_mp4(
    url: str,
    decode_key: str,
    *,
    user_agent: str = DEFAULT_USER_AGENT,
    timeout: float = DEFAULT_TIMEOUT,
) -> int | None:
    """Return the object's reported size only for a complete, matching head."""
    request = urllib.request.Request(url, headers={"User-Agent": user_agent, "Range": _HEAD_RANGE})
    try:
        with _opener(allow_redirects=False).open(request, timeout=timeout) as response:
            if response.status != 206:
                return None
            head, size = _range_head(response, decode_key)
    except urllib.error.HTTPError as exc:
        exc.close()
        return None
    except (DownloadError, OSError, ValueError, http.client.HTTPException):
        return None
    return size if looks_like_mp4(head) else None


def _isolate(part: Path) -> None:
    """Keep rejected bytes out of both the resume path and the flat dashboard listing."""
    directory = Path(tempfile.mkdtemp(prefix=".failed-", dir=part.parent))
    part.rename(directory / part.name)


def _promote(part: Path, dest: Path, require_mp4: bool) -> bytes:
    with part.open("rb") as stream:
        head = stream.read(HEAD_SAMPLE)
    if require_mp4 and not looks_like_mp4(head):
        _isolate(part)
        raise HeaderMismatch("MP4 header check failed")
    part.replace(dest)
    return head


def download(
    url: str,
    dest: Path,
    *,
    decode_key: str | None = None,
    expected_size: int | None = None,
    resume: bool = True,
    overwrite: bool = False,
    require_mp4: bool = False,
    probed_size: int | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
    timeout: float = DEFAULT_TIMEOUT,
    chunk_size: int = CHUNK_SIZE,
    head_bytes: int = HEAD_BYTES,
    on_progress: Callable[[Progress], None] | None = None,
    progress_interval: float = 0.25,
    urlopen: Callable[..., Any] | None = None,
) -> DownloadResult:
    """Fetch `url` into `dest`, decrypting the head with `decode_key` on the way.

    With `require_mp4`, validate the staged head before publication. A probed link
    must deliver the size from its range response without redirecting.
    """
    dest = Path(dest)
    if dest.exists() and not overwrite:
        raise DownloadError(f"{dest} already exists (pass overwrite to replace it)")
    part = dest.with_name(dest.name + PART_SUFFIX)
    dest.parent.mkdir(parents=True, exist_ok=True)

    offset = part.stat().st_size if part.is_file() else 0
    if require_mp4 and offset:
        with part.open("rb") as stream:
            previous = stream.read(HEAD_BYTES if resume else HEAD_SAMPLE)
        if len(previous) >= _MP4_HEADER_SIZE and not looks_like_mp4(previous):
            _isolate(part)
            offset = 0
    elif not resume:
        part.unlink(missing_ok=True)
    elif offset and not decode_key:
        # A previous decrypting download may have left plaintext in the same .part.
        with part.open("rb") as stream:
            header = stream.read(_MP4_HEADER_SIZE)
        if len(header) < _MP4_HEADER_SIZE or looks_like_mp4(header):
            offset = 0

    proxy = os.environ.get("WX_DLH_OUTBOUND_PROXY") if urlopen is None else None
    if urlopen is None:
        urlopen = _opener(allow_redirects=probed_size is None).open

    def open_range(span: str | None) -> Any:
        request = urllib.request.Request(url, headers={"User-Agent": user_agent})
        if span:
            request.add_header("Range", span)
        origin = request.host
        try:
            return urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            return exc  # A 416 can confirm completion, but only for the requested offset.
        except (http.client.InvalidURL, ValueError):
            if proxy:
                try:
                    address = urlsplit(proxy if "/" in proxy else f"//{proxy}")
                    _ = address.port  # urlsplit validates the port only on access.
                    if not address.hostname or " " in address.hostname:
                        raise ValueError
                except ValueError:
                    raise DownloadError("invalid WX_DLH_OUTBOUND_PROXY address") from None
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise _transport_error(exc, part, proxied=request.host != origin) from None

    started = time.monotonic()
    start_at = offset if resume else 0
    response = None
    if start_at and require_mp4 and decode_key:
        start_at = 0
        response = open_range(_HEAD_RANGE)
        if response.status == 206:
            with response:
                head, probed_size = _range_head(response, decode_key, part)
            if not looks_like_mp4(head):
                if len(previous) < _MP4_HEADER_SIZE and head.startswith(previous):
                    _isolate(part)
                raise HeaderMismatch("MP4 header check failed")
            if head.startswith(previous) and offset <= probed_size:
                start_at = offset
            response = None
    if response is None:
        response = open_range(f"bytes={start_at}-" if start_at else None)

    with response:
        status = getattr(response, "status", None) or response.getcode()
        if status == 416 and start_at:
            if start_at == (probed_size if require_mp4 else expected_size):
                head = _promote(part, dest, require_mp4)
                elapsed = time.monotonic() - started
                return DownloadResult(dest, start_at, start_at, 0, head, elapsed, expected_size)
            if not require_mp4:
                raise DownloadError(
                    f"the server rejected a resume from {start_at} bytes; "
                    f"delete {part} and download again"
                )
        if status not in (200, 206):
            reason = _PROXY_REFUSED if status == 407 else f"HTTP {status}."
            if status in (403, 404, 410):
                reason += (
                    " The link may have expired. Try playing the clip again "
                    "with capture running to get a new link."
                )
            raise _interrupted(reason, part)
        if start_at and status != 206:
            # The range header was ignored: the body starts at zero, so must we.
            start_at = 0
            if not require_mp4:
                part.unlink(missing_ok=True)
        length = _content_length(response.headers)
        total = start_at + length if length is not None else None
        if require_mp4 and status == 206:
            total = _range_size(response.headers, start_at, part)
        elif require_mp4 and total is not None and total < 0:
            # A negative Content-Length gives no usable size for a full response.
            total = None
        if probed_size is not None:
            if total is not None and total != probed_size:
                raise _interrupted("Media size changed after the header check.", part)
            total = probed_size
        if require_mp4 and total is None and expected_size:
            # Without a server length the recorded size is our only truncation check.
            total = expected_size

        decryptor = (
            HeadDecryptor(decode_key, offset=start_at, head_bytes=head_bytes)
            if decode_key
            else None
        )
        downloaded = start_at
        last_report = 0.0

        prefix = b""
        if require_mp4 and decryptor is not None and not start_at:
            prefix = decryptor.update(_read_up_to(response, HEAD_SAMPLE, part))
            downloaded += len(prefix)
            if len(prefix) >= _MP4_HEADER_SIZE or total is None or downloaded == total:
                if not looks_like_mp4(prefix):
                    raise HeaderMismatch("MP4 header check failed")
            elif part.is_file():
                raise _interrupted("The transfer was interrupted before the MP4 header.", part)

        with part.open("ab" if start_at else "wb") as fh:
            fh.write(prefix)
            while chunk := _read(response, chunk_size, part):
                if decryptor is not None:
                    chunk = decryptor.update(chunk)
                fh.write(chunk)
                downloaded += len(chunk)
                now = time.monotonic()
                if on_progress is not None and now - last_report >= progress_interval:
                    last_report = now
                    on_progress(Progress(downloaded, total, start_at, now - started))

    elapsed = time.monotonic() - started
    if on_progress is not None:
        on_progress(Progress(downloaded, total, start_at, elapsed))

    if total is not None and downloaded != total:
        raise _interrupted(
            f"Network transfer interrupted. Download ended at {downloaded} of {total} bytes.", part
        )

    head = _promote(part, dest, require_mp4)
    decrypted = min(downloaded, head_bytes) if decryptor is not None else 0
    return DownloadResult(dest, downloaded, start_at, decrypted, head, elapsed, expected_size)
