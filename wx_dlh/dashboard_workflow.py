"""Read-only workflow views and detached manual runs for the local dashboard."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import threading
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from wx_dlh import postprocess, workflow
from wx_dlh.config import _config_home

ID = re.compile("[a-f0-9]{32}")
STATES = ("pending", "running", "success", "failed", "skipped", "interrupted")
BUSY = ("pending", "running")
STALE = "文件或流水线已变更，请刷新后重新选择"
INVALID = (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, OverflowError)
SECRET = re.compile(
    r"authorization\s*:\s*bearer|\bsk-|(?:api_key|token|password|secret|decode_key)['\"]?\s*[:=]",
    re.I,
)


class Conflict(Exception):
    """Safe to show in the panel."""


class Unavailable(Exception):
    """The batch could not be handed off."""


def _check(root: Path, path: Path, *, directory=False, output=False) -> bool:
    """Check each component from a trusted root before use, including dangling links.

    Missing paths are normal before a first run. The owner controls these local roots.
    """
    current = root
    parts = path.relative_to(root).parts
    reason = (
        "linked output directory or irregular output"
        if output
        else "linked or irregular workflow record"
    )
    if ".." in parts:
        raise workflow.Damaged(f"{reason}: {str(path)!r}")
    try:
        for part in ("", *parts):
            current = current / part
            info = current.lstat()
            linked = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            if directory or current != path:
                valid = stat.S_ISDIR(info.st_mode)
            else:
                valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            if linked or not valid:
                raise workflow.Damaged(f"{reason}: {str(current)!r}")
    except FileNotFoundError:
        return False
    return True


def _text(root, path, limit):
    if not _check(root, path):
        raise FileNotFoundError
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit or b"\0" in raw:
        raise ValueError
    return raw.decode("utf-8")


def _json(root, path, limit=64 << 10):
    value = json.loads(_text(root, path, limit))
    if not isinstance(value, dict):
        raise ValueError
    return value


@dataclass(frozen=True)
class Video:
    path: Path
    size: int
    mtime_ns: int

    @property
    def key(self):
        return workflow._digest(str(self.path))

    def current(self, downloads):
        if self.path.parent != downloads or not _check(downloads, self.path):
            return False
        info = self.path.stat()
        return (
            workflow._video(self.path)
            and self.path.resolve() == self.path
            and (self.size, self.mtime_ns) == (info.st_size, info.st_mtime_ns)
        )

    def state(self, root):
        return root / "videos" / self.key / "state.json"

    def marker(self, root, name):
        return root / "panel" / (workflow._digest([self.key, name]) + ".json")


def _snapshot(root, video):
    """One atomic read. Keep a bad diagnostic or log pointer local to that step."""
    try:
        data = _json(root, video.state(root), 8 << 20)
        if (
            type(data["version"]) is not int
            or data["version"] != 1
            or data["video"] != str(video.path)
            or type(data["size"]) is not int
            or type(data["mtime_ns"]) is not int
            or not isinstance(data["pipelines"], dict)
        ):
            raise ValueError
        current = (data["size"], data["mtime_ns"]) == (video.size, video.mtime_ns)
        for name, record in data["pipelines"].items():
            if (
                not workflow.NAME.fullmatch(name)
                or record["status"] not in ("running", "success", "failed", "interrupted")
                or not isinstance(record["steps"], list)
                or not record["steps"]
                or not Path(record["output_dir"]).is_absolute()
                or type(record["manual_ns"]) is not int
                or not workflow._strings(record["title"], record["author"])
            ):
                raise ValueError
            seen = set()
            for step in record["steps"]:
                if (
                    not workflow.NAME.fullmatch(step["name"])
                    or step["name"] in seen
                    or step["status"] not in STATES
                    or not re.fullmatch("[a-f0-9]{64}", step["fingerprint"])
                    or (record["status"] == "success" and step["status"] != "success")
                    or (step["status"] == "success" and step["exit_code"] != 0)
                ):
                    raise ValueError
                seen.add(step["name"])
        return data["pipelines"], current
    except FileNotFoundError:
        return {}, False
    except INVALID:
        return None, False


def _diagnostic(value, allowed):
    if isinstance(value, str) and SECRET.search(value):
        return "[已遮住]"
    if value not in allowed:
        raise ValueError
    return value


def _reason(step):
    try:
        return _diagnostic(step.get("reason"), workflow.STEP_REASONS)
    except ValueError:
        return None


def _timestamp(value):
    if value is None:
        return None
    if isinstance(value, str) and SECRET.search(value):
        return "[已遮住]"
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", value
    ):
        raise ValueError
    datetime.fromisoformat(value)
    return value


def _log(root, video, step):
    try:
        filename = step["log"]
        if not re.fullmatch(r"logs/[0-9a-f]{32}/[0-9]+\.log", filename):
            return None
        raw = _json(root, video.state(root).parent / filename)
        code = raw["exit_code"]
        if type(code) is not int:
            code = _diagnostic(code, (None,))
        return dict(
            status=_diagnostic(raw["status"], STATES),
            started_at=_timestamp(raw["started_at"]),
            finished_at=_timestamp(raw["finished_at"]),
            reason=_diagnostic(raw["reason"], workflow.STEP_REASONS),
            exit_code=code,
        )
    except INVALID:
        return None


def _bundle(output, video, name, record):
    path = Path(record["output_dir"])
    run_id = path.parent.name
    expected = postprocess.bundle_dir(output / video.key / name / run_id, video.path)
    if not ID.fullmatch(run_id) or record["output_dir"] != str(expected):
        raise workflow.Damaged(f"invalid output directory: {str(path)!r}")
    _check(output, expected, directory=True, output=True)
    return expected


def _output_root(path):
    # Reject a linked root before normalizing relative components like ../processed.
    _check(path, path, directory=True, output=True)
    output = path.resolve()
    if re.search(r"[\ud800-\udfff]", str(output)):
        raise workflow.Damaged(f"output path must be UTF-8: {str(output)!r}")
    return output


def _results(output, video, name, record):
    try:
        output = _output_root(output)
        directory = _bundle(output, video, name, record)
        files = sorted(directory.iterdir(), key=lambda p: (p.name != "summary.md", p.name))
    except INVALID:
        return []
    results = []
    for path in files:
        if (
            path.name.startswith(".")
            or path.suffix.lower() not in (".md", ".txt", ".json")
            or re.fullmatch(r"(shots|text|text-[0-9a-f]{32})\.json", path.name, re.I)
        ):
            continue
        try:
            path.name.encode()
            text = _text(output, path, 256 << 10)
        except INVALID:
            continue
        results.append(dict(name=path.name, text=text))
    return results


def _marker(root, path):
    try:
        data = _json(root, path)
    except FileNotFoundError:
        return None
    if not ID.fullmatch(data["batch"]) or data["status"] not in (*BUSY, "failed", "blocked"):
        raise ValueError
    return data


def _status(marker):
    status = marker and marker["status"]
    if status in BUSY and not workflow._alive(marker.get("pid")):
        return "blocked"
    return status


def _manual(root, video, name):
    try:
        marker = _marker(root, video.marker(root, name))
    except INVALID:
        marker = {"status": "blocked"}
    return marker, _status(marker)


def _run_id(records, name):
    if records and name in records:
        record = records[name]
        return workflow._digest([record["manual_ns"], record.get("task")])
    return None


def _summary(name, snapshot, request):
    records, current = snapshot
    marker, manual = request
    if not records or name not in records:
        return dict(status="unavailable" if records is None else "new", steps=[], manual=manual)
    record = records[name]
    # A dead worker may have left its own newer, unfinished state behind.
    if (
        manual in ("failed", "blocked")
        and "run" in marker
        and _run_id(records, name) not in (marker["run"], marker.get("at_failure"))
        and not (marker["status"] == record["status"] == "running")
    ):
        manual = None
    if not current:
        return dict(status="new", steps=[], manual=manual)
    steps = [
        dict(
            name="[已遮住]" if SECRET.search(s["name"]) else s["name"],
            status=s["status"],
            reason=_reason(s),
        )
        for s in record["steps"]
    ]
    return dict(
        status=record["status"], steps=steps, manual=manual, revision=workflow._digest(record)
    )


def _definition(pipes):
    # Include order and the executables resolved during validation.
    return workflow._digest(list(pipes.items()))


class PanelWorkflows:
    """Only the current file listing can mint handles. Polls retain unchanged handles."""

    def __init__(self, settings):
        self.settings = settings
        self.lock = threading.Lock()
        self.definition = None
        self.videos = {}

    def _config(self):
        if not os.path.lexists(_config_home(os.environ) / "wx-dlh/workflows.toml"):
            return None, {}
        home = workflow._home()
        pipes = workflow._load(
            home, [self.settings.download_dir, self.settings.process_dir], optional=True
        )
        return home / "workflows", pipes

    def catalog(self, downloads):
        with self.lock:
            try:
                _, pipes = self._config()
            except INVALID:
                self.videos.clear()
                return dict(
                    downloads=downloads(), workflow_error="流水线配置不可用，请检查 workflows.toml"
                )
            if not pipes:
                self.videos.clear()
                return dict(downloads=downloads())
            fingerprint = _definition(pipes)
            previous = (
                {v: k for k, v in self.videos.items()} if fingerprint == self.definition else {}
            )
            videos = {}

            def identify(path, info):
                if (
                    path.suffix.lower() != ".mp4"
                    or path.stem in (".", "..")
                    or info.st_nlink != 1
                    or not stat.S_ISREG(info.st_mode)
                    or re.search(r"[\ud800-\udfff]", str(path))
                ):
                    return {}
                video = Video(path, info.st_size, info.st_mtime_ns)
                key = previous.get(video) or uuid4().hex
                videos[key] = video
                return {"video_id": key}

            rows = downloads(identify)
            self.videos = videos
            self.definition = fingerprint
            return dict(downloads=rows, pipelines=list(pipes))

    def _select(self, ids, name=None):
        if (
            not isinstance(ids, list)
            or not ids
            or any(not isinstance(i, str) or not ID.fullmatch(i) for i in ids)
            or (
                name is not None
                and (not isinstance(name, str) or not workflow.NAME.fullmatch(name))
            )
        ):
            raise ValueError
        try:
            root, pipes = self._config()
        except INVALID:
            self.videos.clear()
            raise Conflict(STALE) from None
        if not pipes or _definition(pipes) != self.definition:
            self.videos.clear()
            raise Conflict(STALE)
        if name is not None and name not in pipes:
            raise Conflict(STALE)
        try:
            selected = {i: self.videos[i] for i in ids}
            downloads = self.settings.download_dir.resolve()
            if not all(v.current(downloads) for v in selected.values()):
                raise Conflict(STALE)
            return root, pipes, selected
        except INVALID:
            raise Conflict(STALE) from None

    def progress(self, ids):
        if len(ids) > 50 or len(set(ids)) != len(ids):
            raise ValueError
        with self.lock:
            root, pipes, videos = self._select(ids)
        page = {}
        for key, video in videos.items():
            # A worker that finishes after the snapshot would look dead beside its old state.
            requests = {name: _manual(root, video, name) for name in pipes}
            snapshot = _snapshot(root, video)
            page[key] = {name: _summary(name, snapshot, requests[name]) for name in pipes}
        return page

    def detail(self, key, name):
        with self.lock:
            root, _, videos = self._select([key], name)
        video = videos[key]
        records, current = _snapshot(root, video)
        if not current or name not in records:
            return dict(logs=[], results=[])
        record = records[name]
        return dict(
            revision=workflow._digest(record),
            logs=[_log(root, video, step) for step in record["steps"]],
            results=_results(self.settings.process_dir.absolute(), video, name, record),
        )

    def submit(self, payload):
        if (
            payload.keys() != {"pipeline", "videos", "mode"}
            or payload["pipeline"] is None
            or payload["mode"] not in ("resume", "force")
        ):
            raise ValueError
        name = payload["pipeline"]
        with self.lock:
            root, _, selected = self._select(payload["videos"], name)
            try:
                _submit(
                    root,
                    self.settings,
                    list(selected.values()),
                    name,
                    payload["mode"],
                    self.definition,
                )
            except (*INVALID, subprocess.SubprocessError):
                raise Unavailable from None


def _submit(root, settings, videos, name, mode, definition):
    batch = uuid4().hex
    markers = []
    for video in videos:
        path = video.marker(root, name)
        old = _marker(root, path)
        if _status(old) in BUSY:
            raise Conflict("所选视频已有等待或运行中的任务")
        markers.append((video, path, old))
    context = dict(
        batch=batch,
        download=str(settings.download_dir.resolve()),
        output=str(settings.process_dir.absolute()),
        definition=definition,
        name=name,
        mode=mode,
        videos=[[str(v.path), v.size, v.mtime_ns] for v in videos],
    )
    root.mkdir(mode=0o700, exist_ok=True)
    touched = []
    try:
        group = (
            {"creationflags": subprocess.DETACHED_PROCESS}
            if sys.platform == "win32"
            else {"start_new_session": True}
        )
        worker = subprocess.Popen(
            [sys.executable, "-m", "wx_dlh.dashboard_workflow"],
            cwd=workflow.PROGRAM_DIR,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **group,
        )
        with worker.stdin as stream:
            threading.Thread(target=worker.wait, daemon=True).start()
            for video, path, old in markers:
                records, _ = _snapshot(root, video)
                marker = dict(batch=batch, status="pending", pid=worker.pid)
                # Reserve null for a known absence of prior runs of this pipeline.
                if records is not None:
                    marker["run"] = _run_id(records, name)
                touched.append((path, old))
                workflow._write(path, marker)
            # EOF releases the worker only after every reservation is visible.
            stream.write(json.dumps(context).encode())
    except Exception:
        for path, old in touched:
            with suppress(*INVALID):
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    workflow._write(path, old)
        raise


def _guard_state(root, path):
    """The runner can write a recovered step's log before planning another run."""
    if not _check(root, path):
        return {}
    records = workflow._state(path)["pipelines"]
    for record in records.values():
        for step in record["steps"]:
            _check(root, path.parent / step["log"])
    return records


