"""Offline host snapshots and terminal sessions. Never use the caller's tools or stores."""

import errno
import io
import os
import plistlib
import re
import shutil
import socket
import stat
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from string import Formatter
from types import SimpleNamespace

import pytest

from wx_dlh import ca, config, setup, trust
from wx_dlh.__main__ import build_parser, main

ROOT = Path(__file__).parents[1]
WHICH = shutil.which
LOCAL_PAIR = setup.local_pair
READ_DOTENV = config.read_dotenv
DETECT_OS = trust.detect_os


def unexpected(*args, **kwargs):
    raise AssertionError(f"unexpected call {args!r}")


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setattr(setup, "local_pair", unexpected)
    monkeypatch.setattr(trust, "run_default", unexpected)
    monkeypatch.setattr(socket, "socket", unexpected)
    monkeypatch.setattr(shutil, "which", unexpected)
    monkeypatch.setattr("builtins.input", unexpected)
    monkeypatch.setattr(config, "read_dotenv", unexpected)
    monkeypatch.setenv("WX_DLH_PROXY_PORT", "secret-host")


@pytest.mark.parametrize(
    ("args", "status"),
    [
        (["--help"], 0),
        (["--ch"], 2),
        (["--lang", "fr"], 2),
        (["--lang", "/home/secret-host"], 2),
        (["--check=secret-host"], 2),
        (["/home/secret-host"], 2),
    ],
)
def test_cli_isolated(args, status, capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["wx-dlh", "setup", *args])
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == status
    stdout, stderr = capsys.readouterr()
    assert "secret-host" not in stdout + stderr
    if status == 0:
        help_text = " ".join(build_parser(config.Settings()).format_help().split())
        assert "setup check prerequisites and guide setup" in help_text
        assert "--check only check local prerequisites" in " ".join(stdout.split())
        assert "--lang {zh,en} override the display language" in " ".join(stdout.split())


@pytest.mark.parametrize(
    "args,expected",
    [
        (["--version"], "wx-dlh "),
        (["setup", "--check"], "System Linux · kernel unknown · CPU unknown · UI language en"),
    ],
)
def test_cli_without_ctypes(tmp_path, args, expected):
    script = """
import sys
sys.modules["_ctypes"] = None
from wx_dlh.__main__ import main, setup
setup.platforms.current = lambda: "linux"
setup.os.uname = lambda: None
setup.os.geteuid = lambda: 1000
setup.shutil.which = lambda name: None
setup.port = lambda number: "free"
raise SystemExit(main())
"""
    result = subprocess.run(
        [sys.executable, "-B", "-S", "-c", script, *args],
        cwd=tmp_path,
        env={"HOME": str(tmp_path), "PYTHONPATH": str(ROOT), "LANGUAGE": "en", "PYTHONUTF8": "1"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert not result.stderr and result.stdout.startswith(expected)


def host(system="linux", cpu="x64", release="unknown", *, model="m5", windows11=True, **items):
    tools = dict.fromkeys(
        [
            "git",
            "make",
            "cc",
            "openssl",
            "security",
            "certutil",
            "flatpak",
            "xauth",
            "mcookie",
            "setsid",
            "timeout",
            "sha256sum",
            "desktop",
            "runtime",
            "nonroot",
        ],
        "found",
    )
    tools.update(
        python="3.11.0",
        uv="0.13.14",
        docker="29.10.1",
        compose="2.34.1",
        bash="5.1",
        wechat="found",
        **{"8899": "free", "8080": "free"},
    )
    tools.update(items)
    return setup.Host(
        system, cpu, release, language="en", windows11=windows11, items=tools, model=model
    )


def test_languages():
    def fields(value):
        return sorted(name for _, name, _, _ in Formatter().parse(value) if name)

    assert setup.EN.keys() == setup.ZH.keys()
    for key, value in setup.EN.items():
        assert fields(value) == fields(setup.ZH[key]), key


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("zh", "zh"),
        ("zh_CN.UTF-8", "zh-CN"),
        ("ZH-Hant-tw", "zh-Hant-TW"),
        ("zh-HK", "zh-HK"),
        ("zh_Hans_SG@foo", "zh-Hans-SG"),
        ("zh-MO", "zh-MO"),
        (" es_419 ", "es-419"),
        ("en_US", "en-US"),
        ("ja", "ja"),
        ("C.UTF-8", "unknown"),
        ("POSIX", "unknown"),
        ("", "unknown"),
        ("secret-host", "unknown"),
    ],
)
def test_language(monkeypatch, raw, expected):
    monkeypatch.setenv("LANGUAGE", raw + ":en" if raw else "")
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.setenv(name, "de_DE" if raw else "")
    assert setup.ui_language("linux") == expected


@pytest.mark.parametrize(
    ("cpu", "expected"),
    [
        ("X86_64", "x64"),
        ("AMD64", "x64"),
        ("x64", "x64"),
        ("aarch64", "arm64"),
        ("ARM64", "arm64"),
        ("x86", "other"),
        ("i686", "other"),
        ("arm", "other"),
        ("armv7", "other"),
        ("armv7l", "other"),
        ("x86_32", "other"),
        ("", "unknown"),
        ("secret-host", "unknown"),
    ],
)
def test_cpu(cpu, expected):
    assert setup.architecture(cpu) == expected


@pytest.mark.parametrize(
    ("system", "number", "needs"),
    [
        ("macos", 1, "python uv wechat security 8899"),
        ("windows", 2, "python uv wechat certutil 8899"),
        ("linux", 3, "git make cc openssl certutil flatpak wechat 8899"),
        ("macos", 4, "git docker compose 8899 8080 wechat openssl security"),
        ("windows", 4, "git docker compose 8899 8080 wechat certutil"),
        ("linux", 4, "git docker compose 8899 8080 wechat flatpak cc openssl certutil"),
        (
            "linux",
            5,
            "git docker compose bash xauth mcookie setsid timeout sha256sum nonroot "
            "desktop runtime 8899 8080",
        ),
    ],
)
def test_individual_requirements(system, number, needs):
    for name in needs.split():
        for value in ("unknown", "busy" if name.isnumeric() else "missing"):
            h = host(system)
            h.items[name] = value
            status, reasons = setup.assess(h, number, setup.EN)
            assert status == "needs"
            assert setup.EN.get(name, name) in " ".join(reasons)
    h = host(system)
    for key in h.items.keys() - set(needs.split()) - {"python"}:
        h.items[key] = "missing"
    assert setup.assess(h, number, setup.EN)[0] in ("ready", "untested", "linux_untested")


def test_minimums_and_precedence():
    h = host("linux", "unknown")
    assert all(setup.assess(h, i, setup.EN)[0] == "needs" for i in (3, 4, 5))
    assert setup.assess(host("macos", "x64", model="unknown"), 6, setup.EN)[0] == "unsupported"
    h = host()
    h.items.update(python="3.10", compose="1.9", bash="5.0")
    assert setup.assess(h, 3, setup.EN)[0] == "ready"
    h.items["uv"] = "missing"
    for index, requirement in ((3, "3.11"), (4, "Compose"), (5, "5.1")):
        status, reasons = setup.assess(h, index, setup.EN)
        assert status == "needs" and requirement in " ".join(reasons)
    h = host("windows")
    h.windows11 = None
    assert setup.assess(h, 2, setup.EN)[0] == "needs"
    h.windows11 = False
    h.items["wechat"] = "unknown"
    assert all(setup.assess(h, i, setup.EN)[0] == "unsupported" for i in (2, 4))


@pytest.mark.parametrize(
    ("number", "code", "expected"),
    [
        (port, err, state)
        for port in (8899, 8080)
        for err, state in [
            (0, "free"),
            (errno.EADDRINUSE, "busy"),
            (10048, "busy"),
            ("winerror", "busy"),
            (errno.EACCES, "unknown"),
            (errno.EINVAL, "unknown"),
        ]
    ],
)
def test_port(monkeypatch, number, code, expected):
    events = fake_ports(monkeypatch, {number: code})
    assert setup.port(number) == expected
    assert events == [False, ("127.0.0.1", number), "closed"]


def fake_ports(monkeypatch, errors):
    events = []

    class Socket:
        def __init__(self, family, kind):
            assert (family, kind) == (socket.AF_INET, socket.SOCK_STREAM)

        def setblocking(self, value):
            events.append(value)

        def bind(self, target):
            events.append(target)
            assert len(target) == 2 and target[0] == "127.0.0.1" and target[1] in errors, (
                f"unexpected bind({target!r})"
            )
            code = errors.pop(target[1])
            if code == "winerror":
                error = OSError(PRIVATE)
                error.winerror = 10048
                raise error
            if code:
                raise OSError(code, "secret-host")

        def close(self):
            events.append("closed")

    monkeypatch.setattr(socket, "socket", Socket)
    return events


@pytest.mark.parametrize(
    ("display", "mode", "expected"),
    [
        (":0", stat.S_IFSOCK, "found"),
        (":12.0", stat.S_IFSOCK, "found"),
        (":000012", stat.S_IFSOCK, "found"),
        (":90", 0, "missing"),
        ("remote:0", 0, "missing"),
        (":0.1", 0, "missing"),
        (":12", stat.S_IFLNK, "missing"),
        (":0", stat.S_IFREG, "missing"),
    ],
)
def test_desktop(monkeypatch, display, mode, expected):
    def inspect(path):
        assert mode and str(path) in ("/tmp/.X11-unix/X0", "/tmp/.X11-unix/X12")
        return SimpleNamespace(st_mode=mode)

    monkeypatch.setattr(Path, "lstat", inspect)
    monkeypatch.setenv("DISPLAY", display)
    assert setup.desktop() == expected


PRIVATE = "secret-host /home/secret-user 192.168.10.99 SERIAL_112233"
MAC_INFO = Path("/Applications/WeChat.app/Contents/Info.plist")
FLATPAK = "flatpak list --app --columns=application,version"


def fake_commands(monkeypatch, commands, stderr=PRIVATE, environments=None):
    calls = []

    def run(argv, *, timeout, stdin, env=None, errors="strict"):
        assert timeout == 2 and stdin == subprocess.DEVNULL
        key = tuple(argv) if tuple(argv) in commands else " ".join(argv)
        assert key in commands, f"unexpected command {key!r}"
        if isinstance(key, str):
            assert argv == key.split()
        calls.append(key)
        value = commands[key]
        child = os.environ if env is None else env
        if environments is not None:
            environments.append((child.get("LC_ALL"), child.get("WX_DLH_PROXY_PORT")))
        if (
            key == "bash --version"
            and child.get("LC_ALL") != "C"
            and any(
                child.get(k, "").startswith("zh")
                for k in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG")
            )
        ):
            value = "GNU bash，版本 5.3.20(1)-release (x86_64-pc-linux-gnu)"
        if isinstance(value, BaseException):
            raise value
        code, text = value if isinstance(value, tuple) else (0, value)
        if isinstance(text, bytes):
            assert errors == "replace"
            text = text.decode(errors=errors)
        error = stderr.decode(errors=errors) if isinstance(stderr, bytes) else stderr
        return subprocess.CompletedProcess(argv, code, text, error)

    monkeypatch.setattr(trust, "run_default", run)
    return calls


def fake_which(monkeypatch, *names, missing=False):
    tools = {
        "darwin": "security openssl",
        "win32": "certutil",
        "linux": "make cc openssl certutil flatpak bash xauth mcookie setsid timeout sha256sum",
        "freebsd": "",
    }

    def which(name):
        allowed = names
        if not allowed:
            assert sys.platform in tools, f"unexpected shutil.which({name!r}) on {sys.platform}"
            allowed = ("uv docker git " + tools[sys.platform]).split()
        assert name in allowed, f"unexpected shutil.which({name!r})"
        return None if missing else name

    monkeypatch.setattr(shutil, "which", which)


@pytest.fixture
def machine(monkeypatch):
    commands = {
        "uv --version": "uv 0.13.14 (4cfccfead 2026-12-10 x86_64-unknown-linux-gnu)",
        "docker --version": "Docker version 29.10.1, build c48360f51c",
        "docker compose version --short": "v2.34.1-desktop.1",
        "bash --version": "GNU bash, version 5.3.20(1)-release (x86_64-pc-linux-gnu)",
        FLATPAK: "other\t" + PRIVATE + "\n\ncom.tencent.WeChat\t4.0.1.11",
    }
    fake_commands(monkeypatch, commands)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(trust, "detect_os", lambda: DETECT_OS(sys.platform))
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.delenv("WSL_INTEROP", raising=False)

    def release(path):
        assert sys.platform == "linux" and path == Path("/proc/sys/kernel/osrelease")
        return "6.9.4"

    monkeypatch.setattr(Path, "read_text", release)
    fake_which(monkeypatch)
    monkeypatch.setattr(
        os,
        "uname",
        lambda: SimpleNamespace(machine="AMD64", release="6.9.4-" + PRIVATE),
        raising=False,
    )
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setenv("LANGUAGE", "zh-Hant-TW:en")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    fake_ports(monkeypatch, {8899: 0, 8080: errno.EADDRINUSE})
    return commands


def registry(monkeypatch, app, name="微信"):
    seen = []

    def open_key(root, key, reserved, mask):
        assert root in (1, 2)
        assert key in [
            r"Software\Microsoft\Windows\CurrentVersion\Uninstall" + "\\" + name
            for name in ("Weixin", "WeChat")
        ]
        assert reserved == 0 and mask in (5, 9)
        seen.append((root, key, mask))
        return nullcontext(root)

    def query_key(root, key):
        roots = app if isinstance(app, dict) else (1, 2)
        assert root in roots and key in ("DisplayName", "DisplayVersion"), (
            f"unexpected QueryValueEx({root!r}, {key!r})"
        )
        if isinstance(app, Exception):
            raise app
        if key == "DisplayName":
            return name, 1
        assert name in ("微信", "Weixin", "WeChat")
        if isinstance(app, dict):
            value = app[root]
            return value, 7 if isinstance(value, list) else 1
        if app is None:
            raise FileNotFoundError
        return app, 1

    monkeypatch.setitem(
        sys.modules,
        "winreg",
        SimpleNamespace(
            HKEY_CURRENT_USER=1,
            HKEY_LOCAL_MACHINE=2,
            KEY_WOW64_64KEY=4,
            KEY_WOW64_32KEY=8,
            KEY_READ=1,
            OpenKey=open_key,
            QueryValueEx=query_key,
        ),
    )
    return seen


@pytest.mark.parametrize("name,expected", [("Other", "missing"), ("WeChat", "found")])
def test_registry_names(monkeypatch, name, expected):
    registry(monkeypatch, {1: ["4.1", "4.2"], 2: ""}, name)
    assert setup.wechat("windows") == expected


def mac_info(patch, value):
    def open_info(path, mode):
        assert path == MAC_INFO and mode == "rb"
        if isinstance(value, Exception):
            raise value
        data = {"CFBundleShortVersionString": value} if value else {}
        return io.BytesIO(plistlib.dumps(data))

    patch.setattr(Path, "open", open_info)


def windows_language(patch, display_language):
    api = SimpleNamespace(GetUserDefaultUILanguage=display_language)
    patch.setitem(sys.modules, "ctypes", SimpleNamespace(windll=SimpleNamespace(kernel32=api)))


def windows_api(patch, display_language, major=10, build=26100, kind=1):
    patch.setattr(sys, "platform", "win32")
    patch.setattr(os, "uname", unexpected)
    patch.setattr(
        sys,
        "getwindowsversion",
        lambda: SimpleNamespace(major=major, minor=0, build=build, product_type=kind),
        raising=False,
    )
    windows_language(patch, display_language)
    patch.delenv("PROCESSOR_ARCHITEW6432", raising=False)
    patch.setenv("PROCESSOR_ARCHITECTURE", "AMD64")


@pytest.mark.parametrize(
    ("system", "value", "want"),
    [
        (system, raw, expected)
        for system in ("macos", "windows", "linux")
        for raw, expected in [
            ("4.1.15.12", "4.1.15"),
            (None, "found"),
            (FileNotFoundError(), "missing"),
            (PermissionError(PRIVATE), "unknown"),
        ]
    ],
)
def test_app_sources(monkeypatch, system, value, want):
    seen = registry(monkeypatch, value)
    output = "com.tencent.WeChat.fake\t4.1\n"
    if isinstance(value, PermissionError):
        output = value
    elif not isinstance(value, FileNotFoundError):
        output += "com.tencent.WeChat\t" + (value or "")
    fake_commands(monkeypatch, {FLATPAK: output})
    with monkeypatch.context() as patch:
        mac_info(patch, value)
        assert setup.read(setup.wechat, system) == want
    if system == "windows" and not isinstance(value, PermissionError):
        assert len(set(seen)) == 8


