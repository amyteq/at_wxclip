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


def host(system="linux", cpu="x64"):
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
    return setup.Host(system, cpu=cpu, windows11=True, language="en", items=tools, model="m5")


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
    ("system", "cpu", "groups"),
    [
        ("macos", "arm64", "ready unsupported unsupported ready unsupported ready"),
        ("macos", "x64", "untested unsupported unsupported untested unsupported unsupported"),
        ("windows", "x64", "unsupported ready unsupported ready unsupported unsupported"),
        ("windows", "arm64", "unsupported untested unsupported untested unsupported unsupported"),
        ("linux", "x64", "unsupported unsupported ready linux_untested ready unsupported"),
        ("linux", "arm64", "unsupported unsupported untested untested unsupported unsupported"),
        ("linux", "unknown", "unsupported unsupported needs needs needs unsupported"),
        ("wsl", "unknown", "unsupported needs unsupported needs unsupported unsupported"),
        ("unknown", "unknown", "unsupported " * 6),
        ("linux", "other", "unsupported " * 6),
    ],
)
def test_groups(system, cpu, groups):
    h = host(system, cpu)
    assert [setup.assess(h, i, setup.EN)[0] for i in range(1, 7)] == groups.split()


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
        assert prompt == "Choose one setup (1–6) "
        return "6"

    monkeypatch.setattr("builtins.input", choose)
    assert main(["setup"]) == (1 if system == "windows" else 0)
    out, err = capsys.readouterr()
    assert calls == (["win"] if system == "windows" else [])
    assert "UI language unknown\nUI language unknown. Defaulting to English." in out
    assert "8080 busy" in out and "6. Tablet WeChat in Redroid" in out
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
    assert language in out if language != "C" else "Defaulting to English" in out


@pytest.mark.parametrize(
    ("t", "history", "scope", "linux", "arm", "limit"),
    [
        (
            setup.ZH,
            "原有验证记录",
            "验证范围",
            "可以用，但 Linux 上未用真实微信验证",
            "可以用，但这款 CPU 未验证",
            "“可以用”仅表示检查条件齐备。启动、登录、网络、管理员授权、"
            "Docker 引擎和安装包仍需本人确认。",
        ),
        (
            setup.EN,
            "Previous results",
            "Scope",
            "Ready, but not verified with real WeChat on Linux",
            "Ready, but this CPU is unverified",
            "Ready means the listed checks passed. Check startup, login, network, "
            "administrator approval, Docker engine and packages yourself.",
        ),
    ],
)
def test_report_scope_and_linux_cpu(capsys, t, history, scope, linux, arm, limit):
    for cpu, expected in (("x64", linux), ("arm64", arm)):
        setup.report(host("linux", cpu), t)
        lines = [line.strip() for line in capsys.readouterr().out.splitlines()]
        assert limit in lines
        for number, guide, name, record in setup.plan_rows(t):
            row = next(i + 1 for i, line in enumerate(lines) if line.startswith(f"{number}. "))
            assert lines[row] == f"{history} {record}"
            assert lines[row + 1] == f"{scope} {t[guide + '_scope']}"
            if number == 4:
                assert lines[row - 1] == f"4. {name} [{expected}]"


def test_wsl_no_host_guesses(monkeypatch, capsys):
    monkeypatch.setattr(trust, "is_wsl", lambda: True)
    detect = trust.detect_os
    monkeypatch.setattr(trust, "detect_os", lambda: detect("linux"))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("LANGUAGE", "zh_CN")
    assert main(["setup", "--check"]) == 0
    out = capsys.readouterr().out
    assert "Windows 宿主（从 WSL 运行），未验证" in out and "PowerShell" in out
    assert "WSL Python" in out and "zh-CN" not in out
    assert "8899 未知" in out and "8080 未知" in out


