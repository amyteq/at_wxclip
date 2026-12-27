"""What the proxy injects, and where.

The reference implementation pulls its hook script from `res.wx.qq.com` because the
Channels page ships a CSP that blocks inline scripts. We serve the script from the page's
own origin instead: `script-src 'self'` accepts it, and it keeps the whole exchange -
script fetch and capture POST - on one host, so no CORS preflight is involved either.

Everything here is pure string work so it can be tested without a proxy running.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from pathlib import Path

#: Every wx-dlh endpoint lives under this path prefix, on whatever host asks for it.
WX_DLH_PREFIX = "/__wx-dlh/"
SCRIPT_NAME = "inject.js"
SCRIPT_PATH = WX_DLH_PREFIX + SCRIPT_NAME
CAPTURE_PATH = WX_DLH_PREFIX + "capture"
PING_PATH = WX_DLH_PREFIX + "ping"

#: Marks an already injected page, so a re-read of the same response stays idempotent.
MARKER = "data-wx-dlh"

#: Hosts whose HTML gets the hook script. The reference implementation only rewrites
#: `/web/pages/feed`; on Linux the page path is one of the M0 unknowns, so we take any
#: HTML from the Channels host and let the traffic log show what actually loaded.
DEFAULT_PAGE_HOSTS: tuple[str, ...] = ("channels.weixin.qq.com",)

#: Response headers dropped from an injected page: a CSP would otherwise decide whether
#: our script runs, and caching would hide the injection on the next load.
STRIPPED_HEADERS: tuple[str, ...] = (
    "content-security-policy",
    "content-security-policy-report-only",
)

#: WeChat's decrypt worker, the way in when the Channels page is a package inside the
#: client and no HTML passes the proxy (macOS WeChat 4.2.1, issue #46).
WORKER_HOST = "res.wx.qq.com"
WORKER_PATH_RE = re.compile(r"/decrypt-video-core/[^/]+/worker_release\.js\Z")
WORKER_HOOK_NAME = "worker-hook.js"

#: Dropped from the worker request: a 304 would leave nothing to rewrite.
CONDITIONAL_HEADERS: tuple[str, ...] = ("if-none-match", "if-modified-since")

#: Dropped from the rewritten worker, which is also marked `no-store`: a cached copy would
#: outlive the proxy.
VALIDATOR_HEADERS: tuple[str, ...] = ("etag", "last-modified", "expires")


def script_tag(script_path: str = SCRIPT_PATH) -> str:
    return f'<script {MARKER}="1" src="{script_path}"></script>'


def is_injected(html: str) -> bool:
    return MARKER in html


def inject_html(html: str, script_path: str = SCRIPT_PATH) -> str:
    """Put the hook script last in the document, before `</body>` when there is one."""
    if is_injected(html):
        return html
    tag = script_tag(script_path)
    lowered = html.lower()
    for anchor in ("</body>", "</html>"):
        at = lowered.rfind(anchor)
        if at != -1:
            return html[:at] + tag + html[at:]
    return html + tag


def host_matches(host: str, hosts: Sequence[str]) -> bool:
    """True for an exact host or any subdomain of one of `hosts`."""
    host = host.lower().rstrip(".")
    return any(host == h or host.endswith("." + h) for h in (x.lower() for x in hosts))


def is_html(content_type: str | None) -> bool:
    return bool(content_type) and "text/html" in content_type.lower()


def should_inject(
    *,
    host: str,
    content_type: str | None,
    status_code: int,
    page_hosts: Sequence[str] = DEFAULT_PAGE_HOSTS,
    any_host: bool = False,
) -> bool:
    if status_code != 200 or not is_html(content_type):
        return False
    return any_host or host_matches(host, page_hosts)


def is_decrypt_worker(host: str, path: str) -> bool:
    """WeChat's decrypt worker script, whatever its version."""
    return host.lower() == WORKER_HOST and bool(WORKER_PATH_RE.search(path.split("?", 1)[0]))


def _asset_candidates(name: str) -> Iterable[Path]:
    """`web/<name>` in a checkout; the copy hatch force-includes in a wheel."""
    here = Path(__file__).resolve()
    yield here.parents[1] / "web" / name
    yield here.parent / "_web" / name


def asset_source(name: str) -> Path:
    """Locate a file shipped from `web/`: the hook script, or a dashboard asset."""
    for candidate in _asset_candidates(name):
        if candidate.is_file():
            return candidate
    tried = ", ".join(str(c) for c in _asset_candidates(name))
    raise FileNotFoundError(f"{name} not found, looked in: {tried}")


def script_source() -> Path:
    return asset_source(SCRIPT_NAME)


def hook_script(
    *,
    capture_path: str = CAPTURE_PATH,
    version: str = "",
    include_snippet: bool = True,
) -> str:
    """Read `web/inject.js` and fill in what only the proxy knows."""
    template = script_source().read_text(encoding="utf-8")
    return (
        template.replace("__WX_DLH_CAPTURE_PATH__", capture_path)
        .replace("__WX_DLH_VERSION__", version)
        .replace('"__WX_DLH_INCLUDE_SNIPPET__"', "true" if include_snippet else "false")
    )


def worker_hook(*, capture_path: str = CAPTURE_PATH, version: str = "") -> str:
    """Read `web/worker-hook.js` and fill in what only the proxy knows."""
    template = asset_source(WORKER_HOOK_NAME).read_text(encoding="utf-8")
    return template.replace("__WX_DLH_CAPTURE_PATH__", capture_path).replace(
        "__WX_DLH_VERSION__", version
    )