@pytest.mark.parametrize(
    ("major", "build", "kind", "win11"),
    [
        (10, 22000, 1, True),
        (10, 21999, 1, False),
        (10, 26100, 3, False),
        (6, 22000, 1, False),
        (10, 123456, 1, None),
    ],
)
def test_windows(machine, monkeypatch, major, build, kind, win11):
    windows_api(monkeypatch, lambda: 0x7C04, major, build, kind)
    monkeypatch.setenv("PROCESSOR_ARCHITEW6432", "ARM64")
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "x86")
    registry(monkeypatch, "4.1.15.12")
    h = setup.probe()
    assert h.windows11 is win11 and h.cpu == "arm64" and h.language == "zh"
    assert h.release == (f"{major}.0.{build}" if win11 is not None else "unknown")
    assert h.items["wechat"] == "4.1.15"
    registry(monkeypatch, {1: "4.1", 2: "4.2"})
    assert setup.wechat("windows") == "unknown"


@pytest.mark.parametrize("number,language", [(0x04, "zh"), (0x7804, "zh"), (0xFFFF, "unknown")])
def test_windows_missing_sources(machine, monkeypatch, number, language):
    windows_api(monkeypatch, lambda: number)
    monkeypatch.delattr(sys, "getwindowsversion")
    monkeypatch.setitem(sys.modules, "winreg", None)
    monkeypatch.delenv("PROCESSOR_ARCHITECTURE")
    h = setup.probe()
    assert (h.release, h.windows11, h.language) == ("unknown", None, language)
    assert h.cpu == h.items["wechat"] == "unknown"


def test_windows_without_ctypes(machine, monkeypatch):
    windows_api(monkeypatch, unexpected)
    monkeypatch.setitem(sys.modules, "ctypes", None)
    registry(monkeypatch, "4.2.1")
    h = setup.probe()
    assert h.language == "unknown" and h.items["wechat"] == "4.2.1"


def test_windows_primary_language(machine, monkeypatch):
    number = 0x7804
    windows_api(monkeypatch, lambda: number)
    monkeypatch.setattr(setup.locale, "windows_locale", {number: "ZH_cn"})
    assert setup.ui_language("windows") == "zh-CN"
    for bit in range(10):
        number = 0x7804 ^ (1 << bit)
        assert setup.ui_language("windows") == "unknown"


def test_mac_unquoted_language(machine):
    machine["defaults read -g AppleLanguages"] = '(\n    en,\n    "zh-Hans"\n)'
    assert setup.ui_language("macos") == "en"