@pytest.mark.parametrize("side", ["stdin", "stdout", "exception", "gone"])
def test_no_tty(machine, monkeypatch, capsys, side):
    def fail():
        raise OSError(PRIVATE)

    monkeypatch.setattr(
        sys.stdin, "isatty", fail if side == "exception" else lambda: side != "stdin"
    )
    monkeypatch.setattr(sys.stdout, "isatty", lambda: side != "stdout")
    if side == "gone":
        monkeypatch.setattr(sys, "stdin", None)
    assert main(["setup"]) == 0
    assert "wx-dlh setup" in capsys.readouterr().out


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
    ("system", "choice", "zh", "en"),
    [
        ("macos", "1", "微信（标准位置） 未发现", "WeChat (standard location) not found"),
        ("windows", "2", "微信（注册项） 未发现", "WeChat (registry entry) not found"),
        ("linux", "3", "微信（Flatpak） 未发现", "WeChat (Flatpak) not found"),
    ],
)
def test_missing_wechat(terminal, system, choice, zh, en):
    h = host(system)
    h.items["wechat"] = "missing"
    for lang, message in (("zh", zh), ("en", en)):
        code, out = terminal(h, choice, lang=lang)
        assert code == 1
        assert message in out.split("1. ")[0] and out.count(message) == 4
        if system == "linux":
            advice = out.split("docs/install/redroid")[-1]
            assert "https://linux.weixin.qq.com/" in advice and "com.tencent.WeChat" in advice
            assert (
                "不包括 deb、rpm 和 AppImage"
                if lang == "zh"
                else "deb, rpm and AppImage do not count"
            ) in advice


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
        ("1", 1),
        ("6", 1),
    ],
)
def test_bad_selection(terminal, answer, status):
    assert terminal(host(), answer)[0] == status


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize(
    ("system", "choice", "parts"),
    [
        ("macos", "1", ["wx-dlh --version", "~/wx-dlh", "wx-dlh capture", "⌘Q", "127.0.0.1", "⌘Q"]),
        (
            "windows",
            "2",
            ["PowerShell", "wx-dlh --version", r"~\wx-dlh", "wx-dlh capture", "127.0.0.1"],
        ),
        (
            "linux",
            "3",
            [
                "git clone",
                "make setup",
                ".venv/bin/python -m wx_dlh ca --install",
                ".venv/bin/python -m wx_dlh capture",
                "--persist",
                "127.0.0.1",
                "--reset",
            ],
        ),
        (
            "linux",
            "4",
            [
                "git clone",
                "mkdir -p",
                "docker compose up -d --build",
                "docker compose logs proxy",
                "scripts/trust-ca.sh",
                "--persist",
                "127.0.0.1",
                "8080",
                "docker compose down",
            ],
        ),
        (
            "windows",
            "4",
            ["git clone", "docker compose logs proxy", "127.0.0.1", "docker compose down"],
        ),
        (
            "macos",
            "4",
            ["git clone", "docker compose logs proxy", "⌘Q", "127.0.0.1", "docker compose down"],
        ),
        (
            "linux",
            "5",
            [
                "git clone",
                "sha256sum",
                "COMPOSE_PROJECT_NAME",
                "bash scripts/gateway.sh",
                "proxy",
                "8899",
                "8080",
                "Ctrl-C",
            ],
        ),
    ],
)
def test_manual_steps(terminal, monkeypatch, system, choice, parts, lang):
    if system != "linux":
        monkeypatch.setattr(setup, "certificate", lambda *a: ("match", "same"))
    answers = ["n"] if choice == "3" else (["y"] if choice == "4" and system != "linux" else [])
    code, out = terminal(host(system), choice, *answers, lang=lang)
    assert code == 0
    steps = out.split("docs/install/redroid")[-1]
    assert "--system" not in steps
    if choice != "5":
        play = (
            "本人登录后播放一条视频并核对结果。"
            if lang == "zh"
            else "Sign in yourself, play a video and check the result."
        )
        assert play in steps.splitlines()
    if choice == "5":
        zh = [
            "扫码前在登录窗口齿轮设置 HTTP 代理并保存 proxy 8899",
            "先按指南核对微信只连接代理，再由本人扫码登录并播放。其他电脑微信预计会下线。",
            "在同一登录窗口齿轮关闭代理，按 Ctrl-C 停机，保留数据卷。",
        ]
        en = [
            "Use the login window gear to set and save the HTTP proxy before scanning proxy 8899",
            "Before scanning, check that WeChat connects only to the proxy as in the guide. "
            "Scan and sign in yourself, then play a video. Expect other computer logins to end.",
            "Use the same login window gear to turn off the proxy. "
            "Stop with Ctrl-C to retain volumes.",
        ]
    elif system == "linux":
        zh = [
            "从托盘退出重开，本人登录，在「设置 → 通用设置 → 网络代理」设 HTTP 代理 127.0.0.1 8899",
            "设置会一直生效。capture 存下第一个视频后会自动停止。"
            "wx-dlh 没有运行时，微信打不开视频号。",
            "恢复直连会清除这个微信的全部用户级 Flatpak 设置，包括你自己加的。",
            "scripts/run-wechat-proxied.sh --reset",
            "在微信的「设置 → 通用设置 → 网络代理」里关闭代理并重启微信。",
        ]
        en = [
            "Quit from the tray, reopen, sign in yourself and set the HTTP proxy under "
            "Settings → General → Network proxy 127.0.0.1 8899",
            "The settings stay in effect. capture stops automatically after saving the first "
            "video. When wx-dlh is not running, WeChat cannot open Channels.",
            "Restoring direct access clears all user-level Flatpak settings for this WeChat "
            "app, including your own.",
            "scripts/run-wechat-proxied.sh --reset",
            "Under Settings → General → Network proxy, turn the proxy off in WeChat "
            "and restart it.",
        ]
    else:
        mac = system == "macos"
        quit_zh = "按 ⌘Q 完全退出并重开微信" if mac else "从系统托盘完全退出并重开微信"
        quit_en = (
            "Quit WeChat with ⌘Q and reopen it"
            if mac
            else "Quit WeChat from the system tray and reopen it"
        )
        zh = [
            quit_zh,
            "本人登录前，在登录窗口齿轮设置 HTTP 代理。登录后的设置里没有此项。 127.0.0.1 8899",
            f"用完后再{quit_zh}，在同一齿轮关闭代理，再登录。",
        ]
        en = [
            quit_en,
            "Before signing in yourself, use the login window gear to set the HTTP proxy. "
            "Settings after login has no such option. 127.0.0.1 8899",
            f"When done, repeat this step ({quit_en}), turn off the proxy at the same gear "
            "and sign in again.",
        ]
    for sequence in (zh if lang == "zh" else en, parts):
        offset = 0
        for instruction in sequence:
            assert instruction in steps[offset:]
            offset = steps.index(instruction, offset) + len(instruction)
    assert ("本人" if lang == "zh" else "yourself") in steps


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_redroid_only_model_and_link(terminal, lang):
    h = host("macos", "arm64")
    h.items.clear()
    for model, code in [("m5", 0), ("apple", 1), ("unknown", 1)]:
        h.model = model
        result, out = terminal(h, "6", lang=lang)
        assert result == code
        suffix = ".en" if lang == "en" else ""
        url = f"https://github.com/amyteq/at_wxclip/blob/main/docs/install/redroid{suffix}.md"
        assert url in out and "adb" not in out and "wx-dlh ca" not in out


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
BUILD = ("make setup", "make setup")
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


