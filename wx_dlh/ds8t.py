"""Copy one saved video via SSH, verifying both staging and final names."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import shlex
import stat
import subprocess
import sys
from dataclasses import dataclass

from wx_dlh import postprocess
from wx_dlh.obsidian import video_digest

REASONS = {
    20: "host unreachable",
    21: "authentication refused",
    22: "target directory missing",
    23: "disk full",
    24: "connection lost",
    25: "checksum mismatch",
    26: "timeout",
    27: "remote conflict",
    28: "transfer failed",
}
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=yes"]
SSH_DIAGNOSTICS = {
    20: (
        b"could not resolve host",
        b"could not resolve name",
        b": unknown host (",
        b": unknown host. (",
        b"name or service not known",
        b"no route to host",
        b"network is unreachable",
        b"host is down",
        b"network is down",
        b"connection refused",
    ),
    21: (b"too many authentication failures", b"authentication failed"),
    24: (
        b"connection reset",
        b"broken pipe",
        b"connection closed",
        b"connection unexpectedly closed",
        b"closed by remote host",
        b"received disconnect from ",
        b"disconnected from ",
    ),
}


class TransferError(Exception):
    def __init__(self, code):
        self.code = code


@dataclass(frozen=True)
class RemoteFile:
    size: int
    links: int
    identity: str
    digest: str


def settings():
    host = os.getenv("WX_DLH_DS8T_HOST", "")
    directory = os.getenv("WX_DLH_DS8T_DIR", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", host):
        raise ValueError("WX_DLH_DS8T_HOST: invalid SSH alias")
    if not re.fullmatch(r"(?:/[A-Za-z0-9_][A-Za-z0-9._-]*)+", directory):
        raise ValueError("WX_DLH_DS8T_DIR: invalid absolute directory")
    return host, directory


def _run(argv):
    result = subprocess.run(
        argv,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if argv[0] == "ssh" else subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    if result.returncode:
        rsync_code = result.returncode if argv[0] == "rsync" else None
        error = result.stderr.lower()
        # SSH reports "rsync: unknown host. (...)" when the host itself is named rsync.
        rsync_prefix = rb"rsync(?!: unknown host\. \()(?:\[\d+\])?[ :(]"
        ssh = b"\n".join(line for line in error.splitlines() if not re.match(rsync_prefix, line))
        if re.search(rb"permission denied \([a-z]", ssh):
            raise TransferError(21)
        if rsync_code in (30, 35) or re.search(rb"\b(?:timed out|timeout)\b", error):
            raise TransferError(26)
        if b"no space left on device" in error:
            raise TransferError(23)
        for code, fragments in SSH_DIAGNOSTICS.items():
            if any(fragment in ssh for fragment in fragments):
                raise TransferError(code)
        raise TransferError(24 if rsync_code == 255 else 28)
    return result.stdout


def _ssh(host, command):
    return _run([*SSH, host, command])


def _check_directory(host, directory):
    path = shlex.quote(directory)
    output = _ssh(
        host,
        f"if [ -L {path} ]; then echo unsafe; elif [ -d {path} ]; then echo ok; "
        f"elif [ -e {path} ]; then echo unsafe; else echo missing; fi",
    )
    if output == b"missing\n":
        raise TransferError(22)
    if output != b"ok\n":
        raise TransferError(27 if output == b"unsafe\n" else 28)


def _probe(host, name, *, reserve=False, cleanup=False):
    path = shlex.quote(name)
    inspect = f"stat -c '%s %h %d:%i' {path} && sha256sum < {path}"
    if reserve:
        # Shell noclobber reserves the random name before any client may append.
        command = (
            f"if [ -L {path} ] || [ -e {path} ]; then echo unsafe; "
            f"else umask 077; set -C; : > {path} && {inspect}; fi"
        )
    else:
        command = (
            f"if [ -L {path} ]; then echo unsafe; elif [ -f {path} ]; then {inspect}; "
            f"elif [ -e {path} ]; then echo unsafe; else echo absent; fi"
        )
    output = _ssh(host, command)
    if output == b"absent\n" and not reserve:
        return None
    if output == b"unsafe\n":
        if cleanup:
            return None
        raise TransferError(27)
    match = re.fullmatch(rb"(\d+) (\d+) (\d+:\d+)\n([a-f0-9]{64})  -\n", output)
    if not match:
        raise TransferError(28)
    return RemoteFile(int(match[1]), int(match[2]), match[3].decode(), match[4].decode())


def _prefix(video, length):
    digest = hashlib.sha256()
    with video.open("rb") as stream:
        while length:
            chunk = stream.read(min(1024 * 1024, length))
            if not chunk:
                raise TransferError(28)
            length -= len(chunk)
            digest.update(chunk)
    return digest.hexdigest()


def _token(record, *, cleanup=False):
    if not os.path.lexists(record):
        return None
    info = record.lstat()
    private = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if private and not info.st_size and not cleanup:
        record.unlink()
        return None
    if private and info.st_size == 32:
        token = record.read_bytes()
        if re.fullmatch(rb"[a-f0-9]{32}", token):
            return token.decode()
    if cleanup:
        return None
    raise TransferError(27)


def _publish(host, name, final, digest):
    # ln -T without force cannot overwrite a competing publication or enter a directory.
    try:
        _ssh(host, f"ln -T {shlex.quote(name)} {shlex.quote(final)}")
        created = True
    except TransferError as exc:
        if exc.code != 28:
            raise
        created = False
    result = _probe(host, final)
    if not result:
        raise TransferError(28)
    if result.digest != digest:
        raise TransferError(25 if created else 27)


def _cleanup(host, name, record, digest, identity=None):
    duplicate = _probe(host, name, cleanup=True)
    if (
        duplicate
        and duplicate.digest == digest
        and (not identity or duplicate.identity == identity)
    ):
        _ssh(host, f"rm {shlex.quote(name)}")
        record.unlink()


def _copy(host, directory, video, bundle):
    digest = video_digest(video)
    video = video.resolve(strict=True)
    size = video.stat().st_size
    _check_directory(host, directory)
    final = f"{directory}/{digest}.mp4"
    existing = _probe(host, final)
    if existing and existing.digest != digest:
        raise TransferError(27)

    key = hashlib.sha256(f"{host}:{final}".encode()).hexdigest()
    record = bundle / f".ds8t-{key}"
    token = _token(record, cleanup=existing is not None)
    fresh = token is None
    if fresh:
        if existing:
            return
        bundle.mkdir(parents=True, exist_ok=True)
        token = secrets.token_hex(16)
        with record.open("x", encoding="ascii") as stream:
            stream.write(token)
    name = f"{directory}/.wx-dlh-{digest}-{token}.part"
    if existing:
        return _cleanup(host, name, record, digest)
    part = None if fresh else _probe(host, name)
    if not part:
        try:
            part = _probe(host, name, reserve=True)
        except TransferError as exc:
            # A fresh name collision must not authorize a later resume.
            if fresh and exc.code == 27:
                record.unlink()
            raise
        if part.size:
            raise TransferError(27)
    if part.links != 1 or part.size > size:
        raise TransferError(27)
    expected = digest if part.size == size else _prefix(video, part.size)
    if part.digest != expected:
        raise TransferError(27)
    if part.size < size:
        # Only the verified, private prefix can be appended to. Do not quote the
        # literal destination argument: newer rsync versions escape it themselves.
        _run(
            [
                "rsync",
                "--partial",
                "--timeout=60",
                "--append",
                "-e",
                " ".join(SSH),
                "--",
                str(video),
                f"{host}:{name}",
            ]
        )
        complete = _probe(host, name)
        if not complete or complete.links != 1 or complete.identity != part.identity:
            raise TransferError(27)
        if complete.digest != digest:
            raise TransferError(25)
    _publish(host, name, final, digest)
    _cleanup(host, name, record, digest, part.identity)


def command(args):
    try:
        host, directory = settings()
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        _copy(host, directory, args.video, postprocess.bundle_dir(args.out, args.video))
        return 0
    except TransferError as exc:
        code = exc.code
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        code = 28
    print(REASONS[code], file=sys.stderr)
    return code