@pytest.mark.parametrize(
    ("model", "arch", "cpu", "group"),
    [
        (" Apple M5\n", "x86_64", "arm64", "ready"),
        ("Apple M4", "x86_64", "arm64", "unsupported"),
        ("Apple M4 Pro", "x86_64", "arm64", "unsupported"),
        ("Apple M4 Max", "x86_64", "arm64", "unsupported"),
        ("Apple M4 Ultra", "x86_64", "arm64", "unsupported"),
        ("Apple M5 Pro", "arm64", "arm64", "unsupported"),
        ("Apple M5 Plus", "arm64", "arm64", "unsupported"),
        ("Apple M50", "x86_64", "arm64", "unsupported"),
        ("Apple A18 Pro", "arm64", "arm64", "unsupported"),
        ("Apple A18 Pro", "x86_64", "arm64", "unsupported"),
        ("Apple A19", "arm64", "arm64", "unsupported"),
        ("Apple processor", "arm64", "arm64", "needs"),
        ("  ", "arm64", "arm64", "needs"),
        ("Intel(R) Core", "x86_64", "x64", "unsupported"),
        (subprocess.TimeoutExpired("x", 2), "arm64", "arm64", "needs"),
        (PRIVATE, "arm64", "arm64", "needs"),
    ],
)
def test_mac(machine, monkeypatch, model, arch, cpu, group):
    machine.update(
        {
            "defaults read -g AppleLanguages": '(\n "zh-Hans-CN",\n "en-US"\n)',
            "sysctl -n machdep.cpu.brand_string": model,
        }
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(setup.platform, "mac_ver", lambda: ("26.4.1", (), PRIVATE))
    monkeypatch.setattr(os, "uname", lambda: SimpleNamespace(machine=arch))
    with monkeypatch.context() as patch:
        mac_info(patch, "4.2.1")
        h = setup.probe()
    assert (h.release, h.language, h.cpu) == ("26.4.1", "zh-Hans-CN", cpu)
    result, reasons = setup.assess(h, 6, setup.EN)
    assert result == group
    if group == "unsupported":
        assert reasons == [WRONG_MODEL[1]]


@pytest.mark.parametrize(
    "bad",
    [
        (2, PRIVATE),
        "xx 9.8.7",
        b"uv 9.8.7 \xff",
        PRIVATE,
        PermissionError(PRIVATE),
        subprocess.TimeoutExpired("uv", 2),
        UnicodeError(PRIVATE),
    ],
)
def test_probe_failures(machine, bad):
    machine["uv --version"] = bad
    h = setup.probe()
    assert h.items["uv"] == "unknown" and h.items["docker"] == "29.10.1"
    assert h.items["compose"] == "2.34.1" and h.items["bash"] == "5.3.20"
    assert h.items["wechat"] == "4.0.1" and h.cpu == "x64"


def test_unreadable_diagnostic(machine, monkeypatch, capsys):
    fake_commands(monkeypatch, machine, stderr=b"private \xff")
    assert main(["setup", "--check", "--lang", "en"]) == 0
    out, err = capsys.readouterr()
    assert not err and "uv unknown" in out and "private \ufffd" not in out


@pytest.mark.parametrize(
    "failure",
    [FileNotFoundError(), (1, "(zh)"), subprocess.TimeoutExpired("defaults", 2), PRIVATE, "win"],
)
def test_language_failure(machine, monkeypatch, capsys, failure):
    system = "windows" if failure == "win" else "macos"
    calls = []

    def broken_language():
        calls.append("win")
        raise OSError(PRIVATE)

    if system == "windows":
        windows_api(monkeypatch, broken_language)
        registry(monkeypatch, "4.2.1")
    else:
        monkeypatch.setattr(sys, "platform", "darwin")
        mac_info(monkeypatch, "4.2.1")
        monkeypatch.setattr(setup.platform, "mac_ver", lambda: ("26.4", (), ""))
        machine["defaults read -g AppleLanguages"] = failure
        machine["sysctl -n machdep.cpu.brand_string"] = "Apple M5"
        if failure == PRIVATE:
            assert setup.ui_language("macos") == "unknown"
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    monkeypatch.setattr("builtins.input", lambda: "6")
    assert main(["setup"]) == (1 if system == "windows" else 0)
    out, err = capsys.readouterr()
    assert calls == (["win"] if system == "windows" else [])
    assert "UI language unknown\n" + FALLBACK in out
    assert "8080 busy" in out and NAMES[5][1] in out and CHOOSE[1] in out
    assert not err and "secret-host" not in out


def test_missing_and_late(machine, monkeypatch):
    def unavailable():
        raise OSError(PRIVATE)

    monkeypatch.setattr(os, "uname", unavailable)
    fake_which(monkeypatch, missing=True)
    machine.clear()
    h = setup.probe()
    assert h.release == h.cpu == "unknown"
    for key in ("uv", "docker", "compose", "bash", "flatpak"):
        assert h.items[key] == "missing"
    assert h.items["wechat"] == "unknown"
    assert h.items["desktop"] == h.items["runtime"] == "missing"
    times = iter([0, 2, 0, 2.01])
    with monkeypatch.context() as patch:
        patch.setattr(setup.time, "monotonic", lambda: next(times))
        assert setup.read(lambda: "found") == "found"
        assert setup.read(lambda: "found") == "unknown"


@pytest.mark.parametrize(
    ("language", "option", "heading"),
    [
        ("zh-HK", "", "界面语言"),
        ("en", "zh", "界面语言"),
        ("zh", "en", "UI language"),
        ("C", "", "UI language"),
        ("C", "zh", "界面语言"),
        ("C", "en", "UI language"),
        ("fr", "", "UI language"),
        ("new", "", "UI language"),
        ("or", "zh", "界面语言"),
        ("old", "", "UI language"),
        ("off", "", "UI language"),
    ],
)
def test_report(machine, monkeypatch, capsys, language, option, heading):
    monkeypatch.setenv("LANGUAGE", language)
    args = ["setup", "--check", *(["--lang", option] if option else [])]
    assert main(args) == 0
    out, err = capsys.readouterr()
    assert not err and heading in out and "6.9.4" in out
    assert "wx-dlh setup" not in out
    assert re.findall(r"^(\d)\.", out, re.M) == list("123456")
    assert all(s not in out for s in ("secret", "/home", "192.168", "SERIAL", "127.0.", "4.0.1.11"))
    assert all(s in out for s in ("x64", "8899", "8080", "Python", "Docker CLI", "0.13.14"))
    if language != "C":
        assert out.splitlines()[0].endswith(f"{heading} {language}")
    else:
        expected = localized(UNKNOWN_LANGUAGE, option) if option else FALLBACK
        assert out.splitlines()[1] == expected
        with monkeypatch.context() as patch:
            fake_ports(patch, {8899: 0, 8080: errno.EADDRINUSE})
            patch.setattr(sys, "stdout", None)
            assert main(args) == 0
        assert capsys.readouterr() == ("", out)


PROJECT = "https://github.com/amyteq/at_wxclip"
ARCHIVE = f"wx-dlh @ {PROJECT}/archive/refs/heads/main.zip"
TOOL_INSTALL = f'uv tool install --python 3.12 "{ARCHIVE}"'
UV_HELP = "https://docs.astral.sh/uv/getting-started/installation/"
PYTHON_HELP = "https://www.python.org/downloads/"
WECHAT = "https://www.wechat.com/"
LINUX_WECHAT = "https://linux.weixin.qq.com/"
GUIDES = ("macos", "windows", "linux", "docker", "docker-wechat", "redroid")
NAMES = (
    ("macOS 原生", "macOS, native"),
    ("Windows 原生", "Windows, native"),
    ("Linux 原生", "Linux, native"),
    ("代理在 Docker，微信在本机", "Proxy in Docker, WeChat on the computer"),
    ("代理和 Linux 微信都在 Docker", "Proxy and WeChat for Linux, both in Docker"),
    ("Redroid 平板微信", "Tablet WeChat in Redroid"),
)
NATIVE_RECORD = ("✅ 抓取、下载、播放都通过", "✅ Capture, download and playback passed")
RECORDS = (
    NATIVE_RECORD,
    NATIVE_RECORD,
    NATIVE_RECORD,
    (
        "✅ 两个系统各通过一轮。⚠️ Linux 上没有用真实微信测过",
        "✅ One passing round on each. ⚠️ Not tested with real WeChat on Linux",
    ),
    (
        "⚠️ 登录、播放、抓取通过，下载只在较早的配置下测过",
        "⚠️ Login, playback and capture passed. Download was only tested with an earlier "
        "configuration",
    ),
    (
        "⚠️ 只在一台 Mac 上跑通，没有从零重装验证过",
        "⚠️ Works on one Mac. A clean reinstall has not been verified",
    ),
)
SCOPES = (
    (
        "Apple 芯片。Intel 未测。复测前两个钥匙串均已信任，未单测安装命令。",
        "Apple silicon. Intel untested. Both keychains already trusted the CA. "
        "Installation was not tested separately.",
    ),
    (
        "仅 x64 本机根库。ARM、当前用户库和 WSL 未测。",
        "x64 machine root store only. ARM, current user store and WSL untested.",
    ),
    ("仅 x64 Flatpak。其他架构未测。", "x64 Flatpak only. Other architectures untested."),
    (
        "Mac arm64 和 Windows x64。Linux 仅模拟请求。其余未测，1.0.0 未承诺支持。",
        "Mac arm64 and Windows x64. Simulated requests only on Linux. Other combinations "
        "unverified. No support commitment for 1.0.0.",
    ),
    (
        "单机试验。本人准备安装包和校验值。",
        "Single-machine trial. Supply the package and checksum yourself.",
    ),
    ("只看机型。", "Model check only."),
)
READY = ("可以用", "Ready")
NEEDS = ("缺条件", "Missing requirements")
UNSUPPORTED = ("本向导不支持", "Unsupported by this wizard")
WRONG_OS = ("系统不符", "OS mismatch")
WRONG_MODEL = (
    "本指南只覆盖 Apple M5，此芯片未验证",
    "This guide covers Apple M5 only. This chip is unverified.",
)
POWERSHELL = ("请在 Windows PowerShell 中重查。", "Recheck in Windows PowerShell.")
MAC_MISSING = ("微信（标准位置） 未发现", "WeChat (standard location) not found")
WINDOWS_MISSING = ("微信（注册项） 未发现", "WeChat (registry entry) not found")
LINUX_MISSING = ("微信（Flatpak） 未发现", "WeChat (Flatpak) not found")
FLATPAK_ONLY = (
    "(仅限 com.tencent.WeChat，不包括 deb、rpm 和 AppImage)",
    "(Only com.tencent.WeChat qualifies. deb, rpm and AppImage do not count)",
)
LINUX_DOCKER = (
    "可以用，但 Linux 上未用真实微信验证",
    "Ready, but not verified with real WeChat on Linux",
)
UNTESTED = ("可以用，但这款 CPU 未验证", "Ready, but this CPU is unverified")
UNKNOWN_LANGUAGE = ("无法判断界面语言。", "UI language unknown.")
FALLBACK = "UI language unknown. Defaulting to English."
CHOOSE = ("请选择一项 (1–6) ", "Choose one setup (1–6) ")
AGAIN = ("请在终端重跑 wx-dlh setup", "Rerun in a terminal wx-dlh setup")


def localized(text, lang):
    return text if isinstance(text, str) else text[0 if lang == "zh" else 1]


def join_text(*parts, sep=" "):
    return tuple(sep.join(localized(p, lang) for p in parts) for lang in ("zh", "en"))


def assert_screen(out, lang, expected):
    assert out.splitlines() == [localized(line, lang) for line in expected]


def guide_link(number):
    guide = GUIDES[number - 1]
    paths = (f"docs/install/{guide}.md", f"docs/install/{guide}.en.md")
    return tuple(f"{path} {PROJECT}/blob/main/{path}" for path in paths)


def check_cases():
    ready = (READY, "")
    untested = (UNTESTED, "")
    wrong_os = (UNSUPPORTED, WRONG_OS)
    wrong_cpu = (UNSUPPORTED, ("CPU 架构不符", "CPU architecture mismatch"))
    wrong_win = (UNSUPPORTED, ("需要原生 Windows 11", "Requires native Windows 11"))
    wrong_model = (UNSUPPORTED, WRONG_MODEL)
    recheck = (NEEDS, POWERSHELL)

    mac = ("系统 macOS · 版本 26.4", "System macOS · version 26.4")
    windows = ("系统 Windows 11 · 版本 10.0.26100", "System Windows 11 · version 10.0.26100")
    linux = ("系统 Linux · 内核 6.9.4", "System Linux · kernel 6.9.4")
    mac_app = ("微信（标准位置） 4.1.15", "WeChat (standard location) 4.1.15")
    win_app = ("微信（注册项） 4.1.15", "WeChat (registry entry) 4.1.15")
    win_present = (
        "微信（注册项） 已发现，版本未知",
        "WeChat (registry entry) found, version unknown",
    )
    linux_app = ("微信（Flatpak） 4.1.15", "WeChat (Flatpak) 4.1.15")

    def heading(system, cpu, language="en"):
        return join_text(system, "· CPU", cpu, ("· 界面语言", "· UI language"), language)

    def tools(app):
        return join_text(
            "Python 3.11.0 · uv 0.13.14 · Docker CLI 29.10.1 · Compose v2 2.34.1 ·",
            app,
            ("· 8899 空闲 · 8080 空闲", "· 8899 free · 8080 free"),
        )

    language = ("zh-CN", "en-US")
    yield pytest.param(
        "mac-m5",
        [heading(mac, "arm64", language), "Mac Apple M5", tools(mac_app)],
        (ready, wrong_os, wrong_os, ready, wrong_os, ready),
        id="mac-m5",
    )
    yield pytest.param(
        "windows",
        [heading(windows, "x64", language), tools(win_app)],
        (wrong_os, ready, wrong_os, ready, wrong_os, wrong_os),
        id="windows-11",
    )
    runtime = (
        NEEDS,
        ("私有可写运行目录 (0700) 缺失", "private writable runtime directory (0700) missing"),
    )
    for case, gateway in (
        ("LANGUAGE", ready),
        ("LANG", ready),
        ("LC_MESSAGES", ready),
        ("LC_ALL", ready),
        ("root", (NEEDS, ("非 root 桌面用户 缺失", "non-root desktop user missing"))),
        ("no desktop", (NEEDS, ("本地 X 桌面 缺失", "local X desktop missing"))),
        ("no runtime", runtime),
        ("regular file", runtime),
        ("wrong mode", runtime),
        (
            "unknown uid",
            (
                NEEDS,
                (
                    "非 root 桌面用户 未知, 私有可写运行目录 (0700) 未知",
                    "non-root desktop user unknown, private writable runtime directory "
                    "(0700) unknown",
                ),
            ),
        ),
    ):
        yield pytest.param(
            case,
            [heading(linux, "x64", language), tools(linux_app)],
            (wrong_os, wrong_os, ready, (LINUX_DOCKER, ""), gateway, wrong_os),
            id=f"linux-{case}",
        )
    yield pytest.param(
        setup.Host("unknown"),
        [
            (
                "系统 未知 · 版本 未知 · CPU 未知 · 界面语言 未知",
                "System unknown · version unknown · CPU unknown · UI language unknown",
            ),
            UNKNOWN_LANGUAGE,
            (
                "Python 未知 · uv 未知 · Docker CLI 未知 · Compose v2 未知 · 微信 未知 · "
                "8899 未知 · 8080 未知",
                "Python unknown · uv unknown · Docker CLI unknown · Compose v2 unknown · "
                "WeChat unknown · 8899 unknown · 8080 unknown",
            ),
        ],
        (wrong_os,) * 6,
        id="unknown",
    )

    missing = host("linux", "x64", "6.9.4")
    missing.items = dict.fromkeys(missing.items, "missing")
    missing.items.update(
        python="3.10",
        docker="unknown",
        compose="1.9",
        bash="5.0",
        flatpak="found",
        **{"8899": "busy", "8080": "unknown"},
    )
    no_app = join_text(LINUX_MISSING, FLATPAK_ONLY)
    native = join_text(
        (
            "Python ≥ 3.11 (版本过低) 或 uv 缺失, git 缺失, make 缺失, cc 缺失, "
            "openssl 缺失, certutil 缺失",
            "Python ≥ 3.11 (too old) or uv missing, git missing, make missing, cc missing, "
            "openssl missing, certutil missing",
        ),
        no_app,
        ("8899 占用", "8899 busy"),
        sep=", ",
    )
    docker = (
        "git 缺失, Docker CLI 未知, Compose v2 ≥ 2.0 (版本过低), 8899 占用, 8080 未知",
        "git missing, Docker CLI unknown, Compose v2 ≥ 2.0 (too old), 8899 busy, 8080 unknown",
    )
    proxy = join_text(
        docker,
        no_app,
        ("cc 缺失, openssl 缺失, certutil 缺失", "cc missing, openssl missing, certutil missing"),
        sep=", ",
    )
    gateway = join_text(
        docker,
        (
            "Bash ≥ 5.1 (版本过低), xauth 缺失, mcookie 缺失, setsid 缺失, timeout 缺失, "
            "sha256sum 缺失, 非 root 桌面用户 缺失, 本地 X 桌面 缺失, 私有可写运行目录 (0700) 缺失",
            "Bash ≥ 5.1 (too old), xauth missing, mcookie missing, setsid missing, timeout "
            "missing, sha256sum missing, non-root desktop user missing, local X desktop missing, "
            "private writable runtime directory (0700) missing",
        ),
        sep=", ",
    )
    yield pytest.param(
        missing,
        [
            heading(linux, "x64"),
            (
                "Python 3.10 · uv 缺失 · Docker CLI 未知 · Compose v2 1.9 · "
                "微信（Flatpak） 未发现 · 8899 占用 · 8080 未知",
                "Python 3.10 · uv missing · Docker CLI unknown · Compose v2 1.9 · "
                "WeChat (Flatpak) not found · 8899 busy · 8080 unknown",
            ),
        ],
        (wrong_os, wrong_os, (NEEDS, native), (NEEDS, proxy), (NEEDS, gateway), wrong_os),
        id="linux-missing",
    )
    yield pytest.param(
        host("linux", "arm64", "6.9.4", wechat="4.1.15"),
        [heading(linux, "arm64"), tools(linux_app)],
        (wrong_os, wrong_os, untested, untested, wrong_cpu, wrong_os),
        id="linux-arm",
    )
    yield pytest.param(
        host("linux", "other", "6.9.4", wechat="4.1.15"),
        [heading(linux, ("其他架构", "other architecture")), tools(linux_app)],
        (wrong_os, wrong_os, wrong_cpu, wrong_cpu, wrong_cpu, wrong_os),
        id="linux-other",
    )
    cpu = ("CPU 未知", "CPU unknown")
    flatpak = ("flatpak 缺失", "flatpak missing")
    app = ("微信（Flatpak） 未知", "WeChat (Flatpak) unknown")
    unknown_app = join_text(app, FLATPAK_ONLY)
    yield pytest.param(
        host("linux", "unknown", "6.9.4", flatpak="missing", wechat="unknown"),
        [heading(linux, ("未知", "unknown")), tools(app)],
        (
            wrong_os,
            wrong_os,
            (NEEDS, join_text(cpu, flatpak, unknown_app, sep=", ")),
            (NEEDS, join_text(cpu, unknown_app, flatpak, sep=", ")),
            (NEEDS, cpu),
            wrong_os,
        ),
        id="linux-no-flatpak",
    )
    yield pytest.param(
        host("windows", "x64", "10.0.19045", windows11=False),
        [
            heading(
                ("系统 Windows · 版本 10.0.19045", "System Windows · version 10.0.19045"), "x64"
            ),
            tools(win_present),
        ],
        (wrong_os, wrong_win, wrong_os, wrong_win, wrong_os, wrong_os),
        id="windows-10",
    )
    unknown_win = (NEEDS, ("Windows 11 未知", "Windows 11 unknown"))
    yield pytest.param(
        host("windows", windows11=None),
        [
            heading(("系统 Windows · 版本 未知", "System Windows · version unknown"), "x64"),
            tools(win_present),
        ],
        (wrong_os, unknown_win, wrong_os, unknown_win, wrong_os, wrong_os),
        id="windows-unknown-version",
    )
    yield pytest.param(
        host("windows", "arm64", "10.0.26100"),
        [heading(windows, "arm64"), tools(win_present)],
        (wrong_os, untested, wrong_os, untested, wrong_os, wrong_os),
        id="windows-arm",
    )
    no_windows_app = (NEEDS, WINDOWS_MISSING)
    yield pytest.param(
        host("windows", "x64", "10.0.26100", wechat="missing"),
        [heading(windows, "x64"), tools(WINDOWS_MISSING)],
        (wrong_os, no_windows_app, wrong_os, no_windows_app, wrong_os, wrong_os),
        id="windows-no-wechat",
    )
    yield pytest.param(
        "mac-intel",
        [heading(mac, "x64", language), "Mac Intel", tools(mac_app)],
        (untested, wrong_os, wrong_os, untested, wrong_os, wrong_model),
        id="mac-intel",
    )
    no_mac_app = (NEEDS, MAC_MISSING)
    yield pytest.param(
        host("macos", "arm64", "26.4", model="apple", wechat="missing"),
        [
            heading(mac, "arm64"),
            ("Mac 其他 Apple 芯片", "Mac Other Apple silicon"),
            tools(MAC_MISSING),
        ],
        (no_mac_app, wrong_os, wrong_os, no_mac_app, wrong_os, wrong_model),
        id="mac-other-apple",
    )
    yield pytest.param(
        "wsl",
        [
            (
                "系统 Windows 宿主（从 WSL 运行），未验证 · 版本 未知 · CPU 未知 · 界面语言 未知",
                "System Windows host (from WSL), unverified · version unknown · CPU unknown · "
                "UI language unknown",
            ),
            (
                "WSL Python 3.11.0 · uv 未知 · Docker CLI 未知 · Compose v2 未知 · 微信 未知 · "
                "8899 未知 · 8080 未知",
                "WSL Python 3.11.0 · uv unknown · Docker CLI unknown · Compose v2 unknown · "
                "WeChat unknown · 8899 unknown · 8080 unknown",
            ),
        ],
        (wrong_os, recheck, wrong_os, recheck, wrong_os, wrong_os),
        id="wsl",
    )


def check_screen(header, groups):
    expected = list(header)
    expected.append(
        (
            "“可以用”仅表示检查条件齐备。启动、登录、网络、管理员授权、"
            "Docker 引擎和安装包仍需本人确认。",
            "Ready means the listed checks passed. Check startup, login, network, "
            "administrator approval, Docker engine and packages yourself.",
        )
    )
    for number, (group, reason) in enumerate(groups, 1):
        label = join_text("[", group, "]", sep="")
        expected.extend(
            [
                join_text(f"{number}.", NAMES[number - 1], label, reason),
                join_text(("   原有验证记录", "   Previous results"), RECORDS[number - 1]),
                join_text(("   验证范围", "   Scope"), SCOPES[number - 1]),
                join_text("  ", guide_link(number)),
            ]
        )
    return expected


def linux_session(patch, case, language):
    patch.delenv("LANGUAGE")
    for key in ("LC_ALL", "LC_MESSAGES"):
        patch.delenv(key, raising=False)
    patch.setenv("LANG", language + ".UTF-8")
    if case == "LANGUAGE":
        patch.setenv("LANGUAGE", language)
    if case in ("LC_ALL", "LC_MESSAGES"):
        patch.setenv("LANG", "de_DE")
        patch.setenv("LC_MESSAGES", "fr_FR")
        patch.setenv(case, language)
    patch.setenv("DISPLAY", ":12.0")
    patch.setenv("XDG_RUNTIME_DIR", "/private/session")
    uid = 0 if case == "root" else 1000

    def user():
        if case == "unknown uid":
            raise OSError(PRIVATE)
        return uid

    def inspect(path):
        if path == Path("/tmp/.X11-unix/X12"):
            if case == "no desktop":
                raise FileNotFoundError
            return SimpleNamespace(st_mode=stat.S_IFSOCK)
        assert path == Path("/private/session") and case != "unknown uid"
        if case == "no runtime":
            raise FileNotFoundError
        kind = stat.S_IFREG if case == "regular file" else stat.S_IFDIR
        return SimpleNamespace(
            st_mode=kind | (0o755 if case == "wrong mode" else 0o700), st_uid=uid
        )

    def access(path, mode, *, effective_ids):
        assert path == "/private/session" and mode == os.W_OK | os.X_OK and effective_ids
        return True

    patch.setattr(os, "geteuid", user)
    patch.setattr(Path, "lstat", inspect)
    patch.setattr(os, "access", access)


def check_machine(machine, patch, case, lang):
    language = "zh_CN" if lang == "zh" else "en_US"
    patch.setattr(sys, "version_info", (3, 11, 0, "final", 0))
    patch.setattr(Path, "open", unexpected)
    patch.setattr(Path, "lstat", unexpected)
    patch.setattr(os, "geteuid", unexpected)
    patch.setattr(setup.platform, "mac_ver", unexpected)
    patch.setattr(sys, "getwindowsversion", unexpected, raising=False)
    if case == "wsl":
        machine.clear()
        patch.setattr(os, "uname", unexpected)
        patch.setenv("WSL_DISTRO_NAME", "test")
        patch.setenv("LANGUAGE", language)
        patch.setattr(shutil, "which", unexpected)
        patch.setattr(socket, "socket", unexpected)
        return
    fake_ports(patch, {8899: 0, 8080: 0})
    if case == "windows":
        windows_api(patch, lambda: 0x804 if lang == "zh" else 0x409)
        if lang == "zh":
            patch.setenv("PROCESSOR_ARCHITECTURE", "x86")
            patch.setenv("PROCESSOR_ARCHITEW6432", "AMD64")
        registry(patch, "4.1.15.12", "Weixin")
    elif case in ("mac-m5", "mac-intel"):
        patch.setattr(sys, "platform", "darwin")
        machine["defaults read -g AppleLanguages"] = f'("{language}", "de-DE")'
        machine["sysctl -n machdep.cpu.brand_string"] = (
            "Apple M5" if case == "mac-m5" else "Intel(R) Core"
        )
        patch.setattr(setup.platform, "mac_ver", lambda: ("26.4", (), PRIVATE))
        mac_info(patch, "4.1.15.12")
    else:
        machine[FLATPAK] = "com.tencent.WeChat\t4.1.15.12"
        linux_session(patch, case, language)
        return
    del machine[FLATPAK], machine["bash --version"]


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("h,header,groups", list(check_cases()))
def test_check_screen(machine, monkeypatch, capsys, h, header, groups, lang):
    environments = []
    if isinstance(h, str):
        with monkeypatch.context() as patch:
            check_machine(machine, patch, h, lang)
            calls = fake_commands(patch, machine, environments=environments)
            locale = os.environ.get("LC_ALL")
            assert main(["setup", "--check"]) == 0
            assert os.environ.get("LC_ALL") == locale
            assert sorted(calls) == sorted(machine)
    else:
        monkeypatch.setattr(setup, "probe", lambda: h)
        assert main(["setup", "--check", "--lang", lang]) == 0
    out, err = capsys.readouterr()
    assert not err
    assert_screen(out, lang, check_screen(header, groups))
    assert all(env == ("C", "secret-host") for env in environments)


@pytest.mark.parametrize("side", ["stdin", "stdout", "exception", "gone"])
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_no_tty(machine, monkeypatch, capsys, side, lang):
    def fail():
        raise OSError(PRIVATE)

    monkeypatch.setattr(
        sys.stdin, "isatty", fail if side == "exception" else lambda: side != "stdin"
    )
    monkeypatch.setattr(sys.stdout, "isatty", lambda: side != "stdout")
    if side == "gone":
        monkeypatch.setattr(sys, "stdin", None)
    assert main(["setup", "--lang", lang]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == localized(AGAIN, lang)


@pytest.fixture
def terminal(monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    fake_which(monkeypatch, "wx-dlh")
    monkeypatch.delenv("WX_DLH_BOOTSTRAP", raising=False)

    def session(h, *answers, lang="en"):
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        pending = list(answers)
        first_prompt = ""
        flushed = []
        monkeypatch.setattr(sys.stdout, "flush", lambda: flushed.append(True))

        def answer():
            nonlocal first_prompt
            assert flushed
            if len(pending) == len(answers):
                report, err = capsys.readouterr()
                assert not err and "secret" not in report and "SERIAL" not in report
                first_prompt = report.rpartition("\n")[2]
            flushed.clear()
            print()
            assert pending, "unexpected prompt"
            value = pending.pop(0)
            if isinstance(value, BaseException):
                raise value
            return value() if callable(value) else value

        monkeypatch.setattr("builtins.input", answer)
        monkeypatch.setattr(setup, "probe", lambda: h)
        code = main(["setup", "--lang", lang])
        assert not pending
        out, err = capsys.readouterr()
        assert not err and "secret" not in out and "SERIAL" not in out
        return code, first_prompt + out

    return session


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        ("", 1),
        ("  ", 1),
        ("0", 2),
        ("01", 2),
        ("2; run", 2),
        ("7", 2),
        (EOFError(), 1),
        (OSError(PRIVATE), 1),
        (RuntimeError("input(): lost sys.stderr"), 1),
        (ValueError(PRIVATE), 1),
        (KeyboardInterrupt(), 130),
    ],
)
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_bad_selection(terminal, answer, status, lang):
    code, out = terminal(host(), answer, lang=lang)
    assert code == status
    expected = [CHOOSE]
    if isinstance(answer, str):
        expected.append(INVALID)
    if status != 2:
        expected.append(STOP)
    assert_screen(out, lang, expected)


PAIR = ("本机证书和配套密钥文件", "Local certificate and key file")
CREATE = ("生成此电脑的本机 CA 和私钥", "Generate a local CA and private key on this computer")
LOGIN = ("将此 CA 信任到当前用户的登录钥匙串", "Trust this CA in your login keychain")
ROOT_STORE = (
    r"将此 CA 信任到计算机级根库 LocalMachine\Root",
    r"Trust this CA in the machine root store LocalMachine\Root",
)
ANCHOR = ("更改 Linux 系统信任锚", "Change Linux system trust anchors")
CONTAINER = ("信任容器证书", "Trust the container CA")
REPO = ("取得仓库", "Get the repository")
BUILD = "make setup"
USERS = ("用户证书库和 Flatpak 沙箱中的信任状态", "Trust in user stores and the Flatpak sandbox")
CONTAINERS = ("容器启动、挂载和证书来源", "Container startup, mount and certificate source")
STATE = ("当前证书和信任状态", "Current certificate and trust status")
READBACK = ("读回证书和信任状态", "Read back the certificate and trust status")
NATIVE = (
    "准备工作目录、启动抓取、设置微信代理、登录播放和关闭代理",
    "Prepare the working directory, start capture, set the WeChat proxy, sign in, "
    "play a video and turn off the proxy",
)
LINUX = (
    "启动抓取、配置 Flatpak、重启微信、设置代理、播放和恢复直连",
    "Start capture, configure Flatpak, restart WeChat, set the proxy, play a video "
    "and restore direct access",
)
DOCKER = (
    "设置微信代理、登录播放、使用面板、停止容器和关闭代理",
    "Set the WeChat proxy, sign in, play a video, use the dashboard, stop the containers "
    "and turn off the proxy",
)


STOP = ("已停止。不会自动撤销改动。", "Stopped. No automatic rollback.")
RESUME = ("手动操作前请先核对状态。", "Check the state before proceeding manually.")
INVALID = ("请输入 1 至 6 的单个数字。", "Enter a single number from 1 to 6.")
MANUAL = (
    "以下手动步骤待本人处理。保留系统代理设置，登录由本人操作。",
    "Manual steps pending. Leave the system proxy unchanged and sign in yourself.",
)
INSTALL = (
    "如尚未安装，请在普通终端按指南安装并核对版本。",
    "If needed, install and check the version in a regular terminal as in the guide.",
)
INSTALL_TOOL = ("安装 wx-dlh", "Install wx-dlh")
NO_COMMAND = (
    "PATH 中找不到 wx-dlh。请按指南安装，或把命令所在目录加入 PATH 后重开终端。",
    "wx-dlh was not found on PATH. Install it as in the guide or add its directory "
    "to PATH and reopen your terminal.",
)
TRUSTED = (
    "已核实目标库中的同一张证书。微信仍待本人验证。",
    "Verified the same certificate in the target store. Test WeChat yourself.",
)
EXISTING = ("本机证书有效，配套密钥文件存在。", "Local certificate validated and key file present.")
UNSAFE = (
    "无法安全核对证书来源、文件或目标库。请检查默认目录、旧目录、重定向和权限。",
    "Cannot verify the certificate source, files or store. Check default and legacy "
    "directories, overrides and permissions.",
)
MISMATCH = (
    "证书指纹不符或状态有变。请核实来源并重新检查。",
    "Certificate mismatch or state changed. Check the source and rerun.",
)
UNTRUSTED = (
    "登录钥匙串有此证书，但信任验证未通过。请手动核对。",
    "Found in the login keychain but trust verification failed. Check manually.",
)
NO_CERT = (
    "未找到容器证书。请先按指南生成并核对，向导不会创建。",
    "Container certificate missing. Follow the guide to generate and verify it manually.",
)
NOT_CREATED = ("本机证书尚未生成。", "This computer's certificate has not been generated yet.")
NO_MATCH = ("目标库仍缺此证书。", "The certificate is still missing from the target store.")
FAILED = ("安装命令失败，可能有部分改动。", "Installation failed. Some changes may have been made.")
LAUNCH = (
    "无法启动安装命令。请检查 wx-dlh 是否可执行。",
    "Could not start the install command. Check that wx-dlh is executable.",
)
AUTHORIZE = join_text(
    LOGIN, ("请本人处理系统授权框。", "Handle the system authorization dialog yourself.")
)
ADMIN = (
    r"管理员 PowerShell 才能写入计算机级根库 LocalMachine\Root。请本人执行。",
    r"Writing the machine root store LocalMachine\Root requires administrator "
    "PowerShell. Run this yourself.",
)
OPTIONAL_STORE = (
    "可选。本人在普通终端运行以更改系统信任锚，按命令提示授权。"
    "不要在整个命令前加 sudo。此项对 Flatpak 无效。",
    "Optional. Run in a regular terminal to change system trust anchors. Authorize "
    "when prompted. Do not prefix with sudo. This does not affect Flatpak.",
)
CONFIRM = ("同意此项改动？ [y/N] ", "Allow this change? [y/N] ")
CHECK_NOW = (
    "请在另一个终端完成后回到普通终端，是否现在读回？ [y/N] ",
    "After completing the step in another terminal, return here as a regular user. "
    "Check now? [y/N] ",
)
OPTIONAL = (
    "是否另选了 Linux 系统信任库？默认否。 [y/N] ",
    "Did you also choose the Linux system store? Default is no. [y/N] ",
)
COMPOSE_CHECK = (
    "容器已按第 1 步启动，且已确认默认挂载和证书来源？ [y/N] ",
    "Have you started the containers as in step 1 and confirmed the default mount "
    "and CA source? [y/N] ",
)
OR = ("或", "or")
RECHECK = ["wx-dlh setup", OR, ".venv/bin/python -m wx_dlh setup"]
MAC_CA = "wx-dlh ca --install"
LOCAL_CA = ".venv/bin/python -m wx_dlh ca --install"
SYSTEM_CA = "wx-dlh ca --install --system"
WINDOWS_CA = r'certutil -addstore Root "$env:USERPROFILE\.config\wx-dlh\ca\mitmproxy-ca-cert.pem"'
CHECKOUT = [
    ("取得仓库，进入项目目录。", "Get the repository and enter its directory."),
    f"git clone {PROJECT}",
    "cd at_wxclip",
]
LINUX_START = [
    join_text(
        (
            "按发行版安装指南第 1 步的依赖，另备 Flatpak 版微信。",
            "Install your distribution's dependencies in step 1 and prepare Flatpak WeChat.",
        ),
        "git make cc openssl certutil flatpak · Python ≥ 3.11",
        OR,
        "uv",
    ),
    *CHECKOUT,
    BUILD,
    (
        "手动生成证书并信任到用户库。Flatpak 沙箱待本人核对。",
        "Generate the CA and trust it in the user stores manually. Check the Flatpak "
        "sandbox yourself.",
    ),
    LOCAL_CA,
    OPTIONAL,
]
COMPOSE = ["docker compose up -d --build", "docker compose logs proxy"]
DOCKER_START = [
    (
        "按指南第 1 步构建并启动，检查日志显示 listening on。",
        "Build and start as in step 1. Look for listening on in the logs.",
    ),
    *COMPOSE,
    (
        "按指南第 2 步在宿主手动信任容器证书。",
        "Manually trust the container CA on the host as in step 2.",
    ),
]
START = (
    "在工作目录启动，保持终端打开。",
    "Start in the working directory and leave the terminal open.",
)
QUIT_MAC = ("按 ⌘Q 完全退出并重开微信", "Quit WeChat with ⌘Q and reopen it")
QUIT_WIN = ("从系统托盘完全退出并重开微信", "Quit WeChat from the system tray and reopen it")
PROXY = "127.0.0.1 8899"
GEAR = join_text(
    (
        "本人登录前，在登录窗口齿轮设置 HTTP 代理。登录后的设置里没有此项。",
        "Before signing in yourself, use the login window gear to set the HTTP proxy. "
        "Settings after login has no such option.",
    ),
    PROXY,
)
PLAY = (
    "本人登录后播放一条视频并核对结果。",
    "Sign in yourself, play a video and check the result.",
)
PANEL = join_text(("在面板选取下载", "Select downloads in the dashboard"), "http://127.0.0.1:8080")
LINUX_PROXY = [
    (
        "在另一个终端进入仓库，按 Linux 指南第 5 步更改 Flatpak 设置。",
        "In another terminal enter the repository. Apply the Flatpak settings in step 5 "
        "of the Linux guide.",
    ),
    "scripts/run-wechat-proxied.sh --persist",
    join_text(
        (
            "从托盘退出重开，本人登录，在「设置 → 通用设置 → 网络代理」设 HTTP 代理",
            "Quit from the tray, reopen, sign in yourself and set the HTTP proxy under "
            "Settings → General → Network proxy",
        ),
        PROXY,
    ),
]
CAPTURE_WARNING = (
    "设置会一直生效。capture 存下第一个视频后会自动停止。wx-dlh 没有运行时，微信打不开视频号。",
    "The settings stay in effect. capture stops automatically after saving the first "
    "video. When wx-dlh is not running, WeChat cannot open Channels.",
)
LINUX_OFF = [
    (
        "恢复直连会清除这个微信的全部用户级 Flatpak 设置，包括你自己加的。",
        "Restoring direct access clears all user-level Flatpak settings for this WeChat "
        "app, including your own.",
    ),
    "scripts/run-wechat-proxied.sh --reset",
    (
        "在微信的「设置 → 通用设置 → 网络代理」里关闭代理并重启微信。",
        "Under Settings → General → Network proxy, turn the proxy off in WeChat and restart it.",
    ),
]
GATEWAY = [
    *CHECKOUT,
    join_text(
        (
            "确认 8899、8080 空闲。本人下载官方 x86 deb 包并核对 SHA-256。",
            "Check that 8899 and 8080 are free. Obtain the official x86 deb yourself and "
            "verify its SHA-256.",
        ),
        LINUX_WECHAT,
        "sha256sum",
    ),
    (
        "仅在自己的终端按指南第 3 步参数块填写，保存并复用 COMPOSE_PROJECT_NAME，"
        "再启动。镜像只留本机。",
        "Enter parameters only in your terminal using the block in step 3. Save and "
        "reuse COMPOSE_PROJECT_NAME. Start locally and keep the image private.",
    ),
    "bash scripts/gateway.sh",
    join_text(
        (
            "扫码前在登录窗口齿轮设置 HTTP 代理并保存",
            "Use the login window gear to set and save the HTTP proxy before scanning",
        ),
        "proxy 8899",
    ),
    (
        "先按指南核对微信只连接代理，再由本人扫码登录并播放。其他电脑微信预计会下线。",
        "Before scanning, check that WeChat connects only to the proxy as in the guide. "
        "Scan and sign in yourself, then play a video. Expect other computer logins to end.",
    ),
    PANEL,
    (
        "在同一登录窗口齿轮关闭代理，按 Ctrl-C 停机，保留数据卷。",
        "Use the same login window gear to turn off the proxy. Stop with Ctrl-C to retain volumes.",
    ),
]


def turn_off(quit_step):
    return (
        f"用完后再{quit_step[0]}，在同一齿轮关闭代理，再登录。",
        f"When done, repeat this step ({quit_step[1]}), turn off the proxy at the same gear "
        "and sign in again.",
    )


def summary(verified, pending, uncertain, manual, link):
    def entries(items):
        return join_text(*items, sep=" · ") if items else "—"

    return [
        STOP,
        join_text(("已核实", "Verified"), entries(verified)),
        join_text(("未完成", "Not done"), entries(pending)),
        join_text(("无法核实", "Cannot be verified"), entries(uncertain)),
        RESUME,
        *manual,
        link,
    ]


def screen_case(h, number, answers, reads, lines, code=1, result=None, bootstrap=False):
    events = [h.system, h.cpu, str(number)]
    events.extend(
        "interrupt" if isinstance(r, KeyboardInterrupt) else "-".join(filter(None, r))
        for r in reads
    )
    events.extend(
        type(a).__name__ if isinstance(a, BaseException) else a.strip() or "empty" for a in answers
    )
    if not reads and not answers:
        events.append(h.model if number == 6 else "stop" if code else "ready")
    if result is not None:
        events.append(type(result).__name__ if isinstance(result, BaseException) else str(result))
    if bootstrap:
        events.append("from-script")
    if result in (-2, 130) or any(
        isinstance(item, KeyboardInterrupt) for item in (*answers, *reads, result)
    ):
        code = 130
    return pytest.param(
        h, number, answers, reads, result, bootstrap, code, [CHOOSE, *lines], id="-".join(events)
    )


def ca_cases(system, number, target, later, prior, intro, effect, command, finish):
    h = host(system, "arm64" if system == "macos" else "x64")
    link = guide_link(number)
    start = [join_text(READY, ""), link, MANUAL]
    prefix = ["y"] if number in (3, 4) else []
    initial = (REPO, BUILD, CREATE, USERS) if number == 3 else prior
    recheck = RECHECK[:1] if system == "windows" else RECHECK
    new, missing = ("new", ""), ("missing", "same")
    unreadable, absent = ("unknown", ""), ("no_cert", "")
    mismatch, unknown = ("mismatch", "same"), ("unknown", "same")
    trusted, untrusted = ("match", "same"), ("untrusted", "same")

    def done(answers, reads, lines, result=None, bootstrap=False):
        screen = [*start, *([] if bootstrap else intro), *lines, *finish]
        return screen_case(h, number, answers, reads, screen, 0, result, bootstrap)

    def stop(answers, reads, lines, verified, pending, uncertain, manual, result=None):
        tail = summary(verified, (*pending, later), uncertain, manual, link)
        screen = [*start, *intro, *lines, *tail]
        return screen_case(h, number, answers, reads, screen, result=result)

    yield done(prefix, [trusted], [TRUSTED])
    unverified = host(system, "x64", model="intel") if system == "macos" else host(system, "arm64")
    steps = [join_text(UNTESTED, ""), link, MANUAL, *intro, TRUSTED, *finish]
    yield screen_case(unverified, number, prefix, [trusted], steps, 0)
    if number in (1, 2):
        yield done(prefix, [trusted], [TRUSTED], bootstrap=True)
    if number == 3:
        yield done(["n"], [], [])
        for answer in (EOFError(), KeyboardInterrupt()):
            yield stop([answer], [], [], (), (), initial, [LOCAL_CA])
    if number == 4:
        for answer in ("n", "", EOFError(), KeyboardInterrupt()):
            yield stop([answer], [], [], (), (CONTAINER,), prior, COMPOSE)
        yield stop(prefix, [absent], [NO_CERT], (), (CONTAINER,), prior, recheck)
    for state, reason in (
        (unreadable, [UNSAFE]),
        (("mismatch", ""), [MISMATCH]),
        (KeyboardInterrupt(), []),
    ):
        yield stop(prefix, [state], reason, (), (), (*initial, STATE), recheck)
    for state, reason in ((mismatch, MISMATCH), (unknown, UNSAFE)):
        yield stop(prefix, [state], [reason], (PAIR,), (), (*prior, STATE), recheck)
    if system == "macos":
        yield stop(prefix, [untrusted], [UNTRUSTED], (PAIR,), (), (*prior, STATE), recheck)
    if number == 1:
        yield stop(
            [],
            [trusted],
            [TRUSTED, NO_COMMAND],
            (PAIR, LOGIN),
            (INSTALL_TOOL,),
            (),
            recheck,
            "not-found",
        )

    for first in [missing] if number == 4 else [new, missing]:
        pair = () if first == new else (PAIR,)
        changes = (CREATE, target) if first == new else (target,)
        offer = [CREATE if first == new else EXISTING, effect, *command]
        refusals = ("no", "", "ok", "ye", "yep", "yes please", EOFError(), KeyboardInterrupt())
        if number == 1:
            fallback = [MAC_CA, OR, LOCAL_CA]
            yield stop(
                [], [first], [NO_COMMAND], pair, (INSTALL_TOOL, *changes), (), fallback, "not-found"
            )
            questions = [join_text(change, CONFIRM) for change in changes]
            for index in range(len(questions)):
                for answer in refusals:
                    yield stop(
                        ["y"] * index + [answer],
                        [first],
                        offer + questions[: index + 1],
                        pair,
                        changes,
                        (),
                        command,
                    )
            dialogue = offer + questions
            answers = [" Y ", "yes"] if first == new else ["yes"]
            reads = [first, first]
            result = 0
            for failure in (
                3,
                -2,
                130,
                KeyboardInterrupt(),
                subprocess.SubprocessError(PRIVATE),
                trust.TrustError(PRIVATE),
            ):
                reason = [FAILED] if failure == 3 else []
                yield stop(
                    answers, reads, [*dialogue, *reason], pair, (), changes, command, failure
                )
            yield stop(
                answers, reads, [*dialogue, LAUNCH], pair, changes, (), command, OSError(PRIVATE)
            )
            yield stop(
                answers,
                reads,
                [*dialogue, LAUNCH],
                pair,
                (INSTALL_TOOL, *changes),
                (),
                fallback,
                FileNotFoundError(PRIVATE),
            )
            # A change between consent and execution always stops before the write.
            for check, verified, pending, uncertain in [
                (trusted, (PAIR, LOGIN), (), ()),
                (unknown, (PAIR,), (LOGIN,), (STATE,)),
                (mismatch, (PAIR,), (LOGIN,), (STATE,)),
                (untrusted, (PAIR,), (LOGIN,), (STATE,)),
                (unreadable, (), changes, (STATE,)),
            ]:
                yield stop(
                    answers,
                    [first, check],
                    [*dialogue, MISMATCH],
                    verified,
                    pending,
                    uncertain,
                    command,
                )
            yield stop(
                answers, [first, KeyboardInterrupt()], dialogue, (), changes, (STATE,), command
            )
            if first == new:
                yield stop(
                    answers, [first, missing], [*dialogue, MISMATCH], (PAIR,), (LOGIN,), (), command
                )
            else:
                yield stop(
                    answers, [first, new], [*dialogue, MISMATCH], (), (CREATE, LOGIN), (), command
                )
                for changed in (("missing", "other"), ("match", "other")):
                    yield stop(
                        answers,
                        [first, changed],
                        [*dialogue, MISMATCH],
                        (),
                        (LOGIN,),
                        (STATE,),
                        command,
                    )
        else:
            dialogue = [*offer, CHECK_NOW]
            answers = [*prefix, "yes"]
            reads = [first]
            result = None
            for answer in refusals:
                yield stop(
                    [*prefix, answer],
                    reads,
                    dialogue,
                    pair,
                    (READBACK,),
                    (*prior, *changes),
                    command,
                )

        yield done(answers, [*reads, trusted], [*dialogue, TRUSTED], result)
        uncertain = (*initial, target, STATE) if first == missing else (*prior, *changes, STATE)
        # Last read, stop reason, verified, not done, uncertain.
        cases = [
            (missing, [NO_MATCH], (PAIR,), (target,), prior),
            (mismatch, [MISMATCH], (PAIR,), (), (*prior, target, STATE)),
            (unknown, [UNSAFE], (PAIR,), (), (*prior, target, STATE)),
            (unreadable, [UNSAFE], (), (), uncertain),
            (("mismatch", ""), [MISMATCH], (), (), uncertain),
            (KeyboardInterrupt(), [], (), (), uncertain),
        ]
        if number == 4:
            cases.append((absent, [NO_CERT], (), (target,), prior))
        else:
            reason = NOT_CREATED if first == new else MISMATCH
            cases.append((new, [reason], (), (CREATE, target), prior))
        if system == "macos":
            cases.append((untrusted, [UNTRUSTED], (PAIR,), (), (*prior, target)))
        if first == missing:
            cases.append((("match", "other"), [MISMATCH], (), (), uncertain))
        for state, reason, verified, pending, unknown_steps in cases:
            yield stop(
                answers,
                [*reads, state],
                [*dialogue, *reason],
                verified,
                pending,
                unknown_steps,
                command,
                result,
            )


def stop_cases():
    mac = [QUIT_MAC, GEAR, PLAY]
    windows = [QUIT_WIN, GEAR, PLAY]
    linux = [*LINUX_PROXY, PLAY]
    down = [PANEL, "docker compose down"]
    install = [TOOL_INSTALL, "wx-dlh --version"]
    yield from ca_cases(
        "macos",
        1,
        LOGIN,
        NATIVE,
        (),
        [join_text(INSTALL, ""), *install],
        AUTHORIZE,
        [MAC_CA],
        [START, "mkdir -p ~/wx-dlh && cd ~/wx-dlh", "wx-dlh capture", *mac, turn_off(QUIT_MAC)],
    )
    yield from ca_cases(
        "windows",
        2,
        ROOT_STORE,
        NATIVE,
        (),
        [join_text(INSTALL, "PowerShell"), *install],
        ADMIN,
        [SYSTEM_CA],
        [
            START,
            r"mkdir -Force ~\wx-dlh; cd ~\wx-dlh",
            "wx-dlh capture",
            *windows,
            turn_off(QUIT_WIN),
        ],
    )
    yield from ca_cases(
        "linux",
        3,
        ANCHOR,
        LINUX,
        (REPO, BUILD, USERS),
        LINUX_START,
        OPTIONAL_STORE,
        [SYSTEM_CA, OR, LOCAL_CA + " --system"],
        [START, ".venv/bin/python -m wx_dlh capture", *linux, CAPTURE_WARNING, *LINUX_OFF],
    )
    compose = [*CHECKOUT, *DOCKER_START, COMPOSE_CHECK]
    yield from ca_cases(
        "macos",
        4,
        CONTAINER,
        DOCKER,
        (REPO, CONTAINERS),
        compose,
        AUTHORIZE,
        ["scripts/trust-ca.sh"],
        [*mac, *down, turn_off(QUIT_MAC)],
    )
    yield from ca_cases(
        "windows",
        4,
        CONTAINER,
        DOCKER,
        (REPO, CONTAINERS),
        compose,
        ADMIN,
        [WINDOWS_CA],
        [*windows, *down, turn_off(QUIT_WIN)],
    )
    for cpu, group in (("x64", LINUX_DOCKER), ("arm64", UNTESTED)):
        yield screen_case(
            host("linux", cpu),
            4,
            [],
            [],
            [
                join_text(group, ""),
                guide_link(4),
                MANUAL,
                *CHECKOUT,
                "mkdir -p ~/.config/wx-dlh/ca captures downloads processed",
                *DOCKER_START,
                "scripts/trust-ca.sh",
                *linux,
                *down,
                (
                    "设置会一直生效。wx-dlh 没有运行时，微信打不开视频号。",
                    "The settings stay in effect. When wx-dlh is not running, "
                    "WeChat cannot open Channels.",
                ),
                *LINUX_OFF,
            ],
            0,
        )
    yield screen_case(host(), 5, [], [], [join_text(READY, ""), guide_link(5), MANUAL, *GATEWAY], 0)
    m5 = host("macos", "arm64")
    m5.items.clear()
    yield screen_case(m5, 6, [], [], [join_text(READY, ""), guide_link(6)], 0)

    solve = (
        "按指南补齐或核实以上条件，释放占用的端口后重查。",
        "Use the guide to resolve missing or unknown requirements. Free any busy ports "
        "and recheck.",
    )
    uv = f"{UV_HELP} {PYTHON_HELP}"
    engine = "https://docs.docker.com/engine/install/"
    desktop = "https://docs.docker.com/desktop/"
    no_git = ("git 缺失", "git missing")
    no_git_xauth = ("git 缺失, xauth 缺失", "git missing, xauth missing")
    brew = [solve, WECHAT, uv, "https://brew.sh/"]
    no_app = {"wechat": "missing"}
    for number, system, items, reason, advice in (
        (1, "macos", {"uv": "missing"}, ("uv 缺失", "uv missing"), brew),
        (1, "macos", {"uv": "unknown"}, ("uv 未知", "uv unknown"), brew),
        (1, "macos", no_app, MAC_MISSING, [solve, WECHAT, uv]),
        (
            2,
            "windows",
            {"certutil": "missing"},
            ("certutil 缺失", "certutil missing"),
            [solve, WECHAT, uv],
        ),
        (2, "windows", no_app, WINDOWS_MISSING, [solve, WECHAT, uv]),
        (3, "linux", {"make": "missing"}, ("make 缺失", "make missing"), [solve, LINUX_WECHAT, uv]),
        (3, "linux", no_app, join_text(LINUX_MISSING, FLATPAK_ONLY), [solve, LINUX_WECHAT, uv]),
        (4, "linux", {"git": "missing"}, no_git, [solve, LINUX_WECHAT, engine]),
        (4, "macos", {"git": "missing", "uv": "unknown"}, no_git, [solve, WECHAT, desktop]),
        (4, "windows", {"git": "missing"}, no_git, [solve, WECHAT, desktop]),
        (5, "linux", {"git": "missing", "xauth": "missing"}, no_git_xauth, [solve, engine]),
        (6, "macos", {"model": "unknown"}, ("Apple M5 未知", "Apple M5 unknown"), []),
    ):
        h = host(system, "arm64" if system == "macos" else "x64", **items)
        link = guide_link(number)
        tail = summary((), (NAMES[number - 1],), (), [], link)
        yield screen_case(h, number, [], [], [join_text(NEEDS, reason), link, *advice, *tail])
    wrong_systems = {
        1: ("windows", "linux"),
        2: ("macos", "linux"),
        3: ("macos", "windows"),
        4: (),
        5: ("macos", "windows"),
        6: ("windows", "linux"),
    }
    for number, name in enumerate(NAMES, 1):
        link = guide_link(number)
        tail = summary((), (name,), (), [], link)
        for system in ("unknown", "wsl", *wrong_systems[number]):
            if system == "wsl" and number in (2, 4):
                status = join_text(NEEDS, POWERSHELL)
            else:
                status = join_text(UNSUPPORTED, WRONG_OS)
            yield screen_case(setup.Host(system), number, [], [], [status, link, *tail])
    yield screen_case(
        host("macos", "arm64", model="apple"),
        6,
        [],
        [],
        [
            join_text(UNSUPPORTED, WRONG_MODEL),
            guide_link(6),
            *summary((), (NAMES[5],), (), [], guide_link(6)),
        ],
    )


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize(
    "h,number,answers,reads,result,bootstrapped,code,expected", list(stop_cases())
)
def test_stop_lists(
    terminal, monkeypatch, lang, h, number, answers, reads, result, bootstrapped, code, expected
):
    states = list(reads)
    writes = []

    def check(system, docker):
        assert system == h.system and docker == (number == 4)
        assert states, f"unexpected certificate({system!r}, {docker!r})"
        state = states.pop(0)
        if isinstance(state, KeyboardInterrupt):
            raise state
        return state

    def run(argv, *, stdin, errors):
        assert errors == "replace"
        assert number == 1 and argv == ["wx-dlh", "ca", "--install"]
        assert stdin == subprocess.DEVNULL and not writes and states == reads[2:]
        writes.append(argv)
        if isinstance(result, BaseException):
            raise result
        return subprocess.CompletedProcess(argv, result, PRIVATE, PRIVATE)

    if bootstrapped:
        monkeypatch.setenv("WX_DLH_BOOTSTRAP", "1")
    if result == "not-found":
        fake_which(monkeypatch, "wx-dlh", missing=True)
    if result not in (None, "not-found"):
        monkeypatch.setattr(trust, "run_default", run)
    monkeypatch.setattr(setup, "certificate", check)
    status, out = terminal(h, str(number), *answers, lang=lang)
    assert status == code and not states
    assert len(writes) == int(result not in (None, "not-found"))
    assert_screen(out, lang, expected)


def test_mac_rerun(terminal, monkeypatch):
    writes = []

    def run(argv, *, stdin, errors):
        assert errors == "replace"
        writes.append(argv)
        return subprocess.CompletedProcess(argv, 0, PRIVATE, PRIVATE)

    monkeypatch.setattr(trust, "run_default", run)
    monkeypatch.setattr(
        setup, "certificate", lambda *a: ("match", "same") if writes else ("new", "")
    )
    h = host("macos", "arm64")
    assert terminal(h, "1", "y", "y")[0] == 0
    assert terminal(h, "1")[0] == 0
    assert writes == [["wx-dlh", "ca", "--install"]]


@pytest.fixture(scope="module")
def certificates():
    from mitmproxy.certs import Cert, create_ca

    return [Cert(create_ca("test", "mitmproxy", ca.KEY_SIZE)[1]).to_pem() for _ in range(2)]


@pytest.fixture
def files(tmp_path, monkeypatch, certificates):
    monkeypatch.setattr(setup, "local_pair", LOCAL_PAIR)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    for key in ("XDG_CONFIG_HOME", "WX_DLH_CA_DIR", "WX_DLH_CA_HOST_DIR"):
        monkeypatch.delenv(key, raising=False)
    directory = tmp_path / ".config/wx-dlh/ca"
    directory.mkdir(parents=True)
    ca.cert_path(directory).write_bytes(certificates[0])
    ca.key_path(directory).touch()

    # Pin metadata on the simulated Mac, including when the suite runs as root.
    lstat = Path.lstat

    def owned(path):
        info = lstat(path)
        return SimpleNamespace(st_uid=1000, st_mode=info.st_mode & ~0o022)

    monkeypatch.setattr(Path, "lstat", owned)
    return directory


@pytest.fixture
def anchors(files, monkeypatch):
    directory = files.parent / "anchors"
    directory.mkdir()
    monkeypatch.setattr(trust, "ANCHOR_DIRS", [(str(directory), "update-ca-trust")])
    fake_which(monkeypatch, "update-ca-trust")
    return directory


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("generated", [False, True])
def test_linux_first_install(files, terminal, anchors, lang, generated):
    public = ca.cert_path(files)
    pem, fingerprint = public.read_bytes(), ca.fingerprint(public)
    public.unlink()
    ca.key_path(files).unlink()

    def complete():
        if generated:
            public.write_bytes(pem)
            ca.key_path(files).touch()
            (anchors / "wx-dlh-ca.crt").write_bytes(pem)
        return "y"

    assert setup.certificate("linux", False) == ("new", "")
    code, out = terminal(host(), "3", "yes", complete, lang=lang)
    expected = ("match", fingerprint) if generated else ("new", "")
    assert setup.certificate("linux", False) == expected
    assert code == (0 if generated else 1)
    assert localized(TRUSTED if generated else NOT_CREATED, lang) in out.splitlines()


@pytest.mark.parametrize(
    "kind",
    [
        "legacy",
        "legacy link",
        "extra file",
        "no key",
        "no cert",
        "env",
        "dotenv",
        "dotenv directory",
        "key link",
        "key directory",
        "public directory",
        "file for folder",
    ],
)
def test_untrusted_source(files, monkeypatch, kind):
    key, public = ca.key_path(files), ca.cert_path(files)
    legacy = files.parent.parent / "wxclip"
    if kind in ("legacy", "legacy link", "extra file"):
        key.unlink()
        public.unlink()
        if kind == "legacy":
            (legacy / "ca").mkdir(parents=True)
        elif kind == "legacy link":
            legacy.symlink_to(files, target_is_directory=True)
        else:
            (files / "leftover").touch()
    elif kind == "env":
        monkeypatch.setenv("WX_DLH_CA_DIR", PRIVATE)
    elif kind == "dotenv":
        Path(".env").write_text(f"XDG_CONFIG_HOME={PRIVATE}")
        monkeypatch.setattr(config, "read_dotenv", READ_DOTENV)
    elif kind == "dotenv directory":
        Path(".env").mkdir()
    elif kind == "file for folder":
        files.rename(files.with_name("old"))
        files.touch()
        files.chmod(0o700)
    elif kind in ("no cert", "public directory"):
        public.unlink()
        if kind == "public directory":
            public.mkdir()
    else:
        key.unlink()
        if kind == "key directory":
            key.mkdir()
        elif kind == "key link":
            key.symlink_to(public)
    if kind in ("no key", "no cert"):
        monkeypatch.setattr(Path, "iterdir", unexpected)
    with pytest.raises(trust.TrustError):
        setup.local_pair("macos", False)
    assert setup.certificate("macos", False) == ("unknown", "")


@pytest.mark.parametrize("docker", [False, True])
@pytest.mark.parametrize("system", ["macos", "windows", "linux"])
@pytest.mark.parametrize("state", ["match", "missing", "mismatch", "unknown"])
def test_store_read_only(files, anchors, certificates, monkeypatch, capsys, system, docker, state):
    cert = ca.cert_path(files)
    fingerprint = ca.fingerprint(cert)
    assert fingerprint
    if system == "linux":
        if state != "missing":
            contents = {"match": certificates[0], "mismatch": certificates[1], "unknown": b""}
            (anchors / "wx-dlh-ca.crt").write_bytes(contents[state])
    else:
        sha = ca.fingerprint(cert, "sha1", sep="")
        if system == "windows":
            absent = (trust.CRYPT_E_NOT_FOUND, "")
            lookup = f"certutil -store Root {sha}"
            name = "certutil -store Root mitmproxy"
            commands = {}
            tool = "certutil"
            found = f"Cert Hash(sha1): {sha.lower()}"
        else:
            absent = (trust.MACOS_NOT_FOUND, "")
            login = "/Users/name/Library/Keychains/login.keychain-db"
            lookup = f"security find-certificate -a -Z {login}"
            name = f"security find-certificate -Z -c mitmproxy {login}"
            commands = {"security login-keychain": f'    "{login}"\n'}
            tool = "security"
            found = f"SHA-256 hash: {fingerprint.replace(':', '')}\nSHA-1 hash: {sha}"
        fake_which(monkeypatch, tool)
        commands[lookup] = {
            "missing": absent,
            "unknown": (1, PRIVATE),
            "match": found,
            "mismatch": absent,
        }[state]
        if state in ("missing", "mismatch"):
            commands[name] = "another" if state == "mismatch" else absent
        if system == "macos" and state == "match":
            commands[("security", "verify-cert", "-c", str(cert))] = ""
        calls = fake_commands(monkeypatch, commands)
        if state == "unknown":
            fingerprint = ""
    assert setup.certificate(system, docker) == (state, fingerprint)
    assert capsys.readouterr() == ("", "")
    if system != "linux":
        assert calls == list(commands)


@pytest.mark.parametrize("docker", [False, True])
@pytest.mark.parametrize("present", [True, False])
def test_legacy_anchor(files, anchors, certificates, docker, present):
    (anchors / "wxclip-ca.crt").write_bytes(certificates[0])
    if present:
        (anchors / "wx-dlh-ca.crt").write_bytes(certificates[0])
    fingerprint = ca.fingerprint(ca.cert_path(files))
    assert setup.certificate("linux", docker) == ("match", fingerprint)
    (anchors / "wxclip-ca.crt").write_bytes(certificates[1])
    assert setup.certificate("linux", docker) == ("mismatch", fingerprint)


def interrupt_output(monkeypatch, line):
    write = sys.stdout.write

    def interrupt(text):
        if text == line:
            raise KeyboardInterrupt
        return write(text)

    monkeypatch.setattr(sys.stdout, "write", interrupt)


def test_interrupt_before_manual_steps(terminal, monkeypatch):
    interrupt_output(monkeypatch, MANUAL[1])
    code, out = terminal(host(), "5")
    assert code == 130
    link = guide_link(5)
    assert_screen(out, "en", [CHOOSE, join_text(READY, ""), link, *summary((), (), (), [], link)])


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("interrupt", [False, True])
def test_mac_certificate_replaced_before_install(
    files, certificates, terminal, monkeypatch, lang, interrupt
):
    absent = (trust.MACOS_NOT_FOUND, "")
    commands = {
        "security login-keychain": '"login"',
        "security find-certificate -a -Z login": absent,
        "security find-certificate -Z -c mitmproxy login": absent,
    }
    calls = fake_commands(monkeypatch, commands)
    fake_which(monkeypatch, "security", "wx-dlh")

    def replace():
        assert calls == list(commands)
        ca.cert_path(files).write_bytes(certificates[1])
        if interrupt:
            interrupt_output(monkeypatch, localized(MISMATCH, lang))
        return "yes"

    code, out = terminal(host("macos", "arm64"), "1", replace, lang=lang)
    assert code == (130 if interrupt else 1) and calls == list(commands) * 2
    link = guide_link(1)
    assert_screen(
        out,
        lang,
        [
            CHOOSE,
            join_text(READY, ""),
            link,
            MANUAL,
            join_text(INSTALL, ""),
            TOOL_INSTALL,
            "wx-dlh --version",
            EXISTING,
            AUTHORIZE,
            MAC_CA,
            join_text(LOGIN, CONFIRM),
            *([] if interrupt else [MISMATCH]),
            *summary((), (LOGIN, NATIVE), (STATE,), [MAC_CA], link),
        ],
    )


@pytest.fixture
def bootstrap(tmp_path):
    # Deliberately no inherited PATH, user configuration or real download/install tools.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("sh", "unlink", "ls"):
        (bindir / name).symlink_to(WHICH(name))
    bash = WHICH("bash")

    def executable(name, body):
        path = tmp_path / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o700)

    executable(
        "bin/mktemp",
        r"""
[ "$#" = 1 ] && [ "$1" = "$TMPDIR/wx-dlh.XXXXXXXX" ] || exit 9
[ "$FAIL" != mktemp ] || exit 17
case $(umask) in 077|0077) ;; *) exit 20 ;; esac
file="$TMPDIR/wx-dlh.12345678"
(set -C; : > "$file") || exit 1
echo "$file"
""",
    )
    executable(
        "bin/rm",
        r"""
[ "$#" = 3 ] && [ "$1" = -f ] && [ "$2" = -- ] && [ "$3" = "$TMPDIR/wx-dlh.12345678" ] || exit 9
if [ "$FAIL" = remove ] && [ ! -f "$HOME/retry" ]; then
    : > "$HOME/retry"
    exit 22
fi
[ -f "$3" ] || echo "duplicate removal" >> "$HOME/events"
exec "$HOME/bin/unlink" "$3"
""",
    )
    executable(
        "bin/python3",
        '[ "$*" = "--version" ] || exit 9\necho python >> "$HOME/events"\n'
        '[ "$FAIL" != broken ] || exit 18\necho "${PYTHON_VERSION-Python 3.11.2}"\n',
    )
    executable("bin/xcode-select", 'echo private >&2\n[ "$*" = "-p" ] && [ "$FAIL" != broken ]\n')
    executable(
        "bin/curl",
        r"""
echo curl >> "$HOME/events"
[ "$1" = "-fsSL" ] && [ "$2" = "https://astral.sh/uv/install.sh" ] &&
    [ "$3" = "-o" ] && [ "$#" = 4 ] || exit 10
[ -f "$4" ] && [ ! -L "$4" ] || exit 19
case $(ls -ld "$4") in -rw-------*) ;; *) exit 20 ;; esac
[ "$FAIL" != interrupt ] || { kill -INT "$PPID"; exit 0; }
[ "$FAIL" != curl ] || exit 28
printf '%s\n' 'echo "astral $UV_NO_MODIFY_PATH" >> "$HOME/events"' \
    '[ "$FAIL" != astral ] || exit 12' \
    '[ "$FAIL" = locate ] || "$HOME/create-uv"' > "$4"
""",
    )
    new = tmp_path / ".local/bin"
    new.mkdir(parents=True)
    tool = tmp_path / "tool bin"
    tool.mkdir()
    # sh built-ins only, even the fake installer cannot start anything on the host.
    executable(
        "create-uv",
        r"""
exec "$HOME/bin/link" "$HOME/fake-uv" "$HOME/.local/bin/uv"
""",
    )
    (bindir / "link").symlink_to(WHICH("ln"))
    executable(
        "fake-uv",
        r"""
[ "$UV_PYTHON_DOWNLOADS" = manual ] || exit 11
echo "uv $*" >> "$HOME/events"
case "$*" in
  "--version") [ "$FAIL" != uv ] || exit 21; echo "${UV_VERSION-uv 0.8.5}" >&2 ;;
  "tool dir --bin")
    echo private >&2
    [ "$FAIL" != dir ] || exit 25
    [ "$FAIL" != uv-gone ] || "$HOME/bin/unlink" "$HOME/bin/uv"
    echo "${TOOL_DIR-$HOME/tool bin}" ;;
  "python find --no-python-downloads 3.12")
    [ "$FAIL" != find ] || exit 24
    if [ -f "$HOME/py" ]; then
        [ "$FAIL" != recheck ] || { echo private >&2; exit 26; }
        [ -z "$FIND_WARNING" ] || echo "$FIND_WARNING" >&2
        echo "${PYTHON_PATH-$HOME/py}"
    else
        echo "${MISSING-error: No interpreter found for Python 3.12}" >&2
        exit 2
    fi ;;
  "python install 3.12") [ "$FAIL" != python ] || exit 23; : > "$HOME/py" ;;
  "tool install --python 3.12 "*)
    [ "$#" = 5 ] && [ "$5" = "$ARCHIVE" ] || exit 44
    [ "$FAIL" != project ] || exit 13
    [ "$FAIL" != missing-app ] || exit 0
    "$HOME/bin/link" "$HOME/fake-app" "$HOME/tool bin/wx-dlh" ;;
  *) exit 91 ;;
esac
""",
    )
    executable(
        "fake-app",
        r"""
echo "app $*" >> "$HOME/events"
case "$*" in
  "--version") echo "${APP_VERSION-wx-dlh 1.0.0}" >&2 ;;
  "setup --help")
    [ "$FAIL" != old ] || exit 15
    echo "${APP_HELP-usage: wx-dlh setup [--check] [--lang]}" >&2 ;;
  "setup")
    [ "$WX_DLH_BOOTSTRAP" = 1 ] || exit 16
    [ "$answer/$output/$dir" = "original/original/original" ] || exit 27
    exit "$RESULT" ;;
  *) exit 92 ;;
esac
""",
    )

    def run(answers, fail="", result=0, *, placeholder=False, **env):
        log = tmp_path / "events"
        log.write_text("")
        script = ROOT / "scripts/install.sh"
        source = script.read_text()
        assert source.startswith("#!/usr/bin/env bash\n")
        assert "set -u" in source.splitlines()
        if placeholder:
            copy = tmp_path / "install.sh"
            copy.write_text(source.replace("/usr/bin/python3", str(bindir / "python3")))
            script = copy
        done = subprocess.run(
            [bash, str(script)],
            cwd=tmp_path,
            env={
                "HOME": str(tmp_path),
                "PATH": str(bindir),
                "TMPDIR": str(tmp_path),
                "ARCHIVE": ARCHIVE,
                "FAIL": fail,
                "RESULT": str(result),
                "answer": "original",
                "output": "original",
                "dir": "original",
                **env,
            },
            text=True,
            input=answers,
            capture_output=True,
            umask=0o022,
            timeout=5,
        )
        assert not any((tmp_path / name).exists() for name in (".profile", ".zshrc", ".bashrc"))
        assert not list(tmp_path.glob("wx-dlh.*"))
        assert BOOT_STOP not in done.stdout
        assert not done.stderr or done.stderr.startswith(BOOT_STOP)
        return done.returncode, done.stdout + done.stderr, log.read_text().splitlines()

    return run