def assert_lists(out, lang, verified, pending, uncertain):
    if lang == "zh":
        index, stop, resume = 0, "已停止。不会自动撤销改动。", "手动操作前请先核对状态。"
        headings = ("已核实", "未完成", "无法核实")
        assert "已确认" not in out.split(stop)[-1]
    else:
        index, stop = 1, "Stopped. No automatic rollback."
        resume = "Check the state before proceeding manually."
        headings = ("Verified", "Not done", "Cannot be verified")
        assert "Confirmed" not in out.split(stop)[-1]

    def entries(items):
        return " · ".join(item[index] for item in items) or "—"

    lines = out.splitlines()
    assert stop in lines and resume in lines
    assert lines[lines.index(stop) + 1 : lines.index(resume)] == [
        f"{headings[0]} {entries(verified)}",
        f"{headings[1]} {entries(pending)}",
        f"{headings[2]} {entries(uncertain)}",
    ]


def stop_cases():
    new, missing = ("new", ""), ("missing", "same")
    unreadable, absent = ("unknown", ""), ("no_cert", "")
    mismatch, changed = ("mismatch", "same"), ("match", "other")
    untrusted = ("untrusted", "same")
    setups = (
        ("macos", "1", LOGIN, NATIVE, ()),
        ("windows", "2", ROOT_STORE, NATIVE, ()),
        ("linux", "3", ANCHOR, LINUX, (REPO, BUILD, USERS)),
        ("macos", "4", CONTAINER, DOCKER, (REPO, CONTAINERS)),
        ("windows", "4", CONTAINER, DOCKER, (REPO, CONTAINERS)),
    )
    for system, choice, target, later, prior in setups:
        prefix = ["y"] if choice in ("3", "4") else []
        initial = (REPO, BUILD, CREATE, USERS) if choice == "3" else prior
        # Answers, certificate reads, verified, not done, uncertain.
        cases = [
            (prefix, [unreadable], (), (), (*initial, STATE)),
            (prefix, [KeyboardInterrupt()], (), (), (*initial, STATE)),
            (prefix, [("mismatch", "")], (), (), (*initial, STATE)),
            (prefix, [mismatch], (PAIR,), (), (*prior, STATE)),
            (prefix, [("unknown", "same")], (PAIR,), (), (*prior, STATE)),
        ]
        if system == "macos":
            cases.append((prefix, [untrusted], (PAIR,), (), (*prior, STATE)))
        if choice == "3":
            for stop in (EOFError(), KeyboardInterrupt()):
                cases.append(([stop], [], (), (), initial))
        if choice == "4":
            for stop in ("n", "", EOFError(), KeyboardInterrupt()):
                cases.append(([stop], [], (), (CONTAINER,), prior))
            cases.append((prefix, [absent], (), (CONTAINER,), prior))
            cases.append((["y", "y"], [missing, absent], (), (CONTAINER,), prior))
        for first in [missing] if choice == "4" else [new, missing]:
            pair = () if first == new else (PAIR,)
            changes = (CREATE, target) if first == new else (target,)
            reads = [first, first] if choice == "1" else [first]
            answers = ["y"] * len(changes) if choice == "1" else [*prefix, "y"]
            if choice != "4":
                cases.append((answers, [*reads, new], (), (CREATE, target), prior))
            cases.append((answers, [*reads, missing], (PAIR,), (target,), prior))
            if system == "macos":
                cases.append((answers, [*reads, untrusted], (PAIR,), (), (*prior, target)))
            unknown = (*initial, target, STATE) if first == missing else (*prior, *changes, STATE)
            cases.append((answers, [*reads, unreadable], (), (), unknown))
            cases.append((answers, [*reads, KeyboardInterrupt()], (), (), unknown))
            if first == missing:
                cases.append((answers, [*reads, mismatch], pair, (), (*prior, target, STATE)))
                cases.append((answers, [*reads, changed], (), (), unknown))
            else:
                cases.append((answers, [*reads, mismatch], (), (), unknown))
            for stop in ("no", "", EOFError(), KeyboardInterrupt()):
                if choice == "1":
                    cases.append(([stop], [first], pair, changes, ()))
                    if first == new:
                        cases.append((["y", stop], [first], pair, changes, ()))
                else:
                    cases.append(([*prefix, stop], [first], pair, (READBACK,), (*prior, *changes)))
            if choice == "1":
                for result in (1, KeyboardInterrupt(), OSError()):
                    failed = not isinstance(result, OSError)
                    pending = (later,) if failed else (*changes, later)
                    uncertain = changes if failed else ()
                    yield system, choice, answers, reads, result, (pair, pending, uncertain)
        if choice == "1":
            cases.extend(
                [
                    (["y"], [missing, ("missing", "other")], (), (LOGIN,), (STATE,)),
                    (["y"], [missing, unreadable], (), (LOGIN,), (STATE,)),
                    (["y"], [missing, KeyboardInterrupt()], (), (LOGIN,), (STATE,)),
                    (["y"], [missing, ("unknown", "same")], (PAIR,), (LOGIN,), (STATE,)),
                    (["y"], [missing, new], (), (CREATE, LOGIN), ()),
                ]
            )
        for answers, reads, verified, pending, uncertain in cases:
            yield system, choice, answers, reads, 0, (verified, (*pending, later), uncertain)

    for choice, name in enumerate(
        (
            ("macOS 原生", "macOS, native"),
            ("Windows 原生", "Windows, native"),
            ("Linux 原生", "Linux, native"),
            ("代理在 Docker，微信在本机", "Proxy in Docker, WeChat on the computer"),
            ("代理和 Linux 微信都在 Docker", "Proxy and WeChat for Linux, both in Docker"),
            ("Redroid 平板微信", "Tablet WeChat in Redroid"),
        ),
        1,
    ):
        for system in ("macos", "windows", "linux", "wsl", "unknown"):
            yield system, str(choice), [], [], None, ((), (name,), ())


