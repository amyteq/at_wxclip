"""Serial post-processing of local videos. The owner file alone defines executable steps."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from wx_dlh import ds8t, frames, obsidian, postprocess, summary_cli, transcribe
from wx_dlh.config import Settings, _config_home
from wx_dlh.decrypt import looks_like_mp4

PROGRAM_DIR = Path(__file__).resolve().parents[1]
NAME = re.compile(r"[A-Za-z0-9_-]+")
TICKET = re.compile(r"[0-9]{20}-[0-9a-f]{32}")
PLACEHOLDER = re.compile(r"\{(video|out)\}")
SHELLS = {
    "sh",
    "bash",
    "dash",
    "ash",
    "zsh",
    "fish",
    "csh",
    "tcsh",
    "ksh",
    "cmd",
    "powershell",
    "powershell_ise",
    "pwsh",
    "env",
    "busybox",
    "command.com",
}
ARCHIVES = {"obsidian": obsidian, "ds8t": ds8t}
BUILTINS = ("shots", "extract", "summarize", *ARCHIVES, "transcribe")
START_ERRORS = (OSError, ValueError, summary_cli.SummarizeError, subprocess.SubprocessError)
FAILURES = ("nonzero exit", "missing artifacts", "timeout", "cannot start or isolate step")
STEP_REASONS = (
    *FAILURES,
    *obsidian.REASONS.values(),
    *ds8t.REASONS.values(),
    None,
    "cleanup unconfirmed",
    "previous step failed",
    "runner exited",
)


class ConfigError(ValueError):
    """Only public diagnostics, never raw TOML, argv or subprocess output."""


class StateError(RuntimeError):
    """A saved attempt cannot safely be replaced or repeated."""


class Damaged(StateError):
    """An unusable input or record, distinct from storage and process failures."""


def _home() -> Path:
    base = _config_home(os.environ)
    if not base.is_absolute():
        raise ConfigError("XDG_CONFIG_HOME must be absolute")
    home = base / "wx-dlh"
    if base.is_symlink() or home.is_symlink():
        raise ConfigError("linked configuration directory")
    return home


def _program(value: str) -> str:
    # Resolve relative paths against the application, never the caller's directory.
    path = Path(value)
    if not path.is_absolute() and path.name != value:
        path = PROGRAM_DIR / path
    search = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
    found = shutil.which(str(path), path=search)
    for candidate in (value, found, str(Path(found).resolve()) if found else None):
        if candidate:
            name = PureWindowsPath(candidate).name.rstrip(" .").lower()
            if name.endswith((".bat", ".cmd")) or name.removesuffix(".exe") in SHELLS:
                raise ConfigError("unsupported executable")
    # Do not fall back to an implicit PATH search for a missing executable.
    return found if found and os.path.isabs(found) else ""


def _strings(*values):
    return all(isinstance(value, str) and "\0" not in value for value in values)


def _validate_run(argv, where) -> str:
    error = ConfigError(f"{where}.run")
    if not isinstance(argv, list) or not argv:
        raise error
    for i, item in enumerate(argv):
        if not _strings(item):
            raise error
        literal = PLACEHOLDER.sub("", item) if i else item
        if "{" in literal or "}" in literal:
            raise error
    if not argv[0].strip():
        raise error
    try:
        return _program(argv[0])
    except ConfigError:
        raise error from None


def _validate(data: dict) -> dict:
    pipes = data.get("pipelines")
    if data.keys() - {"pipelines"}:
        raise ConfigError("unknown top-level field")
    if not isinstance(pipes, dict) or not pipes:
        raise ConfigError("expected nonempty pipelines table")
    for i, (name, pipe) in enumerate(pipes.items(), 1):
        field = f"pipelines[{i}]"
        if not NAME.fullmatch(name) or not isinstance(pipe, dict) or pipe.keys() - {"on", "steps"}:
            raise ConfigError(field)
        if pipe.setdefault("on", []) not in ([], ["download"]):
            raise ConfigError(f"{field}.on")
        steps = pipe.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ConfigError(f"{field}.steps")
        names = set()
        for j, step in enumerate(steps, 1):
            where = f"{field}.steps[{j}]"
            allowed = {"name", "uses", "run", "timeout", "continue_on_error"}
            if not isinstance(step, dict) or step.keys() - allowed:
                raise ConfigError(where)
            label = step.get("name")
            if not isinstance(label, str) or not NAME.fullmatch(label) or label in names:
                raise ConfigError(f"{where}.name")
            names.add(label)
            if ("uses" in step) == ("run" in step):
                raise ConfigError(f"{where}: choose uses or run")
            if "uses" in step and step["uses"] not in BUILTINS:
                raise ConfigError(f"{where}.uses")
            if "run" in step:
                # Bind PATH resolution to the definition we fingerprint and execute.
                step["executable"] = _validate_run(step["run"], where)
            seconds = step.setdefault("timeout", 600)
            if type(seconds) is not int or not 1 <= seconds <= 86400:
                raise ConfigError(f"{where}.timeout")
            if type(step.setdefault("continue_on_error", False)) is not bool:
                raise ConfigError(f"{where}.continue_on_error")
    return pipes


def _load(home: Path, media: list[Path], *, optional=False) -> dict:
    path = home / "workflows.toml"
    try:
        if path.is_symlink():
            raise ConfigError("linked file")
        info = path.stat()
        if not path.is_file() or info.st_nlink != 1:
            raise ConfigError("expected an unlinked regular file")
        if any(home.resolve().is_relative_to(folder.resolve()) for folder in media):
            raise ConfigError("configuration in a media directory")
        with _at_path(path), path.open("rb") as stream:
            return _validate(tomllib.load(stream))
    except FileNotFoundError:
        if optional:
            return {}
        raise ConfigError("missing file") from None
    except tomllib.TOMLDecodeError as exc:
        location = re.search(r"line \d+, column \d+", str(exc))
        raise ConfigError(location[0] if location else "pipelines: invalid TOML") from None
    except ConfigError:
        raise
    except (ValueError, RecursionError):
        raise ConfigError("cannot read pipelines") from None


def _video(path: Path) -> bool:
    return (
        path.suffix.lower() == ".mp4"
        and path.stem not in (".", "..")
        and not path.is_symlink()
        and path.is_file()
    )


def _targets(paths: list[Path]) -> list[Path]:
    result = {}
    for path in paths:
        if path.is_symlink():
            raise ConfigError("linked target")
        candidates = sorted(path.iterdir()) if path.is_dir() else [path]
        videos = [p.resolve() for p in candidates if _video(p)]
        if not videos:
            raise ConfigError("expected an MP4 file or directory containing MP4 files")
        result.update(dict.fromkeys(videos))
    return list(result)


def _archive_settings(steps):
    """Resolve only selected destinations, in the process that will run the steps."""
    targets = {}
    for step in steps:
        uses = step.get("uses")
        if uses in ARCHIVES and uses not in targets:
            try:
                targets[uses] = ARCHIVES[uses].settings()
            except ValueError as exc:
                raise ConfigError(str(exc)) from None
    return targets


def command(args) -> int:
    root = None
    try:
        home = _home()
        videos = _targets(args.targets)
        settings = args.settings
        for path in (settings.process_dir.resolve(), *videos):
            if re.search(r"[\ud800-\udfff]", str(path)):
                raise ConfigError(f"path must be UTF-8: {str(path)!a}")
        if any(p.parent == home.resolve() for p in videos):
            raise ConfigError("configuration next to input")
        pipes = _load(home, [settings.download_dir, settings.process_dir])
        if args.name not in pipes:
            raise ConfigError("unknown pipeline")
        steps = pipes[args.name]["steps"]
        targets = _archive_settings(steps)
        root = home / "workflows"
        counts = _counts()
        with nullcontext() if args.dry_run else _lock(root):
            for video in videos:
                try:
                    job = _input(video, settings.process_dir)
                    job["archives"] = targets
                    status, reason = _run(
                        root, job, args.name, steps, preview=args.dry_run, force=args.force
                    )
                except Damaged as exc:
                    status, reason = "failed", str(exc)
                if status == "failed":
                    print(f"{str(video)!r}: {reason}", file=sys.stderr)
                counts[status] += 1
        if not args.dry_run:
            print(_summary(counts))
        return int(bool(counts["failed"]))
    except StateError as exc:
        print(f"workflow: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"workflow: {_storage_error(None if args.dry_run else root, exc)}", file=sys.stderr)
    except (ConfigError, RuntimeError) as exc:
        reason = str(exc) if isinstance(exc, ConfigError) else "cannot access input or storage"
        print(f"workflow: workflows.toml or target: {reason}", file=sys.stderr)
    return 2


def _counts():
    return dict(success=0, failed=0, skipped=0)


def _summary(counts):
    return " ".join(f"{name}={n}" for name, n in counts.items())


def _input(video: Path, output: Path, title="", author="") -> dict:
    try:
        stat = video.stat()
    except FileNotFoundError:
        raise Damaged("video missing") from None
    version = dict(video=str(video), size=stat.st_size, mtime_ns=stat.st_mtime_ns)
    return dict(version, output=str(output.resolve()), title=title, author=author)


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
            f.close()
            os.replace(tmp, path)
        except OSError as exc:
            exc.filename = str(path)
            raise
        finally:
            tmp.unlink(missing_ok=True)


@contextmanager
def _at_path(path):
    """Some stream and descriptor operations report only an errno."""
    try:
        yield
    except OSError as exc:
        if not (exc.filename2 or exc.filename):
            exc.filename = str(path)
        raise


def _storage_error(root, exc):
    kind = os.strerror(exc.errno) if exc.errno else type(exc).__name__
    message = f"{str(path)!r}: {kind}" if (path := exc.filename2 or exc.filename) else kind
    if root and path and not isinstance(exc, BrokenPipeError):
        with suppress(OSError):
            _write(root / "batches/blocked.log", dict(reason=message))
    return message


def _read(path: Path) -> dict:
    try:
        with _at_path(path):
            data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        # JSON escapes can decode to lone surrogates that cannot be written back.
        json.dumps(data, ensure_ascii=False).encode()
        return data
    except (ValueError, RecursionError):
        raise Damaged(f"invalid {str(path)!r}; original preserved") from None


def _acquire(stack, path, *, blocking=True):
    with _at_path(path):
        stream = path.open("a+b")
        stack.callback(_at_path(path)(stream.close))
        if sys.platform == "win32":
            import msvcrt

            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno != errno.EACCES:
                        raise
                    if not blocking:
                        return False
                    time.sleep(0.1)
        else:
            import fcntl

            mode = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
            try:
                fcntl.flock(stream.fileno(), mode)
            except OSError as exc:
                if not blocking and exc.errno == errno.EWOULDBLOCK:
                    return False
                raise
    return True


@contextmanager
def _lock(root: Path, *, automatic=False):
    if root.is_symlink():
        raise StateError("linked workflow storage")
    root.mkdir(mode=0o700, exist_ok=True)
    with ExitStack() as runner:
        # Every losing candidate has already published its ticket. Release the
        # waiter before scanning so a save after the last scan can wake a successor.
        with ExitStack() as waiter:
            if automatic and not _acquire(waiter, root / "waiter.lock", blocking=False):
                yield False
                return
            _acquire(runner, root / "runner.lock")
        # A different video may have been executing when the previous runner died.
        active = root / "active.json"
        if active.exists():
            key = _read(active).get("id")
            if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
                raise Damaged(f"invalid {str(active)!r}")
            path = root / "videos" / key / "state.json"
            if not path.exists():
                raise Damaged(f"{str(active)!r} points to missing {str(path)!r}")
            _recover(path, _state(path), check=True)
            active.unlink()
        yield True


def _state(path):
    try:
        data = _read(path)
        if (
            type(data["version"]) is not int
            or data["version"] != 1
            or not Path(data["video"]).is_absolute()
            or _digest(data["video"]) != path.parent.name
            or type(data["size"]) is not int
            or type(data["mtime_ns"]) is not int
            or not isinstance(data["pipelines"], dict)
        ):
            raise ValueError
        for name, record in data["pipelines"].items():
            if (
                not NAME.fullmatch(name)
                or not Path(record["output_dir"]).is_absolute()
                or type(record["manual_ns"]) is not int
                or not _strings(record["title"], record["author"])
                or not obsidian.valid_metadata(record)
                or record["status"] not in ("running", "success", "failed", "interrupted")
                or not isinstance(record["steps"], list)
                or not record["steps"]
            ):
                raise ValueError
            seen = set()
            for step in record["steps"]:
                if (
                    not NAME.fullmatch(step["name"])
                    or step["name"] in seen
                    or step["status"]
                    not in ("pending", "running", "failed", "success", "skipped", "interrupted")
                    or not re.fullmatch("[0-9a-f]{64}", step["fingerprint"])
                    or not re.fullmatch(r"logs/[0-9a-f]{32}/\d+\.log", step["log"])
                    or not {"started_at", "finished_at", "reason", "exit_code"} <= step.keys()
                    or step["reason"] not in STEP_REASONS
                    or (step["status"] == "success" and step["exit_code"] != 0)
                    or (record["status"] == "success" and step["status"] != "success")
                ):
                    raise ValueError
                seen.add(step["name"])
    except (Damaged, ValueError, TypeError, KeyError, AttributeError):
        raise Damaged(
            f"invalid {str(path)!r}. Verify the step and its children have stopped. Delete "
            "workflows/active.json if it points here. Move state.json aside before retrying "
            "manually. All steps run again and may cost money. Title and author are empty."
        ) from None
    return data


def _alive(pid: int) -> bool:
    if type(pid) is not int or pid <= 0:
        return True
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.restype = wintypes.HANDLE
        handle = api.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER
        try:
            return api.WaitForSingleObject(wintypes.HANDLE(handle), 0) != 0
        finally:
            api.CloseHandle(wintypes.HANDLE(handle))
    try:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return True


def _log(folder, step):
    _write(
        folder / step["log"],
        {k: step[k] for k in ("started_at", "finished_at", "status", "reason", "exit_code")},
    )


def _blocked(path, state, step):
    pid = step.get("pid")
    reason = "cleanup unconfirmed" if step["reason"] else "step may still be active"
    message = (
        f"{state['video']!r} ({str(path)!r}): {reason}, "
        f"PID {pid if type(pid) is int else 'not recorded'}."
        " Verify the process has ended, then delete workflows/active.json and retry"
    )
    _write(path.parents[2] / "batches/blocked.log", dict(reason=message))
    return StateError(message)


def _recover(path, state, *, check=False):
    for record in state["pipelines"].values():
        for step in record["steps"]:
            if step["status"] != "running":
                continue
            if check and (step["reason"] == "cleanup unconfirmed" or _alive(step.get("pid"))):
                raise _blocked(path, state, step)
            step.update(status="interrupted", finished_at=_now(), reason="runner exited")
            record["status"] = "interrupted"
            _log(path.parent, step)
            _write(path, state)


def _complete(directory: Path, uses: str | None, job) -> bool:
    if uses == "transcribe":
        return transcribe.current(directory, Path(job["video"]), job["speech_env"]) is not None
    if uses == "obsidian":
        return obsidian.current(job, directory)
    if not uses or uses == "ds8t":
        return True
    try:
        shots = frames.read_manifest(directory / "shots.json").shots
        if not shots or not all(shot.path.is_file() for shot in shots):
            return False
        text = ("text.json", "text.txt")
        if uses != "shots" and not all((directory / f).is_file() for f in text):
            return False
        return uses != "summarize" or (directory / "summary.md").is_file()
    except (ValueError, AttributeError, TypeError, frames.MediaError) as exc:
        if isinstance(exc.__cause__, OSError) and not isinstance(exc.__cause__, FileNotFoundError):
            with _at_path(directory / "shots.json"):
                raise exc.__cause__ from None
        return False


def _step_digest(prefix, step, job, directory):
    inputs = [job["title"], job["author"]] if "run" in step else []
    uses = step.get("uses")
    if uses in ARCHIVES:
        inputs.append(job["archives"][uses])
    if uses == "obsidian":
        inputs.append(obsidian.metadata(job))
    if uses == "transcribe":
        # Let the step report an unreadable video without stopping the batch.
        with suppress(OSError):
            inputs.append(transcribe.fingerprint(Path(job["video"]), job["speech_env"]))
    if uses == "summarize":
        data = transcribe.current(directory, Path(job["video"]), job["speech_env"])
        if data:
            inputs.append(_digest(data))
    return _digest([prefix, step, inputs])


def _plan(job, name, steps, previous, directory, run_id, resume, *, completed=0, preview=False):
    """Hash the ordered prefix, excluding the random output round and log paths."""
    prefix = _digest([name, job["video"], job["size"], job["mtime_ns"], job["output"]])
    records = []
    reusable = True
    pending_speech = False
    for i, step in enumerate(steps):
        old = previous[i] if i < len(previous) else {}
        # On the same ticket keep completed attempts, including failures, across PATH changes.
        if i < completed or (resume and old["status"] != "pending"):
            records.append(old)
            prefix = old["fingerprint"]
            continue
        uses = step.get("uses")
        prefix = _step_digest(prefix, step, job, directory)
        # Preview must show a possible paid call even if the last transcription failed.
        if old.get("fingerprint") != prefix or (pending_speech and uses == "summarize"):
            reusable = False
        if reusable and old["status"] == "success":
            refresh_note = uses == "obsidian" and any(r["status"] == "pending" for r in records)
            if not refresh_note and _complete(directory, uses, job):
                records.append(old)
                continue
            reusable = uses == "obsidian"
        if preview and uses == "transcribe":
            pending_speech = True
        records.append(
            dict(
                name=step["name"],
                status="pending",
                started_at=None,
                finished_at=None,
                fingerprint=prefix,
                log=f"logs/{run_id}/{i}.log",
                reason=None,
                exit_code=None,
            )
        )
    return records


def _invoke(job, step, directory, started, run_step):
    video = job["video"]
    env = os.environ.copy()
    if "uses" in step:
        argv = [sys.executable, "-m", "wx_dlh", step["uses"], video, "--out", str(directory.parent)]
        if step["uses"] in ("transcribe", "summarize"):
            env.update(job["speech_env"])
        if step["uses"] == "obsidian":
            env.update({"WX_DLH_" + k.upper(): v for k, v in obsidian.metadata(job).items()})
    else:
        args = step["run"][1:]
        executable = step["executable"]
        if not executable:
            raise FileNotFoundError
        values = {"video": video, "out": str(directory)}
        argv = [executable, *(PLACEHOLDER.sub(lambda m: values[m[1]], arg) for arg in args)]
        env.update(WX_DLH_TITLE=job["title"], WX_DLH_AUTHOR=job["author"])
    return run_step(argv, PROGRAM_DIR, env, step["timeout"], started)


def _attempt(root, path, state, job, step, record, run_step):
    directory = Path(job["directory"])
    directory.mkdir(parents=True, exist_ok=True)
    # ensure_text reuses text.json even if its text.txt companion has been lost.
    if step.get("uses") in ("extract", "summarize") and not (directory / "text.txt").is_file():
        detail = directory / "text.json"
        if detail.is_file():
            detail.rename(directory / f"text-{uuid4().hex}.json")
    active = root / "active.json"
    _write(active, {"id": path.parent.name})
    record.update(status="running", started_at=_now())
    _log(path.parent, record)
    _write(path, state)

    def started(pid):
        record["pid"] = pid
        _write(path, state)

    code = None
    try:
        code = _invoke(job, step, directory, started, run_step)
        reason = "nonzero exit" if code else None
        uses = step.get("uses")
        if reason and uses in ARCHIVES:
            reason = ARCHIVES[uses].REASONS.get(code, reason)
        if not reason and not _complete(directory, uses, job):
            reason = "missing artifacts"
    except subprocess.TimeoutExpired:
        reason = "timeout"
    except summary_cli.CleanupError:
        record.update(reason="cleanup unconfirmed")
        _log(path.parent, record)
        _write(path, state)
        raise _blocked(path, state, record) from None
    except (SystemExit, *START_ERRORS) as exc:
        if isinstance(exc, SystemExit) or "pid" in record:
            _recover(path, state)
            active.unlink()
            raise
        reason = "cannot start or isolate step"
    record.update(
        status="failed" if reason else "success", reason=reason, exit_code=code, finished_at=_now()
    )
    _log(path.parent, record)
    _write(path, state)
    active.unlink()


def _failure(records):
    return ", ".join(
        f"{step['name']}: {step['reason']}"
        for step in records
        if step["status"] in ("failed", "interrupted")
    )


def _run(root, job, name, steps, *, preview=False, force=False, task=None, config_error=None):
    job["speech_env"] = transcribe.workflow_env()
    if "archives" not in job:
        try:
            job["archives"] = _archive_settings(steps)
        except ConfigError as exc:
            raise Damaged(f"configuration error: {exc}") from None
    key = _digest(job["video"])
    path = root / "videos" / key / "state.json"
    version = {k: job[k] for k in ("video", "size", "mtime_ns")}
    state = _state(path) if path.exists() else {}
    if state and not preview and not config_error:
        _recover(path, state)
    if not version.items() <= state.items():
        state = dict(version=1, **version, pipelines={})
    previous = state["pipelines"].get(name, {})
    if config_error and previous:
        return "failed", config_error
    manual_ns = previous.get("manual_ns", 0) if task else time.time_ns()
    if not task and not preview and (latest := _next(root, newest=True)):
        manual_ns = max(manual_ns, int(latest.name[:20]))
    if task and previous:
        if int(task[:20]) <= manual_ns:
            return "skipped", "already run by hand"
        if previous.get("task") == task and previous["status"] == "success":
            return "success", "already completed"
        reason = _failure(previous["steps"])
        if reason and (previous.get("task") != task or previous["status"] != "running"):
            return "failed", reason
    elif previous:
        job.update(title=previous["title"], author=previous["author"])
        if "obsidian" in job["archives"]:
            job.update(
                source=previous.get("source", "local"), card_date=previous.get("card_date", "")
            )
    run_id = uuid4().hex
    base = Path(job["output"]) / key / name
    video = Path(job["video"])
    directory = postprocess.bundle_dir(base / run_id, video)
    if previous and not force:
        old = Path(previous["output_dir"])
        if old.parent.parent == base and old.name == video.stem:
            directory = old
        else:
            previous = {}
    old_steps = [] if force else previous.get("steps", [])
    resume = task and previous.get("task") == task
    if resume and [r["name"] for r in old_steps] != [s["name"] for s in steps]:
        raise Damaged(f"invalid steps in {path}")
    records = _plan(job, name, steps, old_steps, directory, run_id, resume, preview=preview)
    pending = [r["name"] for r in records if r["status"] == "pending"]
    if preview:
        print(f"{video}: {' '.join(pending) or 'skipped'}")
        return "skipped", ""

    def reuse_reason():
        for step, record in zip(steps, records, strict=True):
            if step.get("uses") == "ds8t" and record in old_steps and record["status"] == "success":
                if not task:
                    print(f"{video}: ds8t reused")
                return "ds8t reused"
        return ""

    if not pending and old_steps == records and previous["status"] == "success":
        if not task:
            previous["manual_ns"] = manual_ns
            _write(path, state)
        return "skipped", reuse_reason() or "already completed"
    status = "failed" if config_error else "running"
    pipe = dict(output_dir=str(directory), status=status, steps=records, task=task)
    pipe.update(title=job["title"], author=job["author"], manual_ns=manual_ns)
    if "obsidian" in job["archives"]:
        pipe.update(source=job.get("source", "local"), card_date=job.get("card_date", ""))
    state["pipelines"][name] = pipe
    _write(path, state)
    if config_error:
        return "failed", config_error
    stop = False
    for i, step in enumerate(steps):
        # A retry may have produced the first transcript or failed again without
        # changing anything. Finalize the summary and its suffix from the actual pair.
        if i and step.get("uses") == "summarize" and not stop:
            records[:] = _plan(job, name, steps, records, directory, run_id, resume, completed=i)
        record = records[i]
        if record["status"] == "failed":
            stop = not step["continue_on_error"]
            continue
        if record["status"] != "pending":
            continue
        if stop:
            record.update(status="skipped", reason="previous step failed")
            _log(path.parent, record)
            continue
        with summary_cli._exit_signals(step=True) as run_step:
            _attempt(root, path, state, dict(job, directory=str(directory)), step, record, run_step)
        stop = record["status"] == "failed" and not step["continue_on_error"]
    reason = _failure(records)
    pipe["status"] = "failed" if reason else "success"
    _write(path, state)
    reused = reuse_reason()
    return pipe["status"], reason or reused


def _definition(pipe):
    return _digest([{k: v for k, v in step.items() if k != "executable"} for step in pipe["steps"]])


def notify_saved(
    path, title="", author="", *, settings=None, download_dir=None, source="capture", card_date=""
):
    """Best effort only. No subprocess failure may turn a save into a download retry."""
    try:
        if not os.path.lexists(_config_home(os.environ) / "wx-dlh/workflows.toml"):
            return
        home = _home()
        settings = settings or Settings.from_env(dotenv=Path(".env"))
        video = Path(path)
        if video.parent.resolve() == home.resolve():
            raise ConfigError("configuration next to video")
        pipes = _load(
            home, [download_dir or settings.download_dir, settings.process_dir], optional=True
        )
        selected = {name: _definition(pipe) for name, pipe in pipes.items() if pipe["on"]}
        if not selected or not _video(video):
            return
        steps = [step for name in selected for step in pipes[name]["steps"]]
        notes = any(step.get("uses") == "obsidian" for step in steps)
        if not notes and not any("run" in step for step in steps):
            title = author = ""
        if not _strings(title, author):
            raise ConfigError("invalid metadata")
        with video.open("rb") as stream:
            if not looks_like_mp4(stream.read(8)):
                return
        job = _input(video.resolve(), settings.process_dir, title, author)
        if notes:
            job.update(source=source, card_date=card_date)
            if not obsidian.valid_metadata(job):
                raise ConfigError("invalid metadata")
        job["pipelines"] = selected
        _enqueue(home / "workflows", job)
    except Exception:
        stream = sys.stderr
        if stream is None:
            return
        message = "workflow: handoff failed; check workflows.toml and run manually\n"
        with suppress(Exception):
            try:
                fd = stream.fileno()
            except (AttributeError, OSError):
                stream.write(message)
            else:
                # A buffered write to a broken pipe can fail again at interpreter exit (120).
                os.write(fd, message.encode("ascii"))


def _enqueue(root, job):
    if root.is_symlink() or (root / "queue").is_symlink():
        raise StateError("linked queue")
    root.mkdir(mode=0o700, exist_ok=True)
    _write(root / "queue" / f"{time.time_ns():020d}-{uuid4().hex}.json", job)
    _wake()


def _wake():
    group = (
        {"creationflags": subprocess.DETACHED_PROCESS}
        if sys.platform == "win32"
        else {"start_new_session": True}
    )
    subprocess.Popen(
        [sys.executable, "-m", "wx_dlh.workflow"],
        cwd=PROGRAM_DIR,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **group,
    )


def _next(root, *, newest=False):
    folder = root / "queue"
    with _at_path(folder):
        paths = folder.iterdir() if folder.exists() else ()
        files = (p for p in paths if p.suffix == ".json" and p.is_file())
        if newest:
            return max((p for p in files if TICKET.fullmatch(p.stem)), default=None)
        return min(files, default=None)


def _ticket(path):
    job = _read(path)
    try:
        if (
            not TICKET.fullmatch(path.stem)
            or not _strings(job["video"], job["output"], job["title"], job["author"])
            or not obsidian.valid_metadata(job)
            or not all(Path(job[k]).is_absolute() for k in ("video", "output"))
            or type(job["size"]) is not int
            or type(job["mtime_ns"]) is not int
            or not job["pipelines"]
            or not all(
                NAME.fullmatch(n) and re.fullmatch("[0-9a-f]{64}", f)
                for n, f in job["pipelines"].items()
            )
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Damaged(f"invalid ticket {path.name}") from None
    return job


def _queue_config(home, media):
    try:
        return _load(home, media, optional=True)
    except ConfigError as exc:
        reason = f"{str(home / 'workflows.toml')!r}: configuration damaged: {exc}"
        _write(home / "workflows/batches/blocked.log", dict(reason=reason))
        raise StateError(reason) from None


def _dispatch(home, path, job):
    """A queue file carries input data, never executable definitions."""
    video = Path(job["video"])
    output = Path(job["output"])
    current = _input(video, output, job["title"], job["author"])
    if not _video(video) or video.resolve() != video or not current.items() <= job.items():
        return "failed", "video replaced"
    if video.parent == home.resolve():
        return "failed", "configuration next to video"
    pipes = _queue_config(home, [output])
    if not pipes:
        return "failed", "configuration missing"
    statuses, reasons = set(), []
    for name, fingerprint in job["pipelines"].items():
        pipe = pipes.get(name)
        if not pipe or not pipe["on"]:
            status, reason = "failed", "automatic run switched off"
        elif _definition(pipe) != fingerprint:
            status, reason = "failed", "steps changed"
        else:
            steps = pipe["steps"]
            error = None
            try:
                targets = _archive_settings(steps)
            except ConfigError as exc:
                error = f"configuration error: {exc}"
                targets = {s["uses"]: None for s in steps if s.get("uses") in ARCHIVES}
            inputs = dict(current, archives=targets)
            needs_text = "obsidian" in targets or any("run" in step for step in steps)
            if "obsidian" in targets:
                inputs.update(source=job.get("source", "local"), card_date=job.get("card_date", ""))
            elif targets and not needs_text:
                inputs.update(title="", author="")
            if error and not needs_text:
                status, reason = "failed", error
            else:
                status, reason = _run(
                    home / "workflows", inputs, name, steps, task=path.stem, config_error=error
                )
        statuses.add(status)
        if reason:
            reasons.append(f"{name}: {reason}")
    status = next(s for s in ("failed", "success", "skipped") if s in statuses)
    return status, "; ".join(reasons)


def drain() -> int:
    home = _home()
    root = home / "workflows"
    if not root.is_dir():
        return 0
    try:
        with _lock(root, automatic=True) as acquired:
            if not acquired:
                return 0
            while (path := _next(root)) is not None:
                # Even a completed or malformed ticket must stay put until repair.
                _queue_config(home, [])
                receipt = root / "batches" / (path.stem + ".log")
                report = _counts()
                if receipt.exists():
                    with suppress(Damaged):
                        report = _read(receipt)
                else:
                    try:
                        job = _ticket(path)
                        report["video"] = job["video"]
                        status, reason = _dispatch(home, path, job)
                    except Damaged as exc:
                        status, reason = "failed", str(exc)
                    report[status] += 1
                    report["reason"] = reason
                    _write(receipt, report)
                if _strings(report.get("video"), report.get("reason")) and all(
                    type(report.get(k)) is int for k in _counts()
                ):
                    path.unlink()
                else:
                    path.rename(path.with_suffix(".invalid"))
    except OSError as exc:
        _storage_error(root, exc)
        raise
    except StateError as exc:
        if isinstance(exc, Damaged):
            _write(root / "batches/blocked.log", dict(reason=str(exc)))
        return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(drain())
    except OSError as exc:
        if sys.stderr is not None:
            print(f"workflow: {_storage_error(None, exc)}", file=sys.stderr)
        raise SystemExit(1) from None
    except (ValueError, TypeError, RuntimeError, KeyError):
        print("workflow: check local queue and state before resuming", file=sys.stderr)
        raise SystemExit(1) from None