CHECKING = "检查本机命令。Checking local commands.\n"
PYTHON_OK = "python3 --version OK\n"
UV_OK = "uv --version OK\n"
APP_OK = "wx-dlh --version OK\n"
BOOT_STOP = "已停止，请手动核对。Stopped. Check manually. "
REOPEN = "请重开终端。Reopen your terminal. "
PATH_WARNING = "新终端找不到 wx-dlh。A new terminal will not find wx-dlh."
ADD_FOLDER = "请手动把此目录加入 PATH。Add this folder to PATH yourself."
RESTART = "修改后请重开终端。Reopen your terminal after the change."
QUESTION = "同意安装？Install? [y/N]"
ASK_UV = (
    "下载 Astral 安装器并为当前用户安装 uv，不改启动文件。\n"
    "Download from Astral and install uv for this user without editing shell profiles.\n"
    'curl -fsSL https://astral.sh/uv/install.sh -o "{file}"\n'
    'UV_NO_MODIFY_PATH=1 sh "{file}"\n'
    f"{QUESTION} "
)
ASK_PYTHON = (
    "通过 Astral uv 下载并安装用户版 Python 3.12。\n"
    "Download and install Python 3.12 for this user via Astral uv.\n"
    f"uv python install 3.12\n{QUESTION} "
)
ASK_TOOL = (
    "从 GitHub 为当前用户安装 wx-dlh 和所声明的依赖。\n"
    "Install wx-dlh from GitHub and its declared dependencies for this user.\n"
    f"{TOOL_INSTALL}\n{QUESTION} "
)


