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
from wx_dlh.__main__ import main

ROOT = Path(__file__).parents[1]
WHICH = shutil.which
LOCAL_PAIR = setup.local_pair


def unexpected(*args, **kwargs):
    pytest.fail(f"unexpected call {args!r}")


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
    ],
)
def test_cli_isolated(args, status, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["setup", *args])
    assert exit_info.value.code == status
    stdout, stderr = capsys.readouterr()
    assert "secret-host" not in stdout + stderr
    if status == 0:
        assert "--check" in stdout and "--lang" in stdout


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
        uv="0.8.1",
        docker="28.0",
        compose="2.0",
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
        ("i686", "other"),
        ("armv7l", "other"),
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
            (errno.EACCES, "unknown"),
            (errno.EINVAL, "unknown"),
        ]
    ],
)
def test_port(monkeypatch, number, code, expected):
    events = []

    class Socket:
        def __init__(self, family, kind):
            assert (family, kind) == (socket.AF_INET, socket.SOCK_STREAM)

        def setblocking(self, value):
            events.append(value)

        def bind(self, target):
            events.append(target)
            if code:
                raise OSError(code, "secret-host")

        def close(self):
            events.append("closed")

    monkeypatch.setattr(socket, "socket", Socket)
    assert setup.port(number) == expected
    assert events == [False, ("127.0.0.1", number), "closed"]