def stop_id(system, choice, answers, reads, result, expected):
    events = [system, choice]
    events.extend(
        "interrupt" if isinstance(r, KeyboardInterrupt) else "-".join(filter(None, r))
        for r in reads
    )
    events.extend(
        type(a).__name__ if isinstance(a, BaseException) else a or "empty" for a in answers
    )
    if result != 0:
        events.append("unavailable" if result is None else type(result).__name__)
    return "-".join(events)


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize(
    "system, choice, answers, reads, result, expected",
    [pytest.param(*case, id=stop_id(*case)) for case in stop_cases()],
)
def test_stop_lists(terminal, monkeypatch, lang, system, choice, answers, reads, result, expected):
    h = host(system)
    if result is None:
        h.items.clear()
        h.model = "unknown"
        h.cpu = "unknown"
    states = iter(reads)

    def check(*args):
        state = next(states)
        if isinstance(state, KeyboardInterrupt):
            raise state
        return state

    def run(argv, **kwargs):
        assert choice == "1" and argv == ["wx-dlh", "ca", "--install"]
        if isinstance(result, BaseException):
            raise result
        return subprocess.CompletedProcess(argv, result)

    monkeypatch.setattr(setup, "certificate", check)
    monkeypatch.setattr(trust, "run_default", run)
    code, out = terminal(h, choice, *answers, lang=lang)
    interrupted = any(isinstance(item, KeyboardInterrupt) for item in (*answers, *reads, result))
    assert code == (130 if interrupted else 1) and not list(states)
    assert_lists(out, lang, *expected)
    plan = ("macos", "windows", "linux", "docker", "docker-wechat", "redroid")[int(choice) - 1]
    path = f"docs/install/{plan}{'.en' if lang == 'en' else ''}.md"
    assert out.splitlines()[-1] == f"{path} https://github.com/amyteq/at_wxclip/blob/main/{path}"
    if reads and reads[0] == ("missing", "same") and reads[-1] == ("new", ""):
        assert ("状态有变" if lang == "zh" else "state changed") in out
    if system == "macos" and reads and reads[0] in (("new", ""), ("missing", "same")):
        dialog = (
            "请本人处理系统授权框。"
            if lang == "zh"
            else "Handle the system authorization dialog yourself."
        )
        assert dialog in out
        if choice == "1":
            assert out.splitlines()[-2] == "wx-dlh ca --install"
    assert "127.0.0.1" not in out