def path_hint(uv):
    return (
        f"{PATH_WARNING}\n"
        "可手动运行下行命令修改启动文件。Run this yourself to edit your shell profile.\n"
        f'"{uv}" tool update-shell\n{RESTART}\n'
    )


def test_bootstrap_without_curl(bootstrap, tmp_path):
    (tmp_path / "bin/curl").unlink()
    code, out, log = bootstrap("")
    assert code == 1 and log == ["python"]
    assert out == CHECKING + PYTHON_OK + BOOT_STOP + UV_HELP + "\n"


def test_bootstrap_rerun(bootstrap, tmp_path):
    code, out, log = bootstrap(" Y \nyEs\r\nYes\n", result=130)
    assert code == 130, (out, log)
    assert log == [
        "python",
        "curl",
        "astral 1",
        "uv --version",
        "uv tool dir --bin",
        "uv python find --no-python-downloads 3.12",
        "uv python install 3.12",
        "uv python find --no-python-downloads 3.12",
        f"uv tool install --python 3.12 {ARCHIVE}",
        "app --version",
        "app setup --help",
        "app setup",
    ]
    offer = ASK_UV.format(file=tmp_path / "wx-dlh.12345678")
    hint = path_hint(tmp_path / ".local/bin/uv")
    assert out == CHECKING + PYTHON_OK + offer + UV_OK + ASK_PYTHON + ASK_TOOL + APP_OK + hint
    code, out, log = bootstrap("")
    assert code == 0
    assert out == CHECKING + UV_OK + APP_OK + hint
    assert log == [
        "uv --version",
        "uv tool dir --bin",
        "app --version",
        "app setup --help",
        "app setup",
    ]
    code, out, log = bootstrap("", PATH=f"{tmp_path}/tool bin:{tmp_path}/bin")
    assert code == 0 and "uv tool update-shell" not in log
    assert out == CHECKING + UV_OK + APP_OK