@pytest.mark.parametrize(
    ("display", "mode", "expected"),
    [
        (":0", stat.S_IFSOCK, "found"),
        (":12.0", stat.S_IFSOCK, "found"),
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


def fake_commands(monkeypatch, commands):
    def run(argv, *, timeout, stdin):
        assert timeout == 2 and stdin == subprocess.DEVNULL
        value = commands[" ".join(argv)]
        if isinstance(value, BaseException):
            raise value
        code, text = value if isinstance(value, tuple) else (0, value)
        return subprocess.CompletedProcess(argv, code, text, PRIVATE)

    monkeypatch.setattr(trust, "run_default", run)


@pytest.fixture
def machine(monkeypatch):
    commands = {
        "uv --version": "uv 0.8.6 " + PRIVATE,
        "docker --version": "Docker version 29.1.0, build " + PRIVATE,
        "docker compose version --short": "v2.34.1-desktop.1",
        "bash --version": "GNU bash, version 5.1.0(1)-release",
        FLATPAK: "com.tencent.WeChat\t4.0.1.11\nother\t" + PRIVATE,
    }
    fake_commands(monkeypatch, commands)
    monkeypatch.setattr(trust, "detect_os", lambda: "linux")

    def which(key):
        assert key in [
            "uv",
            "docker",
            "bash",
            "git",
            "make",
            "cc",
            "openssl",
            "certutil",
            "security",
            "flatpak",
            "xauth",
            "mcookie",
            "setsid",
            "timeout",
            "sha256sum",
        ]
        return key

    monkeypatch.setattr(shutil, "which", which)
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
    monkeypatch.setattr(setup, "port", lambda n: {8899: "free", 8080: "busy"}[n])
    return commands


def registry(monkeypatch, app):
    seen = []

    def open_key(root, key, reserved, mask):
        assert key in [
            r"Software\Microsoft\Windows\CurrentVersion\Uninstall" + "\\" + name
            for name in ("Weixin", "WeChat")
        ]
        assert reserved == 0 and mask in (5, 9)
        seen.append((root, key, mask))
        return nullcontext(root)

    def query_key(root, key):
        assert key in ("DisplayName", "DisplayVersion")
        if isinstance(app, Exception):
            raise app
        if key == "DisplayName":
            return "微信", 1
        if app == "conflict":
            return f"4.{root}", 1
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
    def open_info(path, mode):
        assert path == MAC_INFO and mode == "rb"
        if isinstance(value, Exception):
            raise value
        data = {"CFBundleShortVersionString": value} if value else {}
        return io.BytesIO(plistlib.dumps(data))

    seen = registry(monkeypatch, value)
    output = "com.tencent.WeChat.fake\t4.1\n"
    if isinstance(value, PermissionError):
        output = value
    elif not isinstance(value, FileNotFoundError):
        output += "com.tencent.WeChat\t" + (value or "")
    fake_commands(monkeypatch, {FLATPAK: output})
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", open_info)
        assert setup.read(setup.wechat, system) == want
    if system == "windows" and not isinstance(value, PermissionError):
        assert len(set(seen)) == 8


@pytest.mark.parametrize(
    ("major", "build", "kind", "win11"),
    [(10, 22000, 1, True), (10, 21999, 1, False), (10, 26100, 3, False), (6, 22000, 1, False)],
)
def test_windows(machine, monkeypatch, major, build, kind, win11):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(trust, "detect_os", lambda: "windows")
    monkeypatch.setattr(
        sys,
        "getwindowsversion",
        lambda: SimpleNamespace(major=major, minor=0, build=build, product_type=kind),
        raising=False,
    )
    monkeypatch.setenv("PROCESSOR_ARCHITEW6432", "ARM64")
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "x86")
    api = SimpleNamespace(GetUserDefaultUILanguage=lambda: 0x7C04)
    monkeypatch.setattr(setup.ctypes, "windll", SimpleNamespace(kernel32=api), raising=False)
    registry(monkeypatch, "4.1.15.12")
    h = setup.probe()
    assert h.windows11 is win11 and h.cpu == "arm64" and h.language.startswith("zh")
    assert h.release == f"{major}.0.{build}" and h.items["wechat"] == "4.1.15"
    registry(monkeypatch, "conflict")
    assert setup.wechat("windows") == "unknown"


@pytest.mark.parametrize(
    ("model", "cpu", "group"),
    [
        (" Apple M5\n", "arm64", "ready"),
        ("Apple M4", "arm64", "unsupported"),
        ("Apple M50", "arm64", "unsupported"),
        ("Intel(R) Core", "x64", "unsupported"),
        (subprocess.TimeoutExpired("x", 2), "arm64", "needs"),
        (PRIVATE, "arm64", "needs"),
    ],
)
def test_mac(machine, monkeypatch, model, cpu, group):
    machine.update(
        {
            "defaults read -g AppleLanguages": '(\n "zh-Hans-CN",\n "en-US"\n)',
            "sysctl -n machdep.cpu.brand_string": model,
        }
    )
    monkeypatch.setattr(trust, "detect_os", lambda: "macos")
    monkeypatch.setattr(setup.platform, "mac_ver", lambda: ("26.4.1", (), PRIVATE))
    if group == "needs":
        monkeypatch.setattr(os, "uname", lambda: SimpleNamespace(machine="arm64"))
    monkeypatch.setattr(setup, "wechat", lambda system: "4.2.1")
    h = setup.probe()
    assert (h.release, h.language, h.cpu) == ("26.4.1", "zh-Hans-CN", cpu)
    assert setup.assess(h, 6, setup.EN)[0] == group


@pytest.mark.parametrize(
    "bad",
    [
        (2, PRIVATE),
        PRIVATE,
        PermissionError(PRIVATE),
        subprocess.TimeoutExpired("uv", 2),
        UnicodeError(PRIVATE),
    ],
)
def test_probe_failures(machine, bad):
    machine["uv --version"] = bad
    h = setup.probe()
    assert h.items["uv"] == "unknown" and h.items["docker"] == "29.1.0"
    assert h.items["compose"] == "2.34.1" and h.items["bash"] == "5.1.0"
    assert h.items["wechat"] == "4.0.1" and h.cpu == "x64"


@pytest.mark.parametrize(
    "failure",
    [FileNotFoundError(), (1, "(zh)"), subprocess.TimeoutExpired("defaults", 2), PRIVATE, "win"],
)
def test_language_failure(machine, monkeypatch, capsys, failure):
    system = "windows" if failure == "win" else "macos"
    monkeypatch.setattr(trust, "detect_os", lambda: system)
    monkeypatch.setattr(setup, "wechat", lambda system: "4.2.1")
    calls = []

    def broken_language():
        calls.append("win")
        raise OSError(PRIVATE)

    if system == "windows":
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(setup, "windows_version", lambda: ("10.0.26100", True))
        api = SimpleNamespace(GetUserDefaultUILanguage=broken_language)
        monkeypatch.setattr(setup.ctypes, "windll", SimpleNamespace(kernel32=api), raising=False)
    else:
        monkeypatch.setattr(setup.platform, "mac_ver", lambda: ("26.4", (), ""))
        machine["defaults read -g AppleLanguages"] = failure
        machine["sysctl -n machdep.cpu.brand_string"] = "Apple M5"
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    def choose(prompt):
        assert prompt == CHOOSE[1]
        return "6"

    monkeypatch.setattr("builtins.input", choose)
    assert main(["setup"]) == (1 if system == "windows" else 0)
    out, err = capsys.readouterr()
    assert calls == (["win"] if system == "windows" else [])
    assert "UI language unknown\n" + FALLBACK[1] in out
    assert "8080 busy" in out and NAMES[5][1] in out
    assert not err and "secret-host" not in out


def test_missing_and_late(machine, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda k: None)
    machine.clear()
    h = setup.probe()
    for key in ("uv", "docker", "compose", "bash", "flatpak"):
        assert h.items[key] == "missing"
    assert h.items["wechat"] == "unknown"
    times = iter([0, 2.01])
    with monkeypatch.context() as patch:
        patch.setattr(setup.time, "monotonic", lambda: next(times))
        assert setup.read(lambda: "found") == "unknown"


@pytest.mark.parametrize(
    ("language", "option", "heading"),
    [
        ("zh-HK", "", "界面语言"),
        ("en", "zh", "界面语言"),
        ("zh", "en", "UI language"),
        ("C", "", "UI language"),
        ("fr", "", "UI language"),
    ],
)
def test_report(machine, monkeypatch, capsys, language, option, heading):
    monkeypatch.setenv("LANGUAGE", language)
    assert main(["setup", "--check", *(["--lang", option] if option else [])]) == 0
    out, err = capsys.readouterr()
    assert not err and heading in out and "6.9.4" in out
    assert "wx-dlh setup" not in out
    assert re.findall(r"^(\d)\.", out, re.M) == list("123456")
    assert all(s not in out for s in ("secret", "/home", "192.168", "SERIAL", "127.0.", "4.0.1.11"))
    assert all(s in out for s in ("x64", "8899", "8080", "Python", "Docker CLI", "0.8.6"))
    assert language in out if language != "C" else FALLBACK[1] in out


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
FALLBACK = ("无法判断界面语言，默认回退英文。", "UI language unknown. Defaulting to English.")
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

    def heading(system, cpu):
        return join_text(system, "· CPU", cpu, ("· 界面语言 en", "· UI language en"))

    def tools(app):
        return join_text(
            "Python 3.11.0 · uv 0.8.1 · Docker CLI 28.0 · Compose v2 2.0 ·",
            app,
            ("· 8899 空闲 · 8080 空闲", "· 8899 free · 8080 free"),
        )

    yield pytest.param(
        host("macos", "arm64", "26.4", wechat="4.1.15"),
        [heading(mac, "arm64"), "Mac Apple M5", tools(mac_app)],
        (ready, wrong_os, wrong_os, ready, wrong_os, ready),
        id="mac-m5",
    )
    yield pytest.param(
        host("windows", "x64", "10.0.26100", wechat="4.1.15"),
        [heading(windows, "x64"), tools(win_app)],
        (wrong_os, ready, wrong_os, ready, wrong_os, wrong_os),
        id="windows-11",
    )
    yield pytest.param(
        host("linux", "x64", "6.9.4", wechat="4.1.15"),
        [heading(linux, "x64"), tools(linux_app)],
        (wrong_os, wrong_os, ready, (LINUX_DOCKER, ""), ready, wrong_os),
        id="linux-x64",
    )
    yield pytest.param(
        setup.Host("unknown"),
        [
            (
                "系统 未知 · 版本 未知 · CPU 未知 · 界面语言 未知",
                "System unknown · version unknown · CPU unknown · UI language unknown",
            ),
            FALLBACK,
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
        host("macos", "x64", "26.4", model="intel", wechat="4.1.15"),
        [heading(mac, "x64"), "Mac Intel", tools(mac_app)],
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


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("h,header,groups", list(check_cases()))
def test_check_screen(monkeypatch, capsys, h, header, groups, lang):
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
    args = ["setup", "--check"]
    if h == "wsl":
        monkeypatch.setattr(trust, "is_wsl", lambda: True)
        detect = trust.detect_os
        monkeypatch.setattr(trust, "detect_os", lambda: detect("linux"))
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(sys, "version_info", (3, 11, 0))
        monkeypatch.setenv("LANGUAGE", "zh_CN" if lang == "zh" else "en_US")
    else:
        monkeypatch.setattr(setup, "probe", lambda: h)
        args.extend(["--lang", lang])
    assert main(args) == 0
    out, err = capsys.readouterr()
    assert not err
    assert_screen(out, lang, expected)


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
    monkeypatch.setattr(setup, "certificate", unexpected)
    monkeypatch.setattr(shutil, "which", lambda name: {"wx-dlh": name}[name])
    monkeypatch.delenv("WX_DLH_BOOTSTRAP", raising=False)

    def session(h, *answers, lang="en"):
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        pending = list(answers)

        def answer(prompt):
            if len(pending) == len(answers):
                report, err = capsys.readouterr()
                assert not err and "secret" not in report and "SERIAL" not in report
            print(prompt)
            assert pending, "unexpected prompt"
            value = pending.pop(0)
            if isinstance(value, BaseException):
                raise value
            return value

        monkeypatch.setattr("builtins.input", answer)
        monkeypatch.setattr(setup, "probe", lambda: h)
        code = main(["setup", "--lang", lang])
        assert not pending
        out, err = capsys.readouterr()
        assert not err and "secret" not in out and "SERIAL" not in out
        return code, out

    return session


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        ("", 1),
        ("0", 2),
        ("01", 2),
        ("2; run", 2),
        ("7", 2),
        (EOFError(), 1),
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
LINUX_OFF = [
    (
        "设置会一直生效。capture 存下第一个视频后会自动停止。wx-dlh 没有运行时，微信打不开视频号。",
        "The settings stay in effect. capture stops automatically after saving the first "
        "video. When wx-dlh is not running, WeChat cannot open Channels.",
    ),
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
    events = [h.system, str(number)]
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
        events.append("bootstrap")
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
        refusals = ("no", "", "ok", EOFError(), KeyboardInterrupt())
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
            for failure in (3, -2, 130, KeyboardInterrupt()):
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
        [START, ".venv/bin/python -m wx_dlh capture", *linux, *LINUX_OFF],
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
    yield screen_case(
        host(),
        4,
        [],
        [],
        [
            join_text(LINUX_DOCKER, ""),
            guide_link(4),
            MANUAL,
            *CHECKOUT,
            "mkdir -p ~/.config/wx-dlh/ca captures downloads processed",
            *DOCKER_START,
            "scripts/trust-ca.sh",
            *linux,
            *down,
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
    for number, system, keys, reason, advice in (
        (1, "macos", "uv", ("uv 缺失", "uv missing"), [solve, WECHAT, uv, "https://brew.sh/"]),
        (1, "macos", "wechat", MAC_MISSING, [solve, WECHAT, uv]),
        (2, "windows", "certutil", ("certutil 缺失", "certutil missing"), [solve, WECHAT, uv]),
        (2, "windows", "wechat", WINDOWS_MISSING, [solve, WECHAT, uv]),
        (3, "linux", "make", ("make 缺失", "make missing"), [solve, LINUX_WECHAT, uv]),
        (3, "linux", "wechat", join_text(LINUX_MISSING, FLATPAK_ONLY), [solve, LINUX_WECHAT, uv]),
        (4, "linux", "git", no_git, [solve, LINUX_WECHAT, engine]),
        (4, "macos", "git", no_git, [solve, WECHAT, desktop]),
        (4, "windows", "git", no_git, [solve, WECHAT, desktop]),
        (5, "linux", "git xauth", no_git_xauth, [solve, engine]),
        (6, "macos", None, ("Apple M5 未知", "Apple M5 unknown"), []),
    ):
        h = host(system, "arm64" if system == "macos" else "x64")
        if keys:
            h.items.update(dict.fromkeys(keys.split(), "missing"))
        else:
            h.model = "unknown"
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
        state = states.pop(0)
        if isinstance(state, KeyboardInterrupt):
            raise state
        return state

    def run(argv, *, stdin):
        assert number == 1 and argv == ["wx-dlh", "ca", "--install"]
        assert stdin == subprocess.DEVNULL and not writes and states == reads[2:]
        writes.append(argv)
        if isinstance(result, BaseException):
            raise result
        return subprocess.CompletedProcess(argv, result, PRIVATE, PRIVATE)

    if bootstrapped:
        monkeypatch.setenv("WX_DLH_BOOTSTRAP", "1")
    if result == "not-found":
        monkeypatch.setattr(shutil, "which", lambda name: None)
    if result not in (None, "not-found"):
        monkeypatch.setattr(trust, "run_default", run)
    monkeypatch.setattr(setup, "certificate", check)
    status, out = terminal(h, str(number), *answers, lang=lang)
    assert status == code and not states
    assert len(writes) == int(result not in (None, "not-found"))
    assert_screen(out, lang, expected)


def test_mac_rerun(terminal, monkeypatch):
    writes = []

    def run(argv, *, stdin):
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


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("generated", [False, True])
def test_linux_first_install(files, monkeypatch, terminal, lang, generated):
    ca.cert_path(files).unlink()
    ca.key_path(files).unlink()
    anchors = files.parent / "anchors"
    anchors.mkdir()
    monkeypatch.setattr(trust, "ANCHOR_DIRS", [(str(anchors), "update-ca-trust")])
    monkeypatch.setattr(shutil, "which", lambda name: {"update-ca-trust": name}[name])
    monkeypatch.setattr(trust, "load_cert", lambda path: b"valid")
    anchor = anchors / "wx-dlh-ca.crt"
    monkeypatch.setattr(trust, "fingerprint", lambda path: {anchor: ca.digest(b"valid")}[path])
    monkeypatch.setattr(trust.Trust, "apply", unexpected)
    reads = []

    def check(system, docker):
        if reads and generated:
            ca.cert_path(files).touch()
            ca.key_path(files).touch()
            anchor.touch()
        state = setup.certificate_state(system, docker)
        reads.append(state[0])
        return state

    monkeypatch.setattr(setup, "certificate", check)
    code, _ = terminal(host(), "3", "yes", "y", lang=lang)
    assert reads == ["new", "match" if generated else "new"]
    assert code == (0 if generated else 1)


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "local_pair", LOCAL_PAIR)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    # Pin metadata on the simulated Mac, including when the suite runs as root.
    file_info = setup.file_info

    def owned(path):
        info = file_info(path)
        if info is None:
            return None
        return SimpleNamespace(st_uid=os.geteuid(), st_mode=info.st_mode & ~0o022)

    monkeypatch.setattr(setup, "file_info", owned)
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(config, "read_dotenv", lambda p: {})
    for key in ("XDG_CONFIG_HOME", "WX_DLH_CA_DIR", "WX_DLH_CA_HOST_DIR"):
        monkeypatch.delenv(key, raising=False)
    directory = tmp_path / ".config/wx-dlh/ca"
    directory.mkdir(parents=True)
    ca.cert_path(directory).write_text("synthetic")
    ca.key_path(directory).touch()
    return directory


@pytest.mark.parametrize(
    "kind", ["legacy", "no key", "no cert", "env", "dotenv", "invalid", "symlink"]
)
def test_untrusted_source(files, monkeypatch, kind):
    if kind != "invalid":
        monkeypatch.setattr(trust, "load_cert", unexpected)
    if kind == "legacy":
        files.parent.rename(files.parent.with_name("wxclip"))
    elif kind == "no key":
        ca.key_path(files).unlink()
    elif kind == "no cert":
        ca.cert_path(files).unlink()
    elif kind == "env":
        monkeypatch.setenv("WX_DLH_CA_DIR", PRIVATE)
    elif kind == "dotenv":
        Path(".env").touch()
        monkeypatch.setattr(config, "read_dotenv", lambda p: {"XDG_CONFIG_HOME": PRIVATE})
    elif kind == "symlink":
        ca.key_path(files).unlink()
        ca.key_path(files).symlink_to(ca.cert_path(files))
    assert setup.certificate("macos", False)[0] == "unknown"


@pytest.mark.parametrize("system", ["macos", "windows", "linux"])
@pytest.mark.parametrize("state", ["match", "missing", "mismatch", "unknown"])
def test_store_read_only(files, monkeypatch, system, state):
    anchor = files / "anchors"
    anchor.mkdir()
    if state != "missing":
        (anchor / "wx-dlh-ca.crt").touch()
    monkeypatch.setattr(trust, "ANCHOR_DIRS", [(str(anchor), "update-ca-trust")])

    def load(path):
        assert path == ca.cert_path(files)
        return b"fake"

    monkeypatch.setattr(trust, "load_cert", load)
    monkeypatch.setattr(
        trust,
        "fingerprint",
        lambda p: {"match": ca.digest(b"fake"), "unknown": "", "mismatch": ca.digest(b"other")}[
            state
        ],
    )
    sha = ca.digest(b"fake", "sha1", sep="")
    monkeypatch.setattr(shutil, "which", lambda k: k)
    not_found = (trust.NTE_NOT_FOUND, "") if system == "windows" else (trust.MACOS_NOT_FOUND, "")
    result = {
        "missing": not_found,
        "unknown": (1, PRIVATE),
        "match": f"SHA-1 hash: {sha}",
        "mismatch": not_found,
    }[state]
    named = "another" if state == "mismatch" else not_found
    fake_commands(
        monkeypatch,
        {
            "security login-keychain": "login",
            "security find-certificate -a -Z login": result,
            "security find-certificate -Z -c mitmproxy login": named,
            f"security verify-cert -c {ca.cert_path(files)}": "",
            f"certutil -store Root {sha}": result,
            "certutil -store Root mitmproxy": named,
        },
    )
    assert setup.certificate(system, False)[0] == state
    if system == "macos" and state == "match":
        fake_commands(
            monkeypatch,
            {
                "security login-keychain": "login",
                "security find-certificate -a -Z login": result,
                f"security verify-cert -c {ca.cert_path(files)}": (1, PRIVATE),
            },
        )
        assert setup.certificate(system, False)[0] == "untrusted"


@pytest.fixture
def bootstrap(tmp_path):
    # Deliberately no inherited PATH, user configuration or real download/install tools.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("rm", "sh"):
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
file="$TMPDIR/wx-dlh.12345678"
(set -C; : > "$file") || exit 1
echo "$file"
""",
    )
    executable(
        "bin/python3",
        '[ "$*" = "--version" ] || exit 9\necho python >> "$HOME/events"\n'
        '[ "$FAIL" != broken ] || exit 18\necho "Python 3.11.2"\n',
    )
    executable("bin/xcode-select", '[ "$*" = "-p" ] && [ "$FAIL" != broken ]\n')
    executable(
        "bin/curl",
        r"""
echo curl >> "$HOME/events"
[ "$1" = "-fsSL" ] && [ "$2" = "https://astral.sh/uv/install.sh" ] &&
    [ "$3" = "-o" ] && [ "$#" = 4 ] || exit 10
[ -f "$4" ] && [ ! -L "$4" ] || exit 19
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
  "--version") [ "$FAIL" != uv ] || exit 21; echo "uv 0.8.5" ;;
  "tool dir --bin")
    [ "$FAIL" != uv-gone ] || rm "$HOME/bin/uv"
    echo "$HOME/tool bin" ;;
  "python find --no-python-downloads 3.12")
    [ "$FAIL" != find ] || exit 24
    if [ -f "$HOME/py" ]; then echo "$HOME/py"
    else echo "error: No interpreter found for Python 3.12" >&2; exit 2; fi ;;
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
  "--version") echo "wx-dlh 1.0.0" ;;
  "setup --help") [ "$FAIL" != old ] || exit 15; echo 'usage: wx-dlh setup [--check] [--lang]' ;;
  "setup") [ "$WX_DLH_BOOTSTRAP" = 1 ] || exit 16; exit "$RESULT" ;;
  *) exit 92 ;;