@pytest.mark.parametrize(
    ("answers", "expected", "calls"),
    [
        ([" Y ", "yes"], 0, 1),
        (["y", "no"], 1, 0),
        (["n"], 1, 0),
        ([""], 1, 0),
        (["ok"], 1, 0),
        ([EOFError()], 1, 0),
        (["y", ""], 1, 0),
        (["y", EOFError()], 1, 0),
        ([KeyboardInterrupt()], 130, 0),
        (["y", KeyboardInterrupt()], 130, 0),
    ],
)
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_mac_consent(terminal, monkeypatch, answers, expected, calls, lang):
    writes = []

    def run(argv, **kwargs):
        assert argv == ["wx-dlh", "ca", "--install"] and not kwargs.get("shell")
        writes.append(argv)
        return subprocess.CompletedProcess(argv, 0, PRIVATE, PRIVATE)

    monkeypatch.setattr(trust, "run_default", run)
    monkeypatch.setattr(
        setup, "certificate", lambda *a: ("match", "same") if writes else ("new", "")
    )
    h = host("macos", "arm64")
    status, out = terminal(h, "1", *answers, lang=lang)
    assert status == expected and len(writes) == calls
    assert "wx-dlh ca --install" in out.splitlines()
    assert ".venv/bin/python" not in out
    if calls:
        result, out = terminal(h, "1", lang=lang)
        assert result == 0 and len(writes) == 1 and "ca --install" not in out
    else:
        assert "wx-dlh capture" not in out
        assert_lists(out, lang, (), (CREATE, LOGIN, NATIVE), ())
        assert out.splitlines()[-2] == "wx-dlh ca --install"


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize(
    "problem", ["failed", "interrupt", "launch", "gone", "mismatch", "untrusted"]
)
def test_install_stop(terminal, monkeypatch, lang, problem):
    states = iter([("new", ""), ("new", ""), (problem, "same" if problem == "untrusted" else "")])
    monkeypatch.setattr(setup, "certificate", lambda *args: next(states))

    def run(argv, **kwargs):
        if problem == "interrupt":
            raise KeyboardInterrupt
        if problem == "launch":
            raise OSError(PRIVATE)
        if problem == "gone":
            raise FileNotFoundError(PRIVATE)
        return subprocess.CompletedProcess(argv, 1 if problem == "failed" else 0)

    monkeypatch.setattr(trust, "run_default", run)
    code, out = terminal(host("macos", "arm64"), "1", "y", "y", lang=lang)
    assert code == (130 if problem == "interrupt" else 1)
    if problem in ("launch", "gone"):
        assert_lists(out, lang, (), (CREATE, LOGIN, NATIVE), ())
    elif problem == "untrusted":
        assert_lists(out, lang, (PAIR,), (NATIVE,), (LOGIN,))
    else:
        state = (STATE,) if problem == "mismatch" else ()
        assert_lists(out, lang, (), (NATIVE,), (CREATE, LOGIN, *state))
    assert (".venv/bin/python -m wx_dlh ca --install" in out) == (problem == "gone")


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("system, choice", [("macos", "1"), ("linux", "3"), ("windows", "2")])
def test_recheck_command(terminal, monkeypatch, lang, system, choice):
    monkeypatch.setattr(setup, "certificate", lambda *args: ("unknown", ""))
    answers = ["y"] if choice == "3" else []
    code, out = terminal(host(system), choice, *answers, lang=lang)
    assert code == 1
    if system == "windows":
        assert out.splitlines()[-2] == "wx-dlh setup" and ".venv/" not in out
    else:
        joiner = "或" if lang == "zh" else "or"
        commands = ["wx-dlh setup", joiner, ".venv/bin/python -m wx_dlh setup"]
        assert out.splitlines()[-4:-1] == commands


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_mac_command_missing(terminal, monkeypatch, lang):
    monkeypatch.setattr(setup, "certificate", lambda *args: ("new", ""))
    monkeypatch.setattr(shutil, "which", lambda name: None)
    code, out = terminal(host("macos", "arm64"), "1", lang=lang)
    assert code == 1 and "uv tool install" in out
    assert ("PATH 中找不到 wx-dlh" if lang == "zh" else "wx-dlh was not found on PATH") in out
    assert_lists(out, lang, (), (CREATE, LOGIN, NATIVE), ())
    joiner = "或" if lang == "zh" else "or"
    assert out.splitlines()[-4:-1] == [
        "wx-dlh ca --install",
        joiner,
        ".venv/bin/python -m wx_dlh ca --install",
    ]
    monkeypatch.setattr(setup, "certificate", lambda *args: ("match", "same"))
    code, out = terminal(host("macos", "arm64"), "1", lang=lang)
    assert code == 1 and "PATH" in out and "wx-dlh capture" not in out
    assert "ca --install" not in out
    assert_lists(out, lang, (PAIR, LOGIN), (NATIVE,), ())
    assert out.splitlines()[-4:-1] == ["wx-dlh setup", joiner, ".venv/bin/python -m wx_dlh setup"]