def test_bootstrap_path_without_uv(tmp_path, bootstrap):
    (tmp_path / "bin/uv").symlink_to(tmp_path / "fake-uv")
    (tmp_path / "tool bin/wx-dlh").symlink_to(tmp_path / "fake-app")
    code, out, log = bootstrap("", "uv-gone")
    assert code == 0 and log[-1] == "app setup"
    hint = f"{PATH_WARNING}\n{ADD_FOLDER} {tmp_path}/tool bin\n{RESTART}\n"
    assert out == CHECKING + UV_OK + APP_OK + hint


def test_bootstrap_existing_after_uv(tmp_path, bootstrap):
    (tmp_path / "tool bin/wx-dlh").symlink_to(tmp_path / "fake-app")
    code, out, log = bootstrap(
        "yes\n",
        UV_VERSION="uv 0.8.5 (build)",
        APP_VERSION="wx-dlh 1.0.0rc1+local",
        APP_HELP="options:\n  --lang {zh,en}\n  --check",
    )
    assert code == 0
    assert log == [
        "python",
        "curl",
        "astral 1",
        "uv --version",
        "uv tool dir --bin",
        "app --version",
        "app setup --help",
        "app setup",
    ]
    offer = ASK_UV.format(file=tmp_path / "wx-dlh.12345678")
    assert out == CHECKING + PYTHON_OK + offer + UV_OK + APP_OK + path_hint(
        tmp_path / ".local/bin/uv"
    )


@pytest.mark.parametrize("fail,code", [("mktemp", 17), ("interrupt", 130)])
def test_bootstrap_before_installer(bootstrap, tmp_path, fail, code):
    status, out, log = bootstrap("y\ny\ny\n", fail)
    assert status == code
    if fail == "mktemp":
        assert log == ["python"]
        assert out == CHECKING + PYTHON_OK + BOOT_STOP + UV_HELP + "\n"
    else:
        assert log == ["python", "curl"]
        assert out == CHECKING + PYTHON_OK + ASK_UV.format(file=tmp_path / "wx-dlh.12345678")


def test_bootstrap_mac_python(bootstrap, tmp_path):
    offer = ASK_UV.format(file=tmp_path / "wx-dlh.12345678")
    refusal = offer + BOOT_STOP + UV_HELP + "\n"
    code, out, log = bootstrap("n\n", "broken", OSTYPE="darwin23", placeholder=True)
    assert code == 1 and "python" not in log
    assert out == CHECKING + "未找到可用的 Python。No usable Python found.\n" + refusal
    code, out, log = bootstrap("n\n", OSTYPE="darwin23", placeholder=True)
    assert code == 1 and log == ["python"]
    assert out == CHECKING + PYTHON_OK + refusal
    code, out, log = bootstrap("", "broken", OSTYPE="darwin23")
    assert code == 18 and log == ["python"]
    assert out == CHECKING + BOOT_STOP + PYTHON_HELP + "\n"