def _guard_lock(root):
    _check(root, root / "runner.lock")
    _check(root, root / "queue", directory=True)
    _check(root, root / "batches/blocked.log")
    try:
        key = _json(root, root / "active.json").get("id")
    except FileNotFoundError:
        return
    except (ValueError, RecursionError):
        key = None
    if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
        raise workflow.Damaged(f"damaged {str(root / 'active.json')!r}")
    _guard_state(root, root / "videos" / key / "state.json")


def _blocked(root, reasons, videos, exc):
    reason = workflow._storage_error(None, exc) if isinstance(exc, OSError) else str(exc)
    for video in videos:
        reasons.setdefault(video, f"{str(video.path)!r}: {reason}")
    with suppress(*INVALID):
        log = root / "batches/blocked.log"
        _check(root, log)
        workflow._write(log, dict(reason="\n".join(reasons.values())))


def _execute(root, video, context, marker):
    name = context["name"]
    output = _output_root(Path(context["output"]))
    downloads = Path(context["download"])
    try:
        pipes = workflow._load(workflow._home(), [downloads, output])
        if _definition(pipes) != context["definition"] or not video.current(downloads):
            return "failed"
        job = workflow._input(video.path, output)
        if (job["size"], job["mtime_ns"]) != (video.size, video.mtime_ns):
            return "failed"
    except (FileNotFoundError, ValueError, workflow.Damaged):
        return "failed"

    records = _guard_state(root, video.state(root))
    _check(root, video.state(root).parent / "logs", directory=True)
    base = output / video.key / name
    _check(output, base, directory=True, output=True)
    force = context["mode"] == "force"
    if not force and name in records and Path(records[name]["output_dir"]).parent.parent == base:
        previous = _bundle(output, video, name, records[name])
        for filename in ("shots.json", "text.txt", "text.json", "summary.md"):
            _check(output, previous / filename, output=True)
    workflow._write(video.marker(root, name), dict(marker, status="running"))
    workflow._run(root, job, name, pipes[name]["steps"], force=force)
    return None  # The runner's state is now authoritative, including ordinary step failures.