@pytest.mark.parametrize(
    ("exit_code", "after", "expected"),
    [
        (3, "match", 1),
        (0, "missing", 1),
        (0, "unknown", 1),
        (0, "mismatch", 1),
        (0, "changed", 1),
        (0, "match", 0),
        (-2, "unknown", 130),
    ],
)
def test_mac_existing_pair(terminal, monkeypatch, exit_code, after, expected):
    actions = []

    def run(argv, **kwargs):
        actions.append(argv)
        return subprocess.CompletedProcess(argv, exit_code, PRIVATE, PRIVATE)

    def check(*args):
        if actions:
            assert exit_code == 0
            return ("match", "other") if after == "changed" else (after, "same")
        return "missing", "same"

    monkeypatch.setattr(setup, "certificate", check)
    monkeypatch.setattr(trust, "run_default", run)
    status, out = terminal(host("macos", "arm64"), "1", "y")
    assert status == expected and len(actions) == 1
    assert ("wx-dlh capture" in out) == (expected == 0)
    if after == "changed":
        assert "Verified —" in out and "Current certificate and trust status" in out
    elif after == "missing":
        assert_lists(out, "en", (PAIR,), (LOGIN, NATIVE), ())
    elif expected:
        uncertain = (LOGIN,) if exit_code else (LOGIN, STATE)
        assert_lists(out, "en", (PAIR,), (NATIVE,), uncertain)


@pytest.mark.parametrize(
    ("system", "choice", "cmd"),
    [
        ("windows", "2", "wx-dlh ca --install --system"),
        ("linux", "3", "wx-dlh ca --install --system"),
        ("windows", "4", "certutil -addstore Root"),
        ("macos", "4", "scripts/trust-ca.sh"),
    ],
)
@pytest.mark.parametrize("after", ["match", "missing", "mismatch", "unknown", "different"])
def test_manual_readback(monkeypatch, terminal, system, choice, cmd, after):
    reads = []

    def check(os_name, docker):
        assert os_name == system and docker == (choice == "4")
        reads.append(os_name)
        if len(reads) == 1:
            return "missing", "same"
        return ("match", "other") if after == "different" else (after, "same")

    monkeypatch.setattr(setup, "certificate", check)
    answers = ["yes"] if choice in ("3", "4") else []
    status, out = terminal(host(system), choice, *answers, "y")
    assert status == (0 if after == "match" else 1)
    assert len(reads) == 2 and cmd in out and "sudo wx-dlh" not in out
    assert ("127.0.0.1" in out) == (after == "match")
    if system == "windows":
        assert r"LocalMachine\Root" in out
    if status:
        assert "Not done " in out and "Cannot be verified " in out
        assert out.count(cmd) == 2


@pytest.mark.parametrize("answer", ["n", EOFError(), KeyboardInterrupt()])
@pytest.mark.parametrize(
    ("system", "choice", "previous", "command", "uncertain"),
    [
        ("windows", "2", [], "wx-dlh ca --install --system", "LocalMachine\\Root"),
        ("macos", "4", [], "docker compose logs proxy", "Container startup"),
        ("windows", "4", ["y"], "certutil -addstore Root", "Trust the container CA"),
        ("linux", "3", ["y"], "wx-dlh ca --install --system", "Linux system trust"),
    ],
)
def test_manual_stop(monkeypatch, terminal, answer, system, choice, previous, command, uncertain):
    states = iter([("missing", "same")])
    if previous or choice == "2":
        monkeypatch.setattr(setup, "certificate", lambda *args: next(states))
    code, out = terminal(host(system), choice, *previous, answer)
    assert code == (130 if isinstance(answer, KeyboardInterrupt) else 1)
    summary = out.split("Stopped.")[-1]
    assert "Not done " in summary and "WeChat" in summary and "127.0.0.1" not in out
    assert uncertain in summary.split("Cannot be verified ")[1].splitlines()[0]
    assert command in summary and "docs/install/" in summary