@pytest.mark.parametrize(
    ("answers", "forbidden", "steps", "url"),
    [
        (a, "curl", "", UV_HELP)
        for a in ("n\n", "ok\n", "yep\n", "ye\n", "yes please\n", "y\\es\n", "\n", "")
    ]
    + [
        ("y\nn\n", "uv python install", UV_OK + ASK_PYTHON, PYTHON_HELP),
        ("y\ny\nno\n", "uv tool install", UV_OK + ASK_PYTHON + ASK_TOOL, PROJECT),
    ],
)
def test_bootstrap_refusal(bootstrap, tmp_path, answers, forbidden, steps, url):
    code, out, log = bootstrap(answers)
    assert code == 1
    assert not any(e.startswith(forbidden) or e.startswith("app") for e in log)
    offer = ASK_UV.format(file=tmp_path / "wx-dlh.12345678")
    assert out == CHECKING + PYTHON_OK + offer + steps + BOOT_STOP + url + "\n"


@pytest.mark.parametrize(
    ("fail", "expected", "steps", "help_text"),
    [
        ("astral", 12, "", UV_HELP),
        ("locate", 1, "", REOPEN + UV_HELP),
        ("curl", 28, "", UV_HELP),
        ("remove", 22, "", UV_HELP),
        ("uv", 21, "", UV_HELP),
        ("dir", 25, UV_OK, UV_HELP),
        ("find", 24, UV_OK, PYTHON_HELP),
        ("python", 23, UV_OK + ASK_PYTHON, PYTHON_HELP),
        ("recheck", 26, UV_OK + ASK_PYTHON, PYTHON_HELP),
        ("project", 13, UV_OK + ASK_PYTHON + ASK_TOOL, PROJECT),
        ("missing-app", 1, UV_OK + ASK_PYTHON + ASK_TOOL, REOPEN + PROJECT),
        ("old", 15, UV_OK + ASK_PYTHON + ASK_TOOL + APP_OK, PROJECT),
    ],
)
def test_bootstrap_failure(bootstrap, tmp_path, fail, expected, steps, help_text):
    code, out, log = bootstrap("y\ny\ny\n", fail)
    assert code == expected, (out, log)
    assert "app setup" not in log
    if fail in ("curl", "astral", "locate", "remove"):
        assert "uv --version" not in log
    if fail == "recheck":
        assert log[-1] == "uv python find --no-python-downloads 3.12"
    offer = ASK_UV.format(file=tmp_path / "wx-dlh.12345678")
    assert out == CHECKING + PYTHON_OK + offer + steps + BOOT_STOP + help_text + "\n"


@pytest.mark.parametrize(
    "key,reply,steps,url,last",
    [
        ("UV_VERSION", value, "", UV_HELP, "uv --version")
        for value in ("", "other 1.0", "uv unknown")
    ]
    + [
        ("TOOL_DIR", value, UV_OK, UV_HELP, "uv tool dir --bin")
        for value in ("", "relative", "/bin\nprivate")
    ]
    + [
        ("APP_VERSION", value, UV_OK, PROJECT, "app --version")
        for value in ("", "uv 1.0", "wx-dlh unknown")
    ]
    + [
        ("APP_HELP", value, UV_OK + APP_OK, PROJECT, "app setup --help")
        for value in ("", "unexpected", "wx-dlh setup --check", "wx-dlh setup --lang")
    ],
)
def test_bootstrap_bad_probe(tmp_path, bootstrap, key, reply, steps, url, last):
    (tmp_path / "bin/uv").symlink_to(tmp_path / "fake-uv")
    (tmp_path / "tool bin/wx-dlh").symlink_to(tmp_path / "fake-app")
    code, out, log = bootstrap("y\ny\ny\n", **{key: reply})
    assert code == 1 and log[-1] == last
    assert out == CHECKING + steps + BOOT_STOP + url + "\n"


@pytest.mark.parametrize("version", ["", "other 3.12", "Python unknown"])
def test_bootstrap_bad_python_version(bootstrap, version):
    code, out, log = bootstrap("y\n", PYTHON_VERSION=version)
    assert code == 1 and log == ["python"]
    assert out == CHECKING + BOOT_STOP + PYTHON_HELP + "\n"


@pytest.mark.parametrize(
    "key,version",
    [
        (
            "PYTHON_VERSION",
            "Python 3.10.14 (39dc8d3c85a7, Aug 27 2026, 10:00:00)\n[PyPy 7.3.17 with GCC 10.2.1]",
        ),
        ("APP_VERSION", "wx-dlh 1.0.1.dev0"),
        ("APP_VERSION", "wx-dlh 1.0.0.post1"),
    ],
)
def test_bootstrap_valid_versions(bootstrap, key, version):
    code, out, log = bootstrap("y\ny\ny\n", **{key: version})
    assert code == 0 and log[-1] == "app setup"
    assert out.startswith(CHECKING + PYTHON_OK)


@pytest.mark.parametrize("installed", [False, True])
def test_bootstrap_python_find_warning(tmp_path, bootstrap, installed):
    (tmp_path / "bin/uv").symlink_to(tmp_path / "fake-uv")
    if installed:
        (tmp_path / "py").touch()
    code, out, log = bootstrap("y\ny\n", FIND_WARNING="warning: Ignoring unknown setting")
    assert code == 0 and log[-1] == "app setup"
    assert ("uv python install 3.12" in log) is not installed
    assert "warning:" not in out


@pytest.mark.parametrize("installed", [False, True])
def test_bootstrap_empty_python_find(tmp_path, bootstrap, installed):
    (tmp_path / "bin/uv").symlink_to(tmp_path / "fake-uv")
    if installed:
        (tmp_path / "py").touch()
    code, out, log = bootstrap("y\ny\n", PYTHON_PATH="", MISSING="No Python 3.12 found")
    assert code == 1 and log[-1] == "uv python find --no-python-downloads 3.12"
    steps = "" if installed else ASK_PYTHON
    assert out == CHECKING + UV_OK + PYTHON_OK + steps + BOOT_STOP + PYTHON_HELP + "\n"


def test_bootstrap_existing(tmp_path, bootstrap):
    (tmp_path / "bin/wx-dlh").symlink_to(tmp_path / "fake-app")
    for fail, status in (("", 0), ("old", 15), ("broken", 0)):
        code, out, log = bootstrap("", fail)
        assert code == status
        assert log[:2] == ["app --version", "app setup --help"]
        assert len(log) == (2 if status else 3)
        assert out == CHECKING + APP_OK + (BOOT_STOP + PROJECT + "\n" if status else "")


def test_powershell_static_only():
    text = (ROOT / "scripts/install.ps1").read_bytes().decode("utf-8")
    expected = (
        "\ufeff"
        rf"""# Run this file in a regular PowerShell window. Do not dot-source it.
$Source = '{ARCHIVE}'
$UvHelp = '{UV_HELP}'
$PythonHelp = '{PYTHON_HELP}'
$Project = '{PROJECT}'
$OriginalPath = $env:PATH
$Downloads = $env:UV_PYTHON_DOWNLOADS
$NoModify = $env:UV_NO_MODIFY_PATH
$Bootstrap = $env:WX_DLH_BOOTSTRAP
$env:UV_PYTHON_DOWNLOADS = 'manual'

function Stop-Bootstrap([int]$Code, [string]$HelpUrl) {{
    Write-Host "{BOOT_STOP}$HelpUrl"
    if ($Code -eq -1073741510) {{ exit 130 }}
    exit $Code
}}

function Find-Application([string]$Name) {{
    foreach ($entry in Get-Command $Name -CommandType Application -All -ErrorAction SilentlyContinue) {{
        if ($entry.Path -notmatch '\\WindowsApps\\' -and $entry.Extension -eq '.exe') {{
            return $entry.Path
        }}
    }}
}}

function Confirm-Install([string]$Description, [string]$HelpUrl) {{
    Write-Host $Description
    $answer = [Console]::ReadLine()
    if ($null -eq $answer -or $answer.Trim() -notin @('y', 'yes')) {{
        Stop-Bootstrap 1 $HelpUrl
    }}
}}

function Invoke-Checked([string]$File, [string[]]$Arguments, [string]$HelpUrl) {{
    $output = if ($Arguments[0] -eq 'tool') {{ & $File @Arguments 2>$null }} else {{ & $File @Arguments 2>&1 }}
    if ($LASTEXITCODE -ne 0) {{ Stop-Bootstrap $LASTEXITCODE $HelpUrl }}
    return ($output -join [Environment]::NewLine).Trim()
}}

function Test-Version([string]$File, [string]$Name, [string]$HelpUrl) {{
    $version = Invoke-Checked $File @('--version') $HelpUrl
    if ($version -notmatch "^$Name [0-9]+\.[0-9]+") {{ Stop-Bootstrap 1 $HelpUrl }}
    Write-Host "$Name --version OK"
}}

function Find-Uv {{
    $file = Find-Application 'uv.exe'
    if (!$file) {{
        foreach ($dir in @($env:UV_INSTALL_DIR, $env:XDG_BIN_HOME, "$HOME\.local\bin")) {{
            if ($dir -and (Test-Path -LiteralPath "$dir\uv.exe" -PathType Leaf)) {{
                $env:PATH = "$dir;$env:PATH"
                $file = (Get-Item -LiteralPath "$dir\uv.exe").FullName
                break
            }}
        }}
    }}
    if ($file) {{ Test-Version $file 'uv' $UvHelp }}
    return $file
}}

function Find-Wizard {{
    $entry = Get-Command 'wx-dlh' -ErrorAction SilentlyContinue
    if ($entry -and ($entry.CommandType -ne 'Application' -or $entry.Extension -ne '.exe')) {{
        Stop-Bootstrap 1 $Project
    }}
    $app = $entry.Path
    if ($Uv) {{
        $dir = Invoke-Checked $Uv @('tool', 'dir', '--bin') $UvHelp
        if (!$dir -or ![IO.Path]::IsPathRooted($dir)) {{ Stop-Bootstrap 1 $UvHelp }}
        $candidate = Join-Path $dir 'wx-dlh.exe'
        if (Test-Path -LiteralPath $candidate) {{
            if ($app -and $app -ne $candidate) {{ Stop-Bootstrap 1 $Project }}
            $app = $candidate
        }}
    }}
    return $app
}}

function Start-Wizard([string]$App) {{
    if (!$App) {{ Stop-Bootstrap 1 "{REOPEN}$Project" }}
    $env:PATH = "$(Split-Path -Parent $App);$env:PATH"
    Test-Version $App 'wx-dlh' $Project
    $usage = Invoke-Checked $App @('setup', '--help') $Project
    if (!$usage.Contains('--check') -or !$usage.Contains('--lang')) {{ Stop-Bootstrap 1 $Project }}
    $wizardPath = $env:PATH
    $env:PATH = $OriginalPath
    if (!(Find-Application 'wx-dlh.exe')) {{
        Write-Host '{PATH_WARNING}'
        if ($Uv) {{
            Write-Host '可手动运行下行命令修改用户 PATH。Run this yourself to edit your user PATH.'
            Write-Host ('& "{{0}}" tool update-shell' -f $Uv.Replace('`', '``').Replace('$', '`$'))
        }} else {{
            Write-Host "{ADD_FOLDER} $(Split-Path -Parent $App)"
        }}
        Write-Host '{RESTART}'
    }}
    $env:PATH = $wizardPath
    $env:WX_DLH_BOOTSTRAP = '1'
    & $App 'setup'
    if ($LASTEXITCODE -eq -1073741510) {{ exit 130 }}
    exit $LASTEXITCODE
}}

function Find-Python {{
    $arguments = @('python', 'find', '--no-python-downloads', '3.12')
    $output = & $Uv @arguments 2>&1
    $code = $LASTEXITCODE
    if ($code -eq 0) {{
        if (!$output) {{ Stop-Bootstrap 1 $PythonHelp }}
        return $true
    }}
    if (($output -join ' ') -match 'No interpreter found|No Python 3\.12') {{ return $false }}
    Stop-Bootstrap $code $PythonHelp
}}

try {{
    Write-Host '{CHECKING.rstrip()}'
    $Uv = Find-Uv
    $App = Find-Wizard
    if ($App) {{ Start-Wizard $App }}
    $Python = Find-Application 'python.exe'
    if ($Python) {{ Test-Version $Python 'Python' $PythonHelp }}
    else {{ Write-Host '未找到 Python 解释器。Python interpreter not found.' }}
    if (!$Uv) {{
        $url = 'https://astral.sh/uv/install.ps1'
        $file = Join-Path ([IO.Path]::GetTempPath()) ("wx-dlh-" + [guid]::NewGuid() + ".ps1")
        $shell = (Get-Process -Id $PID).Path
        Confirm-Install "从 Astral 为当前用户安装 uv，不改配置。Install uv for this user from Astral without profile changes.
Invoke-WebRequest -UseBasicParsing -Uri '$url' -OutFile '$file'
UV_NO_MODIFY_PATH=1
& '$shell' -NoProfile -File '$file'
{QUESTION}" $UvHelp
        $temp = [IO.File]::Open($file, 'CreateNew', 'Write', 'None')
        try {{
            $temp.Dispose()
            Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $file -ErrorAction Stop
            $env:UV_NO_MODIFY_PATH = '1'
            & $shell -NoProfile -File $file
            if ($LASTEXITCODE -ne 0) {{ Stop-Bootstrap $LASTEXITCODE $UvHelp }}
        }} finally {{
            Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue
        }}
        $Uv = Find-Uv
        if (!$Uv) {{ Stop-Bootstrap 1 "{REOPEN}$UvHelp" }}
        $App = Find-Wizard
        if ($App) {{ Start-Wizard $App }}
    }}

    if (!(Find-Python)) {{
        Confirm-Install "通过 Astral uv 为当前用户安装 Python。Install Python for this user via Astral uv.
uv python install 3.12
{QUESTION}" $PythonHelp
        & $Uv python install 3.12
        if ($LASTEXITCODE -ne 0) {{ Stop-Bootstrap $LASTEXITCODE $PythonHelp }}
        if (!(Find-Python)) {{ Stop-Bootstrap $LASTEXITCODE $PythonHelp }}
    }}
    Confirm-Install "从 GitHub 为当前用户安装 wx-dlh 及依赖。Install wx-dlh from GitHub and its dependencies for this user.
uv tool install --python 3.12 ""$Source""
{QUESTION}" $Project
    & $Uv tool install --python 3.12 $Source
    if ($LASTEXITCODE -ne 0) {{ Stop-Bootstrap $LASTEXITCODE $Project }}
    Start-Wizard (Find-Wizard)
}} catch [System.Management.Automation.PipelineStoppedException] {{
    exit 130
}} catch {{
    Write-Host "检查或安装失败，请手动核对。Check or install failed. $UvHelp $Project"
    exit 1
}} finally {{
    $env:PATH = $OriginalPath
    $env:UV_PYTHON_DOWNLOADS = $Downloads
    $env:UV_NO_MODIFY_PATH = $NoModify
    $env:WX_DLH_BOOTSTRAP = $Bootstrap
}}
"""  # noqa: E501
    )
    assert text.splitlines(keepends=True) == expected.splitlines(keepends=True)
    lowered = text.lower()
    for forbidden in ("runas", "sudo", "executionpolicy", "bypass", "invoke-expression"):
        assert forbidden not in lowered
    assert lowered.count("update-shell") == 1
    assert """write-host ('& "{0}" tool update-shell'""" in lowered


@pytest.mark.parametrize("source", ["UV_INSTALL_DIR", "XDG_BIN_HOME"])
def test_bootstrap_custom_bin(tmp_path, bootstrap, source):
    folder = tmp_path / r'uv "$dir"\`'
    folder.mkdir()
    (folder / "uv").symlink_to(tmp_path / "fake-uv")
    (tmp_path / ".local/bin/uv").symlink_to(tmp_path / "fake-uv")
    (tmp_path / "py").touch()
    env = {"UV_INSTALL_DIR": "missing", source: f"./{folder.name}"}
    code, out, events = bootstrap("yes\n", **env)
    assert code == 0 and "curl" not in events and "uv python install 3.12" not in events
    hint = path_hint(rf"{tmp_path}/./uv \"\$dir\"\\\`/uv")
    assert out == CHECKING + UV_OK + PYTHON_OK + ASK_TOOL + APP_OK + hint


@pytest.mark.parametrize("kind", ["conflict", "non-executable", "dangling", "directory"])
def test_bootstrap_conflict(tmp_path, bootstrap, kind):
    (tmp_path / "bin/uv").symlink_to(tmp_path / "fake-uv")
    candidate = tmp_path / "tool bin/wx-dlh"
    if kind == "conflict":
        (tmp_path / "bin/wx-dlh").symlink_to(tmp_path / "fake-app")
        candidate.symlink_to(tmp_path / "fake-uv")
    elif kind == "non-executable":
        candidate.touch()
    elif kind == "dangling":
        candidate.symlink_to(tmp_path / "missing")
    else:
        candidate.mkdir()
    code, out, events = bootstrap("yes\n")
    assert out == CHECKING + UV_OK + BOOT_STOP + PROJECT + "\n"
    assert code == 1 and events == ["uv --version", "uv tool dir --bin"]