esac
""",
    )

    def run(answers, fail="", result=0, *, placeholder=False, **env):
        log = tmp_path / "events"
        log.touch()
        log.write_text("")
        script = ROOT / "scripts/install.sh"
        if placeholder:
            copy = tmp_path / "install.sh"
            copy.write_text(script.read_text().replace("/usr/bin/python3", str(bindir / "python3")))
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
                **env,
            },
            text=True,
            input=answers,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=5,
        )
        assert not any((tmp_path / name).exists() for name in (".profile", ".zshrc", ".bashrc"))
        assert not list(tmp_path.glob("wx-dlh.*"))
        return done.returncode, done.stdout, log.read_text().splitlines()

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
    [(a, "curl", "", UV_HELP) for a in ("n\n", "ok\n", "\n", "")]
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
        ("uv", 21, "", UV_HELP),
        ("find", 24, UV_OK, PYTHON_HELP),
        ("python", 23, UV_OK + ASK_PYTHON, PYTHON_HELP),
        ("project", 13, UV_OK + ASK_PYTHON + ASK_TOOL, PROJECT),
        ("missing-app", 1, UV_OK + ASK_PYTHON + ASK_TOOL, REOPEN + PROJECT),
        ("old", 15, UV_OK + ASK_PYTHON + ASK_TOOL + APP_OK, PROJECT),
    ],
)
def test_bootstrap_failure(bootstrap, tmp_path, fail, expected, steps, help_text):
    code, out, log = bootstrap("y\ny\ny\n", fail)
    assert code == expected, (out, log)
    assert "app setup" not in log
    if fail in ("curl", "astral", "locate"):
        assert "uv --version" not in log
    offer = ASK_UV.format(file=tmp_path / "wx-dlh.12345678")
    assert out == CHECKING + PYTHON_OK + offer + steps + BOOT_STOP + help_text + "\n"


def test_bootstrap_existing(tmp_path, bootstrap):
    (tmp_path / "bin/wx-dlh").symlink_to(tmp_path / "fake-app")
    for fail, status in (("", 0), ("old", 15), ("broken", 0)):
        code, out, log = bootstrap("", fail)
        assert code == status
        assert log[:2] == ["app --version", "app setup --help"]
        assert len(log) == (2 if status else 3)
        assert out == CHECKING + APP_OK + (BOOT_STOP + PROJECT + "\n" if status else "")


def test_powershell_static_only():
    text = (ROOT / "scripts/install.ps1").read_text(encoding="utf-8-sig")
    assert text.count(ARCHIVE) == 1
    assert all(
        token not in text.lower()
        for token in (
            "bypass",
            "invoke-expression",
            "uvx",
            "-verb runas",
            "setexecutionpolicy",
        )
    )
    assert text.count("update-shell") == 1
    for message in (
        f'Write-Host "{BOOT_STOP}$HelpUrl"',
        "Write-Host $Description",
        "$answer = [Console]::ReadLine()",
        'Write-Host "$Name --version OK"',
        f'Stop-Bootstrap 1 "{REOPEN}$Project"',
        f'Stop-Bootstrap 1 "{REOPEN}$UvHelp"',
        f"Write-Host '{PATH_WARNING}'",
        "Write-Host '可手动运行下行命令修改用户 PATH。Run this yourself to edit your user PATH.'",
        "Write-Host ('& \"{0}\" tool update-shell' -f $Uv.Replace('`', '``').Replace('$', '`$'))",
        f'Write-Host "{ADD_FOLDER} $(Split-Path -Parent $App)"',
        f"Write-Host '{RESTART}'",
        f"Write-Host '{CHECKING.rstrip()}'",
        "Write-Host '未找到 Python 解释器。Python interpreter not found.'",
        'Write-Host "检查或安装失败，请手动核对。Check or install failed. $UvHelp $Project"',
        'Confirm-Install "从 Astral 为当前用户安装 uv，不改配置。'
        "Install uv for this user from Astral without profile changes.\n"
        "Invoke-WebRequest -UseBasicParsing -Uri '$url' -OutFile '$file'\n"
        "UV_NO_MODIFY_PATH=1\n& '$shell' -NoProfile -File '$file'\n"
        f'{QUESTION}" $UvHelp',
        'Confirm-Install "通过 Astral uv 为当前用户安装 Python。'
        "Install Python for this user via Astral uv.\n"
        f'uv python install 3.12\n{QUESTION}" $PythonHelp',
        'Confirm-Install "从 GitHub 为当前用户安装 wx-dlh 及依赖。'
        "Install wx-dlh from GitHub and its dependencies for this user.\n"
        f'uv tool install --python 3.12 ""$Source""\n{QUESTION}" $Project',
    ):
        assert text.count(message) == 1, message
    wizard = text.split("function Start-Wizard")[1].split("function Find-Python")[0]
    assert (
        wizard.index("$env:PATH = $OriginalPath")
        < wizard.index("Find-Application 'wx-dlh.exe'")
        < wizard.index("tool update-shell")
        < wizard.index("& $App 'setup'")
    )
    for command, help_url in (
        ("python install 3.12", "$PythonHelp"),
        ("tool install --python 3.12 $Source", "$Project"),
    ):
        check = "if ($LASTEXITCODE -ne 0) { Stop-Bootstrap $LASTEXITCODE " + help_url + " }"
        assert re.search(
            r"(?m)^\s*& \$Uv " + re.escape(command) + r"\n\s*" + re.escape(check), text
        )
    pos = 0
    for token in (
        "UV_PYTHON_DOWNLOADS",
        "manual",
        "WindowsApps",
        "Confirm-Install",
        "$App = Find-Wizard",
        "if ($App) { Start-Wizard $App }",
        "$Python = Find-Application 'python.exe'",
        "https://astral.sh/uv/install.ps1",
        "Invoke-WebRequest",
        "UV_NO_MODIFY_PATH",
        "Find-Python",
        "Confirm-Install",
        "& $Uv python install 3.12",
        "Find-Python",
        "Confirm-Install",
        "& $Uv tool install --python 3.12 $Source",
        "Start-Wizard",
    ):
        pos = text.index(token, pos) + len(token)
    for token in (
        "--no-python-downloads",
        "'tool', 'dir', '--bin'",
        "'setup', '--help'",
        "--version",
        "$LASTEXITCODE",
        "exit 130",
        "exit 1",
        "finally",
        "WX_DLH_BOOTSTRAP",
    ):
        assert token in text


@pytest.mark.parametrize("source", ["UV_INSTALL_DIR", "XDG_BIN_HOME"])
def test_bootstrap_custom_bin(tmp_path, bootstrap, source):
    folder = tmp_path / 'uv "$dir"'
    folder.mkdir()
    (folder / "uv").symlink_to(tmp_path / "fake-uv")
    (tmp_path / "py").touch()
    code, out, events = bootstrap("yes\n", **{source: str(folder)})
    assert code == 0 and "curl" not in events and "uv python install 3.12" not in events
    hint = path_hint(rf"{tmp_path}/uv \"\$dir\"/uv")
    assert out == CHECKING + UV_OK + PYTHON_OK + ASK_TOOL + APP_OK + hint


def test_bootstrap_conflict(tmp_path, bootstrap):
    (tmp_path / "bin/uv").symlink_to(tmp_path / "fake-uv")
    (tmp_path / "bin/wx-dlh").symlink_to(tmp_path / "fake-app")
    (tmp_path / "tool bin/wx-dlh").symlink_to(tmp_path / "fake-uv")
    code, out, events = bootstrap("yes\n")
    assert out == CHECKING + UV_OK + BOOT_STOP + PROJECT + "\n"
    assert code == 1 and events == ["uv --version", "uv tool dir --bin"]


def test_unknown_system(machine, monkeypatch, capsys):
    def exotic():
        raise trust.TrustError(PRIVATE)

    monkeypatch.setattr(trust, "detect_os", exotic)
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


def test_new_or_container_ca(files, monkeypatch):
    ca.cert_path(files).unlink()
    ca.key_path(files).unlink()
    assert setup.certificate("windows", True) == ("no_cert", "")
    fake_commands(
        monkeypatch,
        {
            "security login-keychain": "login",
            "security find-certificate -Z -c mitmproxy login": (trust.MACOS_NOT_FOUND, ""),
            "certutil -store Root mitmproxy": (trust.NTE_NOT_FOUND, ""),
        },
    )
    for system in ("macos", "windows", "linux"):
        assert setup.certificate(system, False) == ("new", "")


def test_windows_store_wrong_hash(files, monkeypatch):
    monkeypatch.setattr(trust, "load_cert", lambda path: b"valid")
    monkeypatch.setattr(shutil, "which", lambda name: name)
    sha = ca.digest(b"valid", "sha1", sep="")
    other = ca.digest(b"wrong", "sha1", sep="")
    fake_commands(monkeypatch, {f"certutil -store Root {sha}": f"Cert Hash(sha1): {other}"})
    assert setup.certificate("windows", False)[0] == "mismatch"


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_missing_output_is_check_only(machine, monkeypatch, capsys, lang):
    with monkeypatch.context() as p:
        p.setattr(sys, "stdout", None)
        assert main(["setup", "--lang", lang]) == 0
    error = capsys.readouterr().err
    assert error.splitlines()[-1] == localized(AGAIN, lang) and "secret" not in error


def test_invalid_mac_plist_still_found(monkeypatch):
    def broken(path, mode):
        assert path == MAC_INFO
        return io.BytesIO(b"<?xml version='1.0'?><plist>")

    with monkeypatch.context() as p:
        p.setattr(Path, "open", broken)
        assert setup.read(setup.wechat, "macos") == "found"


@pytest.mark.parametrize("bad", ["relative", "/home/test/.var/app/com.tencent.WeChat/data"])
def test_runtime_rejects_invalid_location(monkeypatch, bad):
    monkeypatch.setenv("XDG_RUNTIME_DIR", bad)
    with monkeypatch.context() as p:
        p.setattr(Path, "lstat", unexpected)
        assert setup.runtime(1000) == "missing"


def test_slow_or_unreadable_ca(files, monkeypatch):
    monkeypatch.setattr(trust, "load_cert", lambda path: b"valid")
    monkeypatch.setattr(shutil, "which", lambda name: name)
    fake_commands(
        monkeypatch, {"security login-keychain": subprocess.TimeoutExpired("security", 2)}
    )
    assert setup.certificate("macos", False)[0] == "unknown"
    monkeypatch.setattr(os, "access", lambda *args, **kwargs: False)
    monkeypatch.setattr(trust, "run_default", unexpected)
    assert setup.certificate("macos", False)[0] == "unknown"


@pytest.mark.parametrize("broken", ["directory", "link"])
def test_system_anchor_must_be_regular(files, monkeypatch, broken):
    anchors = files / "anchors"
    anchors.mkdir()
    anchor = anchors / "wx-dlh-ca.crt"
    if broken == "directory":
        anchor.mkdir()
    else:
        anchor.symlink_to(anchors / "absent")
    monkeypatch.setattr(trust, "ANCHOR_DIRS", [(str(anchors), "update-ca-trust")])
    monkeypatch.setattr(trust, "load_cert", lambda path: b"valid")
    monkeypatch.setattr(shutil, "which", lambda name: name)
    assert setup.certificate("linux", False)[0] == "unknown"


def test_explicit_user_only_store_cannot_pass(files, monkeypatch):
    monkeypatch.setattr(trust, "load_cert", lambda path: b"valid")
    monkeypatch.setattr(shutil, "which", lambda name: name)
    sha = ca.digest(b"valid", "sha1", sep="")
    absent = (trust.NTE_NOT_FOUND, "")
    fake_commands(
        monkeypatch,
        {
            f"certutil -user -store Root {sha}": f"Cert Hash(sha1): {sha}",
            f"certutil -store Root {sha}": absent,
            "certutil -store Root mitmproxy": absent,
        },
    )
    assert setup.certificate("windows", False)[0] == "missing"


def test_cannot_use_another_container_ca(files, monkeypatch):
    monkeypatch.setenv("WX_DLH_CA_HOST_DIR", "alternate")
    monkeypatch.setattr(trust, "load_cert", unexpected)
    assert setup.certificate("windows", True)[0] == "unknown"


@pytest.mark.parametrize(
    "problem", ["root", "dir owner", "file owner", "dir mode", "file mode", "no write"]
)
def test_mac_permissions(files, monkeypatch, problem):
    if problem == "root":
        monkeypatch.setattr(os, "geteuid", lambda: 0)
    owned = setup.file_info
    target = ca.cert_path(files) if problem.startswith("file") else files

    def metadata(path):
        info = owned(path)
        if path == target:
            if problem.endswith("owner"):
                info.st_uid += 1
            if problem.endswith("mode"):
                info.st_mode |= 0o002
        return info

    def access(path, mode):
        return not (problem == "no write" and path == files and mode & os.W_OK)

    monkeypatch.setattr(setup, "file_info", metadata)
    monkeypatch.setattr(os, "access", access)
    monkeypatch.setattr(trust, "load_cert", lambda path: b"valid")
    monkeypatch.setattr(shutil, "which", lambda name: name)
    fake_commands(
        monkeypatch,
        {
            "security login-keychain": "login",
            "security find-certificate -a -Z login": (trust.MACOS_NOT_FOUND, ""),
            "security find-certificate -Z -c mitmproxy login": (trust.MACOS_NOT_FOUND, ""),
        },
    )
    assert setup.certificate("macos", False)[0] == "unknown"


@pytest.mark.parametrize("result", [(1, "login"), (0, ' ""\n')])
def test_login_keychain_required(files, monkeypatch, result):
    monkeypatch.setattr(trust, "load_cert", lambda path: b"valid")
    monkeypatch.setattr(shutil, "which", lambda name: name)
    fallback = Path.home() / "Library/Keychains/login.keychain-db"
    fake_commands(
        monkeypatch,
        {
            "security login-keychain": result,
            "security find-certificate -a -Z login": (trust.MACOS_NOT_FOUND, ""),
            f"security find-certificate -a -Z {fallback}": (trust.MACOS_NOT_FOUND, ""),
            "security find-certificate -Z -c mitmproxy login": (trust.MACOS_NOT_FOUND, ""),
            f"security find-certificate -Z -c mitmproxy {fallback}": (trust.MACOS_NOT_FOUND, ""),
        },
    )
    assert setup.certificate("macos", False)[0] == "unknown"