def test_optional_store_interrupted(terminal):
    code, out = terminal(host(), "3", KeyboardInterrupt())
    assert code == 130 and "--system" not in out
    assert "Cannot be verified " in out and "Flatpak" in out.split("Cannot be verified ")[1]
    assert out.count(".venv/bin/python -m wx_dlh ca --install") == 2


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("after", ["new", "match", "missing"])
def test_windows_first_install(terminal, monkeypatch, after, lang):
    states = iter([("new", ""), (after, "" if after == "new" else "same")])
    monkeypatch.setattr(setup, "certificate", lambda *args: next(states))
    code, out = terminal(host("windows"), "2", "y", lang=lang)
    assert code == (0 if after == "match" else 1)
    assert out.count("wx-dlh ca --install --system") == (1 if after == "match" else 2)
    assert "Certificate mismatch" not in out and "指纹不符" not in out
    if after == "new":
        assert (
            "本机证书尚未生成"
            if lang == "zh"
            else "This computer's certificate has not been generated yet"
        ) in out
    if after == "missing":
        assert (
            "目标库仍缺此证书" if lang == "zh" else "still missing from the target store"
        ) in out
        assert PAIR[0 if lang == "zh" else 1] in out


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
    code, out = terminal(host(), "3", "yes", "y", lang=lang)
    assert reads == ["new", "match" if generated else "new"]
    assert code == (0 if generated else 1)
    assert ("对 Flatpak 无效" if lang == "zh" else "does not affect Flatpak") in out
    if not generated:
        assert ("本机证书尚未生成" if lang == "zh" else "has not been generated yet") in out
    conjunction = "或" if lang == "zh" else "or"
    assert out.count(
        f"wx-dlh ca --install --system\n{conjunction}\n"
        ".venv/bin/python -m wx_dlh ca --install --system"
    ) == (1 if generated else 2)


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


ARCHIVE = "wx-dlh @ https://github.com/amyteq/at_wxclip/archive/refs/heads/main.zip"


@pytest.fixture
def bootstrap(tmp_path):
    # Deliberately no inherited PATH, user configuration or real download/install tools.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("mktemp", "rm", "sh"):
        (bindir / name).symlink_to(WHICH(name))
    bash = WHICH("bash")

    def executable(name, body):
        path = tmp_path / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o700)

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
  "tool dir --bin") echo "$HOME/tool bin" ;;
  "python find --no-python-downloads 3.12")
    [ "$FAIL" != find ] || exit 24
    if [ -f "$HOME/py" ]; then echo "$HOME/py"
    else echo "error: No interpreter found for Python 3.12" >&2; exit 2; fi ;;
  "python install 3.12") [ "$FAIL" != python ] || exit 23; : > "$HOME/py" ;;
  "tool install --python 3.12 "*)
    [ "$#" = 5 ] && [ "$5" = "$ARCHIVE" ] || exit 44
    [ "$FAIL" != project ] || exit 13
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
            capture_output=True,
            timeout=5,
        )
        assert not any((tmp_path / name).exists() for name in (".profile", ".zshrc", ".bashrc"))
        assert not list(tmp_path.glob("wx-dlh.*"))
        return done.returncode, done.stdout + done.stderr, log.read_text().splitlines()

    return run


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
    assert f'uv tool install --python 3.12 "{ARCHIVE}"' in out
    hint = f'"{tmp_path}/.local/bin/uv" tool update-shell'
    assert hint in out.splitlines() and "shell profile" in out and "启动文件" in out
    assert "重开终端" in out and "Reopen" in out
    code, out, log = bootstrap("")
    assert code == 0 and hint in out.splitlines()
    assert log == [
        "uv --version",
        "uv tool dir --bin",
        "app --version",
        "app setup --help",
        "app setup",
    ]
    code, out, log = bootstrap("", PATH=f"{tmp_path}/tool bin:{tmp_path}/bin")
    assert code == 0 and "update-shell" not in out and "uv tool update-shell" not in log


def test_bootstrap_mac_python(bootstrap):
    code, out, log = bootstrap("n\n", "broken", OSTYPE="darwin23", placeholder=True)
    assert code == 1 and "python" not in log and "Install?" in out
    assert "No usable Python" in out and "未找到可用的 Python" in out
    code, _, log = bootstrap("n\n", OSTYPE="darwin23", placeholder=True)
    assert code == 1 and log == ["python"]
    code, out, log = bootstrap("", "broken", OSTYPE="darwin23")
    assert code == 18 and log == ["python"] and "Install?" not in out


@pytest.mark.parametrize(
    ("answers", "forbidden", "url"),
    [(a, "curl", "https://docs.astral.sh/uv/") for a in ("n\n", "ok\n", "\n", "")]
    + [
        ("y\nn\n", "uv python install", "https://www.python.org/downloads/"),
        ("y\ny\nno\n", "uv tool install", "https://github.com/amyteq/at_wxclip"),
    ],
)
def test_bootstrap_refusal(bootstrap, answers, forbidden, url):
    code, out, log = bootstrap(answers)
    assert code == 1 and url in out
    assert not any(e.startswith(forbidden) or e.startswith("app") for e in log)