def test_unknown_system(machine, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "freebsd")
    monkeypatch.setattr(os, "uname", unexpected)
    windows_language(monkeypatch, unexpected)
    assert main(["setup", "--check"]) == 0
    out, err = capsys.readouterr()
    assert out.count(f"[{UNSUPPORTED[1]}]") == 6
    assert "System unknown" in out and "unknown" in out
    assert "secret" not in out + err


def test_interrupted_probe(monkeypatch, capsys):
    def cancel():
        raise KeyboardInterrupt

    monkeypatch.setattr(setup, "probe", cancel)
    assert main(["setup", "--check"]) == 130
    assert capsys.readouterr().out.splitlines() == [STOP[1]]


@pytest.mark.parametrize(
    ("mode", "owner", "writable", "result"),
    [
        (0o700, 1000, True, "found"),
        (0o755, 1000, True, "missing"),
        (0o700, 1001, True, "missing"),
        (0o700, 1000, False, "missing"),
    ],
)
def test_runtime_directory(monkeypatch, mode, owner, writable, result):
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/private/session")

    def lstat(path):
        assert path == Path("/private/session")
        return SimpleNamespace(st_uid=owner, st_mode=stat.S_IFDIR | mode)

    with monkeypatch.context() as p:
        p.setattr(Path, "lstat", lstat)
        p.setattr(os, "access", lambda path, mode, *, effective_ids: writable)
        assert setup.runtime(1000) == result


@pytest.mark.parametrize("layout", ["empty", "no folder", "unrelated legacy folder"])
def test_new_or_container_ca(files, monkeypatch, layout):
    ca.cert_path(files).unlink()
    ca.key_path(files).unlink()
    if layout == "no folder":
        files.rmdir()
        files.parent.rmdir()
        files.parent.parent.rmdir()
    elif layout == "unrelated legacy folder":
        (files.parent.parent / "wxclip").mkdir()
    for system in ("macos", "windows", "linux"):
        assert setup.certificate(system, True) == ("no_cert", "")
    fake_commands(
        monkeypatch,
        {
            "security login-keychain": '"login~"',
            "security find-certificate -Z -c mitmproxy login~": (trust.MACOS_NOT_FOUND, ""),
            "certutil -store Root mitmproxy": (trust.NTE_NOT_FOUND, ""),
        },
    )
    for system in ("macos", "windows", "linux"):
        assert setup.certificate(system, False) == ("new", "")


@pytest.mark.parametrize("system", ["macos", "windows"])
@pytest.mark.parametrize("with_pair", [True, False])
@pytest.mark.parametrize("result,state", [("another", "mismatch"), ((1, PRIVATE), "unknown")])
def test_store_name_conflict(files, monkeypatch, system, with_pair, result, state):
    cert = ca.cert_path(files)
    fingerprint = ca.fingerprint(cert) if with_pair else ""
    if system == "macos":
        commands = {"security login-keychain": '"login"'}
        if with_pair:
            commands["security find-certificate -a -Z login"] = (trust.MACOS_NOT_FOUND, "")
        commands["security find-certificate -Z -c mitmproxy login"] = result
    else:
        commands = {}
        if with_pair:
            sha = ca.fingerprint(cert, "sha1", sep="")
            commands[f"certutil -store Root {sha}"] = (trust.NTE_NOT_FOUND, "")
        commands["certutil -store Root mitmproxy"] = result
    if not with_pair:
        cert.unlink()
        ca.key_path(files).unlink()
    tool = "security" if system == "macos" else "certutil"
    fake_which(monkeypatch, tool)
    for docker in (False, True) if with_pair else (False,):
        calls = fake_commands(monkeypatch, commands)
        assert setup.certificate(system, docker) == (state, fingerprint)
        assert calls == list(commands)


def test_windows_missing_requires_exact_status(monkeypatch):
    command = "certutil -store Root mitmproxy"
    commands = {}
    fake_commands(monkeypatch, commands)
    for status in (trust.NTE_NOT_FOUND, trust.CRYPT_E_NOT_FOUND):
        commands[command] = (status - (1 << 32), "")
        assert setup.check_name("windows") == "missing"
        for bit in range(32):
            commands[command] = (status ^ (1 << bit), "")
            assert setup.check_name("windows") == "unknown"


@pytest.mark.parametrize("docker", [True, False])
@pytest.mark.parametrize(
    "output,code,state",
    [
        ("Cert Hash(sha1): {other}", 0, "mismatch"),
        ("SHA-1: {other}", 0, "mismatch"),
        ("\xff (SHA-1): {sha}", 0, "match"),
        ("\xff (SHA-1): {lower}", 0, "mismatch"),
        ("Cert Hash(sha1): \xff{sha}", 0, "unknown"),
        ("SHA-1: {sha}\xff", 0, "unknown"),
        ("SHA-1: {other}", 1, "unknown"),
        ("Serial: {other}\nSHA-1: unfinished", 0, "match"),
    ],
)
def test_windows_store_hash(files, monkeypatch, docker, output, code, state):
    cert = ca.cert_path(files)
    fake_which(monkeypatch, "certutil")
    sha = ca.fingerprint(cert, "sha1", sep="")
    other = ca.digest(b"wrong", "sha1")
    text = output.format(other=other, lower=other.lower(), sha=sha.lower())
    result = (code, text.encode("latin-1"))
    fake_commands(monkeypatch, {f"certutil -store Root {sha}": result})
    fingerprint = "" if state == "unknown" else ca.fingerprint(cert)
    assert setup.certificate("windows", docker) == (state, fingerprint)


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("output", ["closed", "gone", "write-only"])
@pytest.mark.parametrize("check", [True, False])
def test_missing_output_is_check_only(machine, monkeypatch, capsys, lang, output, check):
    case, header, groups = next(row.values for row in check_cases() if row.id == "linux-LANG")
    stream = io.TextIOWrapper(io.BytesIO())
    settings = []
    if output == "closed":
        stream.close()
    elif output == "gone":
        stream = None
    else:
        stream = SimpleNamespace(
            write=sys.stdout.write,
            isatty=lambda: False,
            reconfigure=lambda **kw: settings.append(kw),
        )
    with monkeypatch.context() as p:
        check_machine(machine, p, case, lang)
        p.setattr(sys, "stdout", stream)
        assert main(["setup", "--check"] if check else ["setup"]) == 0
    out, error = capsys.readouterr()
    expected = check_screen(header, groups)
    if not check:
        expected.append(AGAIN)
    if output == "write-only":
        assert settings == [{"errors": "replace"}]
        assert not error
        assert_screen(out, lang, expected)
    else:
        assert not out
        assert_screen(error, lang, expected)


@pytest.mark.parametrize(
    "failure,code", [(BrokenPipeError, 1), (ValueError, 1), (KeyboardInterrupt, 130)]
)
def test_broken_output(machine, monkeypatch, capsys, failure, code):
    writes = []

    def fail(text):
        writes.append(text)
        if len(writes) == 1 or failure is ValueError:
            raise failure(PRIVATE)
        raise BrokenPipeError(PRIVATE)

    with monkeypatch.context() as patch:
        patch.setattr(sys.stdout, "write", fail)
        assert main(["setup", "--check", "--lang", "en"]) == code
    assert writes == ["System", STOP[1]]
    assert capsys.readouterr() == ("", "")


def test_broken_output_after_refusal(terminal, monkeypatch):
    write = sys.stdout.write

    def fail_on_stop(text):
        if text == STOP[1]:
            raise BrokenPipeError(PRIVATE)
        return write(text)

    monkeypatch.setattr(sys.stdout, "write", fail_on_stop)
    code, out = terminal(host(), "")
    assert code == 1
    assert_screen(out, "en", [CHOOSE, INVALID])


@pytest.mark.parametrize(
    "data",
    [
        b"<?xml version='1.0'?><plist>",
        b"invalid",
        b"<?xml version='1.0'?><plist><integer>bad</integer></plist>",
        b"<plist><key>a</key></plist>",
        b"<plist><date>bad</date></plist>",
        b"<plist><date>2024Z</date></plist>",
        plistlib.dumps([]),
    ],
)
def test_invalid_mac_plist_still_found(monkeypatch, data):
    def broken(path, mode):
        assert path == MAC_INFO
        return io.BytesIO(data)

    with monkeypatch.context() as p:
        p.setattr(Path, "open", broken)
        assert setup.read(setup.wechat, "macos") == "found"


@pytest.mark.parametrize(
    "data", [b"<plist><dict/></plist>", b"<plist><array/></plist>", b"<plist>"]
)
def test_invalid_mac_system_plist(machine, monkeypatch, capsys, data):
    with monkeypatch.context() as patch:
        check_machine(machine, patch, "mac-m5", "en")
        patch.setattr(setup.platform, "mac_ver", lambda: (plistlib.loads(data)["ProductVersion"],))
        assert main(["setup", "--check"]) == 0
    out, err = capsys.readouterr()
    assert not err and "System macOS · version unknown" in out
    assert "WeChat (standard location) 4.1.15" in out


@pytest.mark.parametrize("bad", ["relative", "/home/test/.var/app/com.tencent.WeChat/data"])
def test_runtime_rejects_invalid_location(monkeypatch, bad):
    monkeypatch.setenv("XDG_RUNTIME_DIR", bad)
    with monkeypatch.context() as p:
        p.setattr(Path, "lstat", unexpected)
        assert setup.runtime(1000) == "missing"


@pytest.mark.parametrize("broken", ["directory", "link", "unsupported"])
@pytest.mark.parametrize("docker", [True, False])
def test_system_anchor_must_be_regular(files, anchors, monkeypatch, broken, docker):
    anchor = anchors / "wx-dlh-ca.crt"
    if broken == "directory":
        anchor.mkdir()
    elif broken == "link":
        anchor.symlink_to(ca.cert_path(files))
    else:
        anchors.rmdir()
    read = Path.read_bytes

    def read_public(path):
        assert path == ca.cert_path(files)
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", read_public)
    fingerprint = "" if broken == "link" else ca.fingerprint(ca.cert_path(files))
    assert setup.certificate("linux", docker) == ("unknown", fingerprint)


def test_explicit_user_only_store_cannot_pass(files, monkeypatch):
    cert = ca.cert_path(files)
    fake_which(monkeypatch, "certutil")
    sha = ca.fingerprint(cert, "sha1", sep="")
    absent = (trust.NTE_NOT_FOUND, "")
    fake_commands(
        monkeypatch,
        {
            f"certutil -user -store Root {sha}": f"Cert Hash(sha1): {sha}",
            f"certutil -store Root {sha}": absent,
            "certutil -store Root mitmproxy": absent,
        },
    )
    assert setup.certificate("windows", False) == ("missing", ca.fingerprint(cert))


@pytest.mark.parametrize("system", ["windows", "linux", "macos"])
@pytest.mark.parametrize("docker", [True, False])
def test_invalid_certificate(files, system, docker):
    ca.cert_path(files).write_text("invalid")
    assert setup.certificate(system, docker) == ("unknown", "")


@pytest.mark.parametrize("system", ["windows", "linux", "macos"])
def test_cannot_use_another_container_ca(files, monkeypatch, system):
    monkeypatch.setenv("WX_DLH_CA_HOST_DIR", "alternate")
    assert setup.certificate(system, True) == ("unknown", "")
    assert setup.local_pair(system, False) == ca.cert_path(files)


@pytest.mark.parametrize(
    "target,problem",
    [
        (target, problem)
        for target in ("config", "parent", "ca", "cert", "key")
        for problem in ("owner", "group write", "other write")
    ]
    + [(target, "no write") for target in ("config", "parent", "ca")]
    + [("ca", "root")],
)
def test_mac_permissions(files, monkeypatch, target, problem):
    if problem == "root":
        monkeypatch.setattr(os, "geteuid", lambda: 0)
    owned = Path.lstat
    blocked = {
        "config": files.parent.parent,
        "parent": files.parent,
        "ca": files,
        "cert": ca.cert_path(files),
        "key": ca.key_path(files),
    }[target]

    def metadata(path):
        info = owned(path)
        if problem == "root":
            info.st_uid = 0
        if path == blocked:
            if problem == "owner":
                info.st_uid += 1
            if problem == "group write":
                info.st_mode |= 0o020
            if problem == "other write":
                info.st_mode |= 0o002
        return info

    def access(path, mode):
        assert mode == os.W_OK | os.X_OK
        return problem != "no write" or path != blocked

    monkeypatch.setattr(Path, "lstat", metadata)
    monkeypatch.setattr(os, "access", access)
    with pytest.raises(trust.TrustError):
        setup.local_pair("macos", False)
    assert setup.certificate("macos", False) == ("unknown", "")


def test_unavailable_home(files, monkeypatch, capsys):
    def missing():
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr(Path, "home", missing)
    assert setup.certificate("macos", False) == ("unknown", "")
    assert capsys.readouterr() == ("", "")


def test_non_mac_pair_needs_no_mac_permissions(files, monkeypatch):
    monkeypatch.setattr(os, "geteuid", unexpected)
    monkeypatch.setattr(os, "access", unexpected)
    for system in ("linux", "windows"):
        assert setup.local_pair(system, False) == ca.cert_path(files)


def test_mac_accepts_unrelated_dotenv_and_read_only_public_access(files, monkeypatch):
    Path(".env").write_text("WX_DLH_PROXY_PORT=8899")
    monkeypatch.setattr(config, "read_dotenv", READ_DOTENV)
    owned = Path.lstat
    cert = ca.cert_path(files)

    def metadata(path):
        info = owned(path)
        if path == cert:
            info.st_mode |= 0o005
        return info

    monkeypatch.setattr(Path, "lstat", metadata)
    assert setup.local_pair("macos", False) == cert


@pytest.mark.parametrize("with_pair", [True, False])
@pytest.mark.parametrize(
    "result",
    [
        (1, "login"),
        (0, ' ""\n'),
        b'    "/Users/\xff/login.keychain-db"\n',
        PermissionError(PRIVATE),
        subprocess.TimeoutExpired("security", 2),
    ],
)
def test_login_keychain_required(files, monkeypatch, capsys, result, with_pair):
    if not with_pair:
        ca.cert_path(files).unlink()
        ca.key_path(files).unlink()
    fake_which(monkeypatch, "security")
    environments = []
    calls = fake_commands(
        monkeypatch, {"security login-keychain": result}, environments=environments
    )
    assert setup.certificate("macos", False) == ("unknown", "")
    assert calls == ["security login-keychain"]
    assert environments == [("C", "secret-host")]
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("docker", [True, False])
@pytest.mark.parametrize(
    "login,found,state",
    [
        ("~", True, "untrusted"),
        ("login\n[keychain] duplicate", True, "unknown"),
        ("login\n[keychain] duplicate", False, "unknown"),
    ],
)
def test_mac_trust_readback(files, monkeypatch, docker, login, found, state):
    cert = ca.cert_path(files)
    sha = ca.fingerprint(cert, "sha1", sep="")
    fake_which(monkeypatch, "security")
    commands = {
        "security login-keychain": login,
        ("security", "find-certificate", "-a", "-Z", login): f"SHA-1 hash: {sha}" if found else "",
    }
    if state == "untrusted":
        commands[("security", "verify-cert", "-c", str(cert))] = (1, PRIVATE)
    calls = fake_commands(monkeypatch, commands)
    assert setup.certificate("macos", docker) == (state, ca.fingerprint(cert))
    assert calls == list(commands)


@pytest.mark.parametrize("damaged", [True, False])
def test_mac_store_encoding(files, monkeypatch, damaged):
    cert = ca.cert_path(files)
    sha = ca.fingerprint(cert, "sha1", sep="").encode()
    fake_which(monkeypatch, "security")
    commands = {
        "security login-keychain": '    "login"\n',
        "security find-certificate -a -Z login": b"SHA-1 hash: "
        + sha
        + (b"\xff" if damaged else b"\n\xff"),
    }
    if not damaged:
        commands[("security", "verify-cert", "-c", str(cert))] = ""
    fake_commands(monkeypatch, commands)
    expected = ("unknown", "") if damaged else ("match", ca.fingerprint(cert))
    assert setup.certificate("macos", False) == expected