def _run_batch(context):
    root = workflow._home() / "workflows"
    batch = context["batch"]
    videos = [Video(Path(path), size, mtime) for path, size, mtime in context["videos"]]
    pending = {v.marker(root, context["name"]): v for v in videos}
    reasons = {}

    def unsuccessful(path, video, marker, status):
        records, _ = _snapshot(root, video)
        run = _run_id(records, context["name"])
        marker.pop("pid", None)
        workflow._write(path, dict(marker, status=status, at_failure=run))

    try:
        _guard_lock(root)
        with workflow._lock(root):
            for path, video in list(pending.items()):
                marker = _marker(root, path)
                if not marker or marker["batch"] != batch or marker["status"] != "pending":
                    raise workflow.StateError(f"missing or changed panel request: {str(path)!r}")
                try:
                    failure = _execute(root, video, context, marker)
                except workflow.Damaged as exc:
                    _blocked(root, reasons, [video], exc)
                    failure = "blocked"
                if failure:
                    unsuccessful(path, video, marker, failure)
                else:
                    path.unlink()
                del pending[path]
    except (OSError, workflow.StateError) as exc:
        _blocked(root, reasons, pending.values(), exc)
    finally:
        # Never replay an uncertain attempt. Leave runner evidence in place.
        for path, video in pending.items():
            with suppress(*INVALID):
                marker = _marker(root, path)
                if marker and marker["batch"] == batch and marker["status"] in BUSY:
                    unsuccessful(path, video, marker, "blocked")


if __name__ == "__main__":
    _run_batch(json.load(sys.stdin.buffer))