@pytest.mark.parametrize(
    ("fail", "expected"),
    [
        ("astral", 12),
        ("locate", 1),
        ("curl", 28),
        ("project", 13),
        ("uv", 21),
        ("python", 23),
        ("find", 24),
        ("old", 15),
    ],
)
def test_bootstrap_failure(bootstrap, fail, expected):
    code, out, log = bootstrap("y\ny\ny\n", fail)
    assert code == expected, (out, log)
    assert "app setup" not in log
    if fail in ("curl", "astral", "locate"):
        assert "uv --version" not in log


def test_bootstrap_existing(tmp_path, bootstrap):
    (tmp_path / "bin/wx-dlh").symlink_to(tmp_path / "fake-app")
    for fail, status in (("", 0), ("old", 15), ("broken", 0)):
        code, out, log = bootstrap("", fail)
        assert code == status
        assert log[:2] == ["app --version", "app setup --help"]
        assert len(log) == (2 if status else 3)
        assert "update-shell" not in out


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
    assert "Write-Host" in next(line for line in text.splitlines() if "tool update-shell" in line)
    assert "user PATH" in text and "用户 PATH" in text and "Reopen" in text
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
    assert rf'"{tmp_path}/uv \"\$dir\"/uv" tool update-shell' in out.splitlines()


def test_bootstrap_conflict(tmp_path, bootstrap):
    (tmp_path / "bin/uv").symlink_to(tmp_path / "fake-uv")
    (tmp_path / "bin/wx-dlh").symlink_to(tmp_path / "fake-app")
    (tmp_path / "tool bin/wx-dlh").symlink_to(tmp_path / "fake-uv")
    code, _, events = bootstrap("yes\n")
    assert code == 1 and events == ["uv --version", "uv tool dir --bin"]


def test_unknown_system(machine, monkeypatch, capsys):
    def exotic():
        raise trust.TrustError(PRIVATE)

    monkeypatch.setattr(trust, "detect_os", exotic)
    assert main(["setup", "--check"]) == 0
    out, err = capsys.readouterr()
    assert out.count("[Unsupported by this wizard]") == 6
    assert "System unknown" in out and "unknown" in out
    assert "secret" not in out + err


def test_interrupted_probe(monkeypatch, capsys):
    def cancel():
        raise KeyboardInterrupt

    monkeypatch.setattr(setup, "probe", cancel)
    assert main(["setup", "--check"]) == 130
    assert "Stopped" in capsys.readouterr().out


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


def test_changed_before_install(terminal, monkeypatch):
    states = iter([("missing", "old"), ("missing", "changed")])
    monkeypatch.setattr(setup, "certificate", lambda *args: next(states))
    status, out = terminal(host("macos", "arm64"), "1", "yes")
    assert status == 1 and "state changed" in out and "wx-dlh capture" not in out
    assert "Not done Trust this CA" in out and "Cannot be verified " in out
    assert out.count("wx-dlh ca --install") == 2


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


@pytest.mark.parametrize("state", ["unknown", "mismatch", "untrusted"])
def test_no_install_offer_on_inconclusive_read(terminal, monkeypatch, state):
    monkeypatch.setattr(setup, "certificate", lambda *args: (state, ""))
    status, out = terminal(host("macos", "arm64"), "1")
    assert status == 1 and "wx-dlh ca --install" not in out and "Stopped" in out


def test_missing_output_is_check_only(machine, monkeypatch, capsys):
    with monkeypatch.context() as p:
        p.setattr(sys, "stdout", None)
        assert main(["setup"]) == 0
    error = capsys.readouterr().err
    assert "wx-dlh setup" in error and "secret" not in error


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


def test_mac_bootstrapped(terminal, monkeypatch):
    monkeypatch.setenv("WX_DLH_BOOTSTRAP", "1")
    monkeypatch.setattr(setup, "certificate", lambda *a: ("match", "same"))
    status, out = terminal(host("macos", "arm64"), "1")
    assert status == 0 and "uv tool install" not in out and "wx-dlh --version" not in out


def test_missing_requirements_do_not_start(terminal):
    h = host("macos", "arm64")
    h.items.update(wechat="missing", uv="missing")
    status, out = terminal(h, "1")
    assert status == 1 and "https://www.wechat.com/" in out
    assert "https://brew.sh/" in out and "wx-dlh ca" not in out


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


def test_manual_commands_are_shared(terminal, monkeypatch):
    monkeypatch.setattr(setup, "certificate", lambda *args: ("match", "same"))
    for system, number, answers in (
        ("windows", "2", []),
        ("macos", "1", []),
        ("linux", "3", ["no"]),
        ("macos", "4", ["yes"]),
        ("linux", "4", []),
        ("linux", "5", []),
    ):
        commands = []
        for lang in ("en", "zh"):
            status, out = terminal(host(system), number, *answers, lang=lang)
            assert status == 0
            commands.append(
                re.findall(
                    r"^(?:uv |wx-dlh |git |cd |mkdir |make |scripts/|docker |bash |\.venv/).*$",
                    out,
                    re.M,
                )
            )
        assert commands[0] and commands[0] == commands[1]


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
