"""Bilingual, read-only host checks followed by one optional guided setup."""

from __future__ import annotations

import errno
import io
import locale
import os
import platform
import plistlib
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
from contextlib import closing, redirect_stdout, suppress
from dataclasses import dataclass, field
from pathlib import Path
from xml.parsers.expat import ExpatError

from wx_dlh import ca, config, platforms, trust

REPO = "https://github.com/amyteq/at_wxclip"
BUILD = "make setup"
BUDGET = 2
UNKNOWN = "unknown"
MISSING = "missing"
FOUND = "found"

ZH = {
    "macos": "macOS 原生",
    "windows": "Windows 原生",
    "linux": "Linux 原生",
    "docker_plan": "代理在 Docker，微信在本机",
    "docker-wechat": "代理和 Linux 微信都在 Docker",
    "redroid": "Redroid 平板微信",
    "native_record": "✅ 抓取、下载、播放都通过",
    "docker_record": "✅ 两个系统各通过一轮。⚠️ Linux 上没有用真实微信测过",
    "docker-wechat_record": "⚠️ 登录、播放、抓取通过，下载只在较早的配置下测过",
    "redroid_record": "⚠️ 只在一台 Mac 上跑通，没有从零重装验证过",
    "macos_scope": "Apple 芯片。Intel 未测。复测前两个钥匙串均已信任，未单测安装命令。",
    "windows_scope": "仅 x64 本机根库。ARM、当前用户库和 WSL 未测。",
    "linux_scope": "仅 x64 Flatpak。其他架构未测。",
    "docker_scope": "Mac arm64 和 Windows x64。Linux 仅模拟请求。其余未测，1.0.0 未承诺支持。",
    "docker-wechat_scope": "单机试验。本人准备安装包和校验值。",
    "redroid_scope": "只看机型。",
    "ready": "可以用",
    "needs": "缺条件",
    "unsupported": "本向导不支持",
    "untested": "可以用，但这款 CPU 未验证",
    "linux_untested": "可以用，但 Linux 上未用真实微信验证",
    "history": "原有验证记录",
    "scope": "验证范围",
    "limit": (
        "“可以用”仅表示检查条件齐备。启动、登录、网络、管理员授权、"
        "Docker 引擎和安装包仍需本人确认。"
    ),
    "unknown": "未知",
    "missing": "缺失",
    "not_found": "未发现",
    "other": "其他架构",
    "busy": "占用",
    "free": "空闲",
    "old": "版本过低",
    "present": "已发现，版本未知",
    "system": "系统",
    "version": "版本",
    "kernel": "内核",
    "language": "界面语言",
    "unknown_language": "无法判断界面语言。",
    "fallback": "无法判断界面语言，默认回退英文。",
    "wsl": "Windows 宿主（从 WSL 运行），未验证",
    "powershell": "请在 Windows PowerShell 中重查。",
    "wrong_os": "系统不符",
    "wrong_cpu": "CPU 架构不符",
    "wrong_win": "需要原生 Windows 11",
    "wrong_model": "本指南只覆盖 Apple M5，此芯片未验证",
    "m5": "Apple M5",
    "apple": "其他 Apple 芯片",
    "intel": "Intel",
    "python": "Python",
    "docker": "Docker CLI",
    "compose": "Compose v2",
    "bash": "Bash",
    "wechat": "微信",
    "desktop": "本地 X 桌面",
    "runtime": "私有可写运行目录 (0700)",
    "nonroot": "非 root 桌面用户",
    "macos_app": "微信（标准位置）",
    "windows_app": "微信（注册项）",
    "linux_app": "微信（Flatpak）",
    "flatpak_only": "仅限 com.tencent.WeChat，不包括 deb、rpm 和 AppImage",
    "again": "请在终端重跑",
    "or": "或",
    "choose": "请选择一项 (1–6)",
    "invalid": "请输入 1 至 6 的单个数字。",
    "solve": "按指南补齐或核实以上条件，释放占用的端口后重查。",
    "manual": "以下手动步骤待本人处理。保留系统代理设置，登录由本人操作。",
    "stop": "已停止。不会自动撤销改动。",
    "verified": "已核实",
    "pending": "未完成",
    "uncertain": "无法核实",
    "resume": "手动操作前请先核对状态。",
    "readback": "读回证书和信任状态",
    "ca_state": "当前证书和信任状态",
    "pair": "本机证书和配套密钥文件",
    "repo": "取得仓库",
    "build": BUILD,
    "container_trust": "信任容器证书",
    "native_steps": "准备工作目录、启动抓取、设置微信代理、登录播放和关闭代理",
    "linux_steps": "启动抓取、配置 Flatpak、重启微信、设置代理、播放和恢复直连",
    "docker_steps": "设置微信代理、登录播放、使用面板、停止容器和关闭代理",
    "containers": "容器启动、挂载和证书来源",
    "user_ca": "用户证书库和 Flatpak 沙箱中的信任状态",
    "machine_ca": "将此 CA 信任到计算机级根库 LocalMachine\\Root",
    "system_ca": "更改 Linux 系统信任锚",
    "check_again": "请在另一个终端完成后回到普通终端，是否现在读回？",
    "generate": "生成此电脑的本机 CA 和私钥",
    "trust": "将此 CA 信任到当前用户的登录钥匙串",
    "authorize": "请本人处理系统授权框。",
    "no_command": "PATH 中找不到 wx-dlh。请按指南安装，或把命令所在目录加入 PATH 后重开终端。",
    "launch": "无法启动安装命令。请检查 wx-dlh 是否可执行。",
    "confirm": "同意此项改动？",
    "existing": "本机证书有效，配套密钥文件存在。",
    "trusted": "已核实目标库中的同一张证书。微信仍待本人验证。",
    "unsafe": "无法安全核对证书来源、文件或目标库。请检查默认目录、旧目录、重定向和权限。",
    "untrusted": "登录钥匙串有此证书，但信任验证未通过。请手动核对。",
    "mismatch": "证书指纹不符或状态有变。请核实来源并重新检查。",
    "no_cert": "未找到容器证书。请先按指南生成并核对，向导不会创建。",
    "no_match": "目标库仍缺此证书。",
    "new": "本机证书尚未生成。",
    "failed": "安装命令失败，可能有部分改动。",
    "machine": "管理员 PowerShell 才能写入计算机级根库 LocalMachine\\Root。请本人执行。",
    "optional": "是否另选了 Linux 系统信任库？默认否。",
    "anchor": (
        "可选。本人在普通终端运行以更改系统信任锚，按命令提示授权。"
        "不要在整个命令前加 sudo。此项对 Flatpak 无效。"
    ),
    "install": "如尚未安装，请在普通终端按指南安装并核对版本。",
    "install_tool": "安装 wx-dlh",
    "deps": "按发行版安装指南第 1 步的依赖，另备 Flatpak 版微信。",
    "checkout": "取得仓库，进入项目目录。",
    "flat_ca": "手动生成证书并信任到用户库。Flatpak 沙箱待本人核对。",
    "start": "在工作目录启动，保持终端打开。",
    "persist": "在另一个终端进入仓库，按 Linux 指南第 5 步更改 Flatpak 设置。",
    "linux_proxy": "从托盘退出重开，本人登录，在「设置 → 通用设置 → 网络代理」设 HTTP 代理",
    "linux_warning": "设置会一直生效。{capture}wx-dlh 没有运行时，微信打不开视频号。",
    "capture_stop": "capture 存下第一个视频后会自动停止。",
    "reset": "恢复直连会清除这个微信的全部用户级 Flatpak 设置，包括你自己加的。",
    "linux_off": "在微信的「设置 → 通用设置 → 网络代理」里关闭代理并重启微信。",
    "quit_mac": "按 ⌘Q 完全退出并重开微信",
    "quit_win": "从系统托盘完全退出并重开微信",
    "gear": "本人登录前，在登录窗口齿轮设置 HTTP 代理。登录后的设置里没有此项。",
    "off": "用完后再{quit}，在同一齿轮关闭代理，再登录。",
    "play": "本人登录后播放一条视频并核对结果。",
    "compose_start": "按指南第 1 步构建并启动，检查日志显示 listening on。",
    "compose_check": "容器已按第 1 步启动，且已确认默认挂载和证书来源？",
    "container_ca": "按指南第 2 步在宿主手动信任容器证书。",
    "panel": "在面板选取下载",
    "gateway": "确认 8899、8080 空闲。本人下载官方 x86 deb 包并核对 SHA-256。",
    "params": (
        "仅在自己的终端按指南第 3 步参数块填写，保存并复用 COMPOSE_PROJECT_NAME，"
        "再启动。镜像只留本机。"
    ),
    "save": "扫码前在登录窗口齿轮设置 HTTP 代理并保存",
    "scan": "先按指南核对微信只连接代理，再由本人扫码登录并播放。其他电脑微信预计会下线。",
    "gateway_off": "在同一登录窗口齿轮关闭代理，按 Ctrl-C 停机，保留数据卷。",
}

EN = {
    "macos": "macOS, native",
    "windows": "Windows, native",
    "linux": "Linux, native",
    "docker_plan": "Proxy in Docker, WeChat on the computer",
    "docker-wechat": "Proxy and WeChat for Linux, both in Docker",
    "redroid": "Tablet WeChat in Redroid",
    "native_record": "✅ Capture, download and playback passed",
    "docker_record": "✅ One passing round on each. ⚠️ Not tested with real WeChat on Linux",
    "docker-wechat_record": (
        "⚠️ Login, playback and capture passed. Download was only tested with an earlier "
        "configuration"
    ),
    "redroid_record": "⚠️ Works on one Mac. A clean reinstall has not been verified",
    "macos_scope": (
        "Apple silicon. Intel untested. Both keychains already trusted the CA. "
        "Installation was not tested separately."
    ),
    "windows_scope": "x64 machine root store only. ARM, current user store and WSL untested.",
    "linux_scope": "x64 Flatpak only. Other architectures untested.",
    "docker_scope": (
        "Mac arm64 and Windows x64. Simulated requests only on Linux. Other combinations "
        "unverified. No support commitment for 1.0.0."
    ),
    "docker-wechat_scope": "Single-machine trial. Supply the package and checksum yourself.",
    "redroid_scope": "Model check only.",
    "ready": "Ready",
    "needs": "Missing requirements",
    "unsupported": "Unsupported by this wizard",
    "untested": "Ready, but this CPU is unverified",
    "linux_untested": "Ready, but not verified with real WeChat on Linux",
    "history": "Previous results",
    "scope": "Scope",
    "limit": (
        "Ready means the listed checks passed. Check startup, login, network, "
        "administrator approval, Docker engine and packages yourself."
    ),
    "unknown": "unknown",
    "missing": "missing",
    "not_found": "not found",
    "other": "other architecture",
    "busy": "busy",
    "free": "free",
    "old": "too old",
    "present": "found, version unknown",
    "system": "System",
    "version": "version",
    "kernel": "kernel",
    "language": "UI language",
    "unknown_language": "UI language unknown.",
    "fallback": "UI language unknown. Defaulting to English.",
    "wsl": "Windows host (from WSL), unverified",
    "powershell": "Recheck in Windows PowerShell.",
    "wrong_os": "OS mismatch",
    "wrong_cpu": "CPU architecture mismatch",
    "wrong_win": "Requires native Windows 11",
    "wrong_model": "This guide covers Apple M5 only. This chip is unverified.",
    "m5": "Apple M5",
    "apple": "Other Apple silicon",
    "intel": "Intel",
    "python": "Python",
    "docker": "Docker CLI",
    "compose": "Compose v2",
    "bash": "Bash",
    "wechat": "WeChat",
    "desktop": "local X desktop",
    "runtime": "private writable runtime directory (0700)",
    "nonroot": "non-root desktop user",
    "macos_app": "WeChat (standard location)",
    "windows_app": "WeChat (registry entry)",
    "linux_app": "WeChat (Flatpak)",
    "flatpak_only": "Only com.tencent.WeChat qualifies. deb, rpm and AppImage do not count",
    "again": "Rerun in a terminal",
    "or": "or",
    "choose": "Choose one setup (1–6)",
    "invalid": "Enter a single number from 1 to 6.",
    "solve": (
        "Use the guide to resolve missing or unknown requirements. Free any busy ports and recheck."
    ),
    "manual": "Manual steps pending. Leave the system proxy unchanged and sign in yourself.",
    "stop": "Stopped. No automatic rollback.",
    "verified": "Verified",
    "pending": "Not done",
    "uncertain": "Cannot be verified",
    "resume": "Check the state before proceeding manually.",
    "readback": "Read back the certificate and trust status",
    "ca_state": "Current certificate and trust status",
    "pair": "Local certificate and key file",
    "repo": "Get the repository",
    "build": BUILD,
    "container_trust": "Trust the container CA",
    "native_steps": (
        "Prepare the working directory, start capture, set the WeChat proxy, sign in, "
        "play a video and turn off the proxy"
    ),
    "linux_steps": (
        "Start capture, configure Flatpak, restart WeChat, set the proxy, play a video "
        "and restore direct access"
    ),
    "docker_steps": (
        "Set the WeChat proxy, sign in, play a video, use the dashboard, stop the containers "
        "and turn off the proxy"
    ),
    "containers": "Container startup, mount and certificate source",
    "user_ca": "Trust in user stores and the Flatpak sandbox",
    "machine_ca": "Trust this CA in the machine root store LocalMachine\\Root",
    "system_ca": "Change Linux system trust anchors",
    "check_again": (
        "After completing the step in another terminal, return here as a regular user. Check now?"
    ),
    "generate": "Generate a local CA and private key on this computer",
    "trust": "Trust this CA in your login keychain",
    "authorize": "Handle the system authorization dialog yourself.",
    "no_command": (
        "wx-dlh was not found on PATH. Install it as in the guide or add its directory "
        "to PATH and reopen your terminal."
    ),
    "launch": "Could not start the install command. Check that wx-dlh is executable.",
    "confirm": "Allow this change?",
    "existing": "Local certificate validated and key file present.",
    "trusted": "Verified the same certificate in the target store. Test WeChat yourself.",
    "unsafe": (
        "Cannot verify the certificate source, files or store. Check default and legacy "
        "directories, overrides and permissions."
    ),
    "untrusted": "Found in the login keychain but trust verification failed. Check manually.",
    "mismatch": "Certificate mismatch or state changed. Check the source and rerun.",
    "no_cert": (
        "Container certificate missing. Follow the guide to generate and verify it manually."
    ),
    "no_match": "The certificate is still missing from the target store.",
    "new": "This computer's certificate has not been generated yet.",
    "failed": "Installation failed. Some changes may have been made.",
    "machine": (
        "Writing the machine root store LocalMachine\\Root requires administrator "
        "PowerShell. Run this yourself."
    ),
    "optional": "Did you also choose the Linux system store? Default is no.",
    "anchor": (
        "Optional. Run in a regular terminal to change system trust anchors. Authorize "
        "when prompted. Do not prefix with sudo. This does not affect Flatpak."
    ),
    "install": "If needed, install and check the version in a regular terminal as in the guide.",
    "install_tool": "Install wx-dlh",
    "deps": "Install your distribution's dependencies in step 1 and prepare Flatpak WeChat.",
    "checkout": "Get the repository and enter its directory.",
    "flat_ca": (
        "Generate the CA and trust it in the user stores manually. Check the Flatpak "
        "sandbox yourself."
    ),
    "start": "Start in the working directory and leave the terminal open.",
    "persist": (
        "In another terminal enter the repository. Apply the Flatpak settings in step 5 "
        "of the Linux guide."
    ),
    "linux_proxy": (
        "Quit from the tray, reopen, sign in yourself and set the HTTP proxy under "
        "Settings → General → Network proxy"
    ),
    "linux_warning": (
        "The settings stay in effect. {capture}When wx-dlh is not running, "
        "WeChat cannot open Channels."
    ),
    "capture_stop": "capture stops automatically after saving the first video. ",
    "reset": (
        "Restoring direct access clears all user-level Flatpak settings for this WeChat "
        "app, including your own."
    ),
    "linux_off": (
        "Under Settings → General → Network proxy, turn the proxy off in WeChat and restart it."
    ),
    "quit_mac": "Quit WeChat with ⌘Q and reopen it",
    "quit_win": "Quit WeChat from the system tray and reopen it",
    "gear": (
        "Before signing in yourself, use the login window gear to set the HTTP proxy. "
        "Settings after login has no such option."
    ),
    "off": (
        "When done, repeat this step ({quit}), turn off the proxy at the same gear and "
        "sign in again."
    ),
    "play": "Sign in yourself, play a video and check the result.",
    "compose_start": "Build and start as in step 1. Look for listening on in the logs.",
    "compose_check": (
        "Have you started the containers as in step 1 and confirmed the default mount "
        "and CA source?"
    ),
    "container_ca": "Manually trust the container CA on the host as in step 2.",
    "panel": "Select downloads in the dashboard",
    "gateway": (
        "Check that 8899 and 8080 are free. Obtain the official x86 deb yourself and "
        "verify its SHA-256."
    ),
    "params": (
        "Enter parameters only in your terminal using the block in step 3. Save and "
        "reuse COMPOSE_PROJECT_NAME. Start locally and keep the image private."
    ),
    "save": "Use the login window gear to set and save the HTTP proxy before scanning",
    "scan": (
        "Before scanning, check that WeChat connects only to the proxy as in the guide. "
        "Scan and sign in yourself, then play a video. Expect other computer logins to "
        "end."
    ),
    "gateway_off": (
        "Use the same login window gear to turn off the proxy. Stop with Ctrl-C to retain volumes."
    ),
}

# Guide ID, supported systems, required checks. The number is the README order.
COMPOSE = "git docker compose 8899 8080"
PLANS = (
    ("macos", ("macos",), "python uv wechat security 8899"),
    ("windows", ("windows",), "python uv wechat certutil 8899"),
    ("linux", ("linux",), "git make cc openssl certutil flatpak wechat 8899"),
    ("docker", ("macos", "windows", "linux"), COMPOSE + " wechat"),
    (
        "docker-wechat",
        ("linux",),
        COMPOSE + " bash xauth mcookie setsid timeout sha256sum nonroot desktop runtime",
    ),
    ("redroid", ("macos",), ""),
)


@dataclass
class Host:
    system: str
    cpu: str = UNKNOWN
    release: str = UNKNOWN
    language: str = UNKNOWN
    windows11: bool | None = None
    model: str = UNKNOWN
    items: dict[str, str] = field(default_factory=dict)


def read(probe, *args, default=UNKNOWN):
    """Discard late synchronous reads. Only subprocesses have a hard deadline."""
    start = time.monotonic()
    try:
        value = probe(*args)
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        LookupError,
        ExpatError,
        ImportError,
        subprocess.SubprocessError,
        RuntimeError,
    ):
        return default
    return value if time.monotonic() - start <= BUDGET else default


def run_query(argv):
    return trust.run_default(
        argv,
        stdin=subprocess.DEVNULL,
        timeout=BUDGET,
        env={**os.environ, "LC_ALL": "C"},
        errors="replace",
    )


def query(*argv):
    result = run_query(list(argv))
    if result.returncode or "\ufffd" in result.stdout or "\ufffd" in result.stderr:
        raise ValueError
    return result.stdout.strip()


def version(raw):
    # Trust only the start of a recognised version field. Never print build metadata.
    match = re.match(r"([0-9]{1,5}\.[0-9]{1,5}(?:\.[0-9]{1,5})?)(?=$|[.,+()\s-])", raw)
    return match[1] if match else UNKNOWN


def architecture(raw):
    raw = raw.lower()
    if raw in ("x86_64", "amd64", "x64"):
        return "x64"
    if raw in ("aarch64", "arm64"):
        return "arm64"
    if re.fullmatch(r"x86|i[3-6]86|armv7l?|arm|x86_32", raw):
        return "other"
    return UNKNOWN


def ui_language(system):
    if system in ("linux", "wsl"):
        raw = next(
            (
                os.environ[k]
                for k in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG")
                if os.environ.get(k)
            ),
            "",
        ).split(":")[0]
    elif system == "macos":
        match = re.match(
            r'^\(\s*"?([^",\s)]+)"?\s*[,)]', query("defaults", "read", "-g", "AppleLanguages")
        )
        raw = match[1] if match else ""
    elif system == "windows":
        import ctypes

        number = ctypes.windll.kernel32.GetUserDefaultUILanguage()
        raw = locale.windows_locale.get(number, "")
        if number & 0x3FF == 4 and (
            not raw.lower().startswith("zh") or raw in ("zh_CHT", "zh_CHS")
        ):
            raw = "zh"
    else:
        return UNKNOWN
    code = re.split(r"[.@]", raw.strip())[0].replace("_", "-")
    match = re.fullmatch(r"([a-zA-Z]{2,3})(?:-([a-zA-Z]{4}))?(?:-([A-Za-z]{2}|[0-9]{3}))?", code)
    if not match:
        return UNKNOWN
    language, script, region = match.groups("")
    return "-".join(filter(None, (language.lower(), script.title(), region.upper())))


def mac_model():
    cpu = query("sysctl", "-n", "machdep.cpu.brand_string")
    if cpu == "Apple M5":
        return "m5"
    if re.fullmatch(r"Apple [A-Z][0-9]+(?: [A-Z][a-z]+)?", cpu):
        return "apple"
    return "intel" if re.match(r"Intel\b", cpu) else UNKNOWN


def port(number):
    try:
        with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
            sock.setblocking(False)
            sock.bind((config.DEFAULT_PROXY_HOST, number))
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, 10048) or getattr(exc, "winerror", None) == 10048:
            return "busy"
        return UNKNOWN
    return "free"


def desktop():
    match = re.fullmatch(r":0*([0-9]{1,5})(?:\.0)?", os.environ.get("DISPLAY", ""))
    if not match or int(match[1]) == 90:
        return MISSING
    try:
        mode = Path(f"/tmp/.X11-unix/X{int(match[1])}").lstat().st_mode
    except FileNotFoundError:
        return MISSING
    return FOUND if stat.S_ISSOCK(mode) else MISSING


def runtime(uid):
    directory = os.environ.get("XDG_RUNTIME_DIR", "")
    if not directory.startswith("/") or ca.FLATPAK_APP_ID in Path(directory).parts:
        return MISSING
    if uid is None:
        return UNKNOWN
    try:
        info = Path(directory).lstat()
    except FileNotFoundError:
        return MISSING
    valid = (
        stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
        and info.st_uid == uid
        and os.access(directory, os.W_OK | os.X_OK, effective_ids=True)
    )
    return FOUND if valid else MISSING


def item_text(host, key, t):
    label = t.get(key, key)
    value = host.items.get(key, UNKNOWN)
    if key == "wechat":
        label = t.get(host.system + "_app", label)
        value = {MISSING: "not_found", FOUND: "present"}.get(value, value)
    elif key == "python" and host.system == "wsl":
        label = "WSL Python"
    return f"{label} {t.get(value, value)}"


def assess(host, number, t):
    guide, systems, requires = PLANS[number - 1]
    if host.system == "wsl" and number in (2, 4):
        return "needs", [t["powershell"]]
    if host.system not in systems:
        return "unsupported", [t["wrong_os"]]
    if number == 6 and host.model in ("intel", "apple"):
        return "unsupported", [t["wrong_model"]]
    if (
        host.cpu == "other"
        or (number == 5 and host.cpu == "arm64")
        or (number == 6 and host.cpu == "x64")
    ):
        return "unsupported", [t["wrong_cpu"]]
    reasons = []
    if host.system == "windows":
        if host.windows11 is False:
            return "unsupported", [t["wrong_win"]]
        if host.windows11 is None:
            reasons.append("Windows 11 " + t[UNKNOWN])
    if host.cpu == UNKNOWN:
        reasons.append("CPU " + t[UNKNOWN])
    if number == 6 and host.model == UNKNOWN:
        reasons.append("Apple M5 " + t[UNKNOWN])
    if number == 4:
        requires += (
            " "
            + {
                "macos": "openssl security",
                "windows": "certutil",
                "linux": "flatpak cc openssl certutil",
            }[host.system]
        )

    def problem(key):
        value = host.items.get(key, UNKNOWN)
        if value in (MISSING, UNKNOWN, "busy"):
            reason = item_text(host, key, t)
            if key == "wechat" and host.system == "linux":
                return f"{reason} ({t['flatpak_only']})"
            return reason
        minimum = {"python": (3, 11), "compose": (2, 0), "bash": (5, 1)}.get(key)
        if minimum and tuple(map(int, value.split(".")[:2])) < minimum:
            return f"{t[key]} ≥ {minimum[0]}.{minimum[1]} ({t['old']})"
        return ""

    if number == 3 and problem("python") and problem("uv"):
        reasons.append(f"{problem('python')} {t['or']} {problem('uv')}")
    reasons.extend(filter(None, map(problem, requires.split())))
    if reasons:
        return "needs", reasons
    verified_cpu = "arm64" if host.system == "macos" else "x64"
    if number <= 4 and (not platforms.is_verified(host.system) or host.cpu != verified_cpu):
        return "untested", []
    if number == 4 and host.system == "linux":
        return "linux_untested", []
    return "ready", []


def app_version(value):
    number = version(value) if isinstance(value, str) else UNKNOWN
    return FOUND if number == UNKNOWN else number


def registry_wechat():
    import winreg

    prefix = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    versions = set()
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for name in ("Weixin", "WeChat"):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(
                        root, prefix + "\\" + name, 0, winreg.KEY_READ | view
                    ) as key:
                        if winreg.QueryValueEx(key, "DisplayName")[0] not in (
                            "微信",
                            "Weixin",
                            "WeChat",
                        ):
                            continue
                        try:
                            value = winreg.QueryValueEx(key, "DisplayVersion")[0]
                        except FileNotFoundError:
                            value = None
                        versions.add(value if isinstance(value, str) else "")
                except FileNotFoundError:
                    continue
    if len(versions) > 1:
        return UNKNOWN
    return app_version(versions.pop()) if versions else MISSING


def wechat(system):
    if system == "windows":
        return registry_wechat()
    if system == "macos":
        try:
            with Path("/Applications/WeChat.app/Contents/Info.plist").open("rb") as stream:
                try:
                    info = plistlib.load(stream)
                except (ValueError, ExpatError, LookupError, AttributeError, TypeError):
                    return FOUND
        except FileNotFoundError:
            return MISSING
        return (
            app_version(info.get("CFBundleShortVersionString")) if isinstance(info, dict) else FOUND
        )
    listing = query("flatpak", "list", "--app", "--columns=application,version")
    for row in listing.splitlines():
        parts = row.split()
        if parts and parts[0] == "com.tencent.WeChat":
            return app_version(parts[1] if len(parts) > 1 else None)
    return MISSING


def tool_version(key):
    if key == "compose":
        return version(query("docker", "compose", "version", "--short").removeprefix("v"))
    prefix = {"uv": "uv ", "docker": "Docker version ", "bash": "GNU bash, version "}[key]
    raw = query(key, "--version")
    return version(raw[len(prefix) :]) if raw.startswith(prefix) else UNKNOWN


def windows_version():
    win = sys.getwindowsversion()
    raw = f"{win.major}.{win.minor}.{win.build}"
    if version(raw) != raw:
        return UNKNOWN, None
    return raw, (win.product_type == 1 and (win.major, win.minor) == (10, 0) and win.build >= 22000)


def probe():
    system = read(platforms.current)
    # current() already ran trust.is_wsl() on Linux. Do not re-probe the kernel.
    if system == "windows" and sys.platform.startswith("linux"):
        system = "wsl"
    h = Host(system)
    h.language = read(ui_language, system)
    items = h.items
    items["python"] = read(lambda: version(".".join(map(str, sys.version_info[:3]))))
    if system == "wsl":
        return h
    tools = "uv docker git"
    if system == "windows":
        h.release, h.windows11 = read(windows_version, default=(UNKNOWN, None))
        h.cpu = read(
            lambda: architecture(
                os.environ.get("PROCESSOR_ARCHITEW6432")
                or os.environ.get("PROCESSOR_ARCHITECTURE", "")
            )
        )
        tools += " certutil"
    elif system in ("macos", "linux"):
        uname = read(os.uname, default=None)
        if uname:
            h.cpu = architecture(uname.machine)
        if system == "macos":
            h.release = read(lambda: version(platform.mac_ver()[0]))
            h.model = read(mac_model)
            if h.model in ("apple", "m5"):
                h.cpu = "arm64"
            tools += " security openssl"
        else:
            h.release = version(uname.release) if uname else UNKNOWN
            tools += " make cc openssl certutil flatpak bash xauth mcookie setsid timeout sha256sum"
            uid = read(os.geteuid, default=None)
            items["nonroot"] = UNKNOWN if uid is None else (FOUND if uid else MISSING)
            items["desktop"] = read(desktop)
            items["runtime"] = read(runtime, uid)
    for key in tools.split():
        items[key] = read(lambda name: FOUND if shutil.which(name) else MISSING, key)
    items["compose"] = items["docker"]
    for key in ("uv", "docker", "compose", "bash"):
        if items.get(key) == FOUND:
            items[key] = read(tool_version, key)
    items["wechat"] = UNKNOWN
    if system in ("macos", "windows") or items.get("flatpak") == FOUND:
        items["wechat"] = read(wechat, system)
    for number in (config.DEFAULT_PROXY_PORT, config.DEFAULT_SERVER_PORT):
        items[str(number)] = read(port, number)
    return h


def guide_path(guide, t):
    suffix = ".en" if t is EN else ""
    return f"docs/install/{guide}{suffix}.md"


def plan_rows(t):
    for i, (guide, _, _) in enumerate(PLANS, 1):
        name = t["docker_plan" if guide == "docker" else guide]
        record = t["native_record" if i <= 3 else guide + "_record"]
        yield i, guide, name, record


def report(h, t, override):
    system = h.system
    title = platforms.SUPPORT[system].name if system in platforms.SUPPORT else t[system]
    if system == "windows" and h.windows11:
        title += " 11"
    lang = UNKNOWN if system == "wsl" else h.language
    print(
        t["system"],
        title,
        "·",
        t["kernel" if system == "linux" else "version"],
        t.get(h.release, h.release),
        "· CPU",
        t.get(h.cpu, h.cpu),
        "·",
        t["language"],
        t[UNKNOWN] if lang == UNKNOWN else lang,
    )
    if h.language == UNKNOWN:
        print(t["unknown_language" if override else "fallback"])
    if system == "macos":
        print("Mac", t[h.model])
    keys = ("python", "uv", "docker", "compose", "wechat", "8899", "8080")
    print(" · ".join(item_text(h, key, t) for key in keys))
    print(t["limit"])
    for number, guide, name, record in plan_rows(t):
        group, reasons = assess(h, number, t)
        print(f"{number}. {name} [{t[group]}]", ", ".join(reasons))
        print("  ", t["history"], record)
        print("  ", t["scope"], t[guide + "_scope"])
        path = guide_path(guide, t)
        print("  ", path, f"{REPO}/blob/main/{path}")


@dataclass
class Progress:
    path: str = ""
    manual: str = ""
    verified: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    uncertain: tuple[str, ...] = ()
    later: tuple[str, ...] = ()

    def summary(self, t):
        print(t["stop"])
        if not self.path:
            return
        print(t["verified"], " · ".join(t[k] for k in self.verified) or "—")
        print(t["pending"], " · ".join(t[k] for k in self.pending + self.later) or "—")
        print(t["uncertain"], " · ".join(t[k] for k in self.uncertain) or "—")
        print(t["resume"])
        if self.manual:
            print(self.manual)
        print(self.path, f"{REPO}/blob/main/{self.path}")


def command(args):
    t = ZH if args.lang == "zh" else EN
    progress = Progress()
    try:
        h = probe()
        if not args.lang and h.language.split("-")[0] == "zh":
            t = ZH
        if sys.stdout is None or getattr(sys.stdout, "closed", False):
            with redirect_stdout(sys.stderr):
                report(h, t, args.lang)
                if not args.check:
                    print(t["again"], "wx-dlh setup")
            return 0
        report(h, t, args.lang)
        if args.check:
            return 0
        if not all(read(lambda s: s.isatty(), s, default=False) for s in (sys.stdin, sys.stdout)):
            print(t["again"], "wx-dlh setup")
            return 0
        code = guide(h, t, progress)
    except KeyboardInterrupt:
        code = 130
    except (EOFError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        code = 1
    if code in (1, 130):
        with suppress(OSError, ValueError):
            progress.summary(t)
    return code


def file_info(path):
    """Absence is the only harmless error. Never follow a replacement symlink."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise trust.TrustError("link")
    return info


def local_pair(system, docker):
    directory = Path.home() / ".config" / "wx-dlh" / "ca"
    dotenv = Path(".env")
    info = file_info(dotenv)
    if info and not stat.S_ISREG(info.st_mode):
        raise trust.TrustError("dotenv")
    settings = config.read_dotenv(dotenv) if info else {}
    for source in (os.environ, settings):
        if (
            source.get("WX_DLH_CA_DIR")
            or source.get("XDG_CONFIG_HOME")
            or (docker and source.get("WX_DLH_CA_HOST_DIR"))
        ):
            raise trust.TrustError("override")
    uid = os.geteuid() if system == "macos" else None
    if uid == 0:
        raise trust.TrustError("root")
    for path in (directory.parent.parent, directory.parent, directory):
        info = file_info(path)
        if info and (
            not stat.S_ISDIR(info.st_mode)
            or (uid is not None and (info.st_uid != uid or info.st_mode & 0o022))
        ):
            raise trust.TrustError("directory")
        if uid is not None and info and not os.access(path, os.W_OK | os.X_OK):
            raise trust.TrustError("permissions")
    cert = ca.cert_path(directory)
    public, key = file_info(cert), file_info(ca.key_path(directory))
    if not public and not key:
        legacy = directory.parent.parent / ca.LEGACY_DIR_NAME
        if (file_info(legacy) and file_info(legacy / "ca")) or (info and any(directory.iterdir())):
            raise trust.TrustError("legacy or incomplete")
        return None
    for part in (public, key):
        if (
            not part
            or not stat.S_ISREG(part.st_mode)
            or (uid is not None and (part.st_uid != uid or part.st_mode & 0o022))
        ):
            raise trust.TrustError("pair")
    return cert


def store_query(argv, *, timeout=None):
    try:
        result = run_query(argv)
    except (OSError, subprocess.SubprocessError):
        # Trust._ask otherwise converts this to an empty answer, allowing a
        # fallback login keychain that we were unable to verify.
        raise trust.TrustError("store unavailable") from None
    if argv[1] == "login-keychain" and (
        result.returncode or "\ufffd" in result.stdout or not result.stdout.strip().strip('"')
    ):
        # Trust's fallback path is useful for manual installs but cannot prove absence.
        raise trust.TrustError("login keychain")
    if re.search(r"sha-?1\b.*:.*\ufffd", result.stdout, re.I):
        raise trust.TrustError("unreadable fingerprint")
    return result


def windows_query(argv, **kwargs):
    result = store_query(argv, **kwargs)
    if result.returncode == 0:
        # The label is localized. If certutil supplies a SHA-1 line, it must agree
        # with the fingerprint passed to -store, even on a successful exit.
        for line in result.stdout.splitlines():
            if re.search(r"sha-?1\b", line, re.I):
                value = re.sub(r"[\s:]", "", line.split(":", 1)[-1]).upper()
                if re.fullmatch("[0-9A-F]{40}", value) and value != argv[-1]:
                    raise CertificateMismatch
    return result


class CertificateMismatch(trust.TrustError):
    """The store returned a different certificate for a fingerprint lookup."""


def check_name(system, login=None):
    """A fingerprint miss could be another CA with the same name. Never replace it."""
    if system == "macos":
        login = login or query("security", "login-keychain").strip('"')
        if not login:
            return UNKNOWN
        result = store_query(["security", "find-certificate", "-Z", "-c", "mitmproxy", login])
        absent = result.returncode == trust.MACOS_NOT_FOUND
    else:
        result = store_query(["certutil", "-store", "Root", "mitmproxy"])
        absent = result.returncode & 0xFFFFFFFF in (trust.NTE_NOT_FOUND, trust.CRYPT_E_NOT_FOUND)
    if absent:
        return MISSING
    return "mismatch" if result.returncode == 0 else UNKNOWN


def linux_anchor(store):
    """Only inspect the two distro anchor names, never the default NSS stores."""
    store.read_cert()
    target = store._anchor_dir()
    if target is None:
        return UNKNOWN
    status = MISSING
    for name in (trust.NICKNAME, trust.LEGACY_NICKNAME):
        anchor = target[0] / f"{name}.crt"
        info = file_info(anchor)
        if info is None:
            continue
        if not stat.S_ISREG(info.st_mode):
            return UNKNOWN
        actual = trust.fingerprint(anchor)
        if not actual:
            return UNKNOWN
        if actual != store.sha256:
            return "mismatch"
        status = "match"
    return status


def certificate_state(system, docker):
    cert = local_pair(system, docker)
    if cert is None:
        if docker or system == "linux":
            return "no_cert" if docker else "new", ""
        status = check_name(system)
        return "new" if status == MISSING else status, ""

    output = io.StringIO()
    target = "keychain" if system == "macos" else "system"
    store = trust.Trust(
        system,
        cert,
        home=Path.home(),
        native_windows=system == "windows",
        which=shutil.which,
        anchor_dirs=trust.ANCHOR_DIRS,
        run=windows_query if system == "windows" else store_query,
        out=output,
        err=io.StringIO(),
    )
    if system == "linux":
        return linux_anchor(store), store.sha256
    # apply("list") validates the public certificate. True only means the query ran.
    try:
        if not store.apply("list", [target]):
            return UNKNOWN, ""
    except CertificateMismatch:
        return "mismatch", store.sha256
    lines = [s for s in output.getvalue().splitlines() if s.startswith(f"[{target}] ")]
    if len(lines) == 1 and lines[0].startswith(f"[{target}] not in "):
        login = lines[0].removeprefix("[keychain] not in ") if system == "macos" else None
        return check_name(system, login), store.sha256
    if len(lines) != 1 or not lines[0].startswith(f"[{target}] in "):
        return UNKNOWN, store.sha256
    if system == "macos" and store_query(["security", "verify-cert", "-c", str(cert)]).returncode:
        return "untrusted", store.sha256
    return "match", store.sha256


def certificate(system, docker):
    return read(certificate_state, system, docker, default=(UNKNOWN, ""))


INSTALL_CA = ["wx-dlh", "ca", "--install"]
SYSTEM_CA = " ".join([*INSTALL_CA, "--system"])
CONTAINER_CA = r'certutil -addstore Root "$env:USERPROFILE\.config\wx-dlh\ca\mitmproxy-ca-cert.pem"'
LINUX_WECHAT = "https://linux.weixin.qq.com/"
WECHAT = "https://www.wechat.com/"
DESKTOP = "https://docs.docker.com/desktop/"
ENGINE = "https://docs.docker.com/engine/install/"
UV = "https://docs.astral.sh/uv/getting-started/installation/"
PROXY = f"{config.DEFAULT_PROXY_HOST} {config.DEFAULT_PROXY_PORT}"
DASHBOARD = f"http://{config.DEFAULT_SERVER_HOST}:{config.DEFAULT_SERVER_PORT}"


def ask(prompt):
    print(prompt, end=" ", flush=True)
    return input().strip()


def yes(prompt):
    return ask(prompt + " [y/N]").lower() in ("y", "yes")


def manual_command(system, t, command):
    module = command.replace("wx-dlh", ".venv/bin/python -m wx_dlh", 1)
    return command if system == "windows" else f"{command}\n{t['or']}\n{module}"


def verify_ca(system, docker, t, progress):
    automatic = system == "macos" and not docker
    stores = {"macos": "trust", "windows": "machine_ca", "linux": "system_ca"}
    target = "container_trust" if docker else stores[system]
    prior = progress.uncertain

    def record(state, current, attempted=(), pending=()):
        verified = ("pair",) if current else ()
        uncertain = prior
        if current or state == "new" or "generate" in attempted:
            uncertain = tuple(step for step in prior if step != "generate")
        if state == "match" and current:
            verified += (target,)
            pending = ()
        elif state == "new":
            pending = ("generate", target)
        elif state in (MISSING, "no_cert"):
            pending = (target,)
        elif state == "untrusted" and attempted:
            uncertain += (target,)
        else:
            if current:
                pending = tuple(step for step in pending if step != "generate")
                attempted = tuple(step for step in attempted if step != "generate")
            uncertain += (*attempted, "ca_state")
        progress.verified, progress.pending, progress.uncertain = verified, pending, uncertain
        return pending

    def read_state(fingerprint="", attempted=(), pending=()):
        try:
            state, current = certificate(system, docker)
        except KeyboardInterrupt:
            record(UNKNOWN, "", attempted, pending)
            raise
        if fingerprint and current and current != fingerprint:
            return "mismatch", ""
        return state, current

    progress.manual = manual_command(system, t, "wx-dlh setup")
    before = read_state()
    status, fingerprint = before
    changes = record(*before)
    if status not in (MISSING, "new", "match"):
        print(t["unsafe" if status == UNKNOWN else status])
        return False
    if status == "match":
        print(t["trusted"])
    if automatic and not shutil.which("wx-dlh"):
        progress.pending = ("install_tool", *changes)
        if changes:
            progress.manual = manual_command(system, t, " ".join(INSTALL_CA))
        print(t["no_command"])
        return False
    if status == "match":
        return True
    print(t["existing" if status == MISSING else "generate"])
    if system == "macos":
        print(t["trust"], t["authorize"])
        progress.manual = "scripts/trust-ca.sh" if docker else " ".join(INSTALL_CA)
    elif system == "windows":
        print(t["machine"])
        progress.manual = CONTAINER_CA if docker else SYSTEM_CA
    else:
        print(t["anchor"])
        progress.manual = manual_command(system, t, SYSTEM_CA)
    print(progress.manual)
    if automatic:
        for change in changes:
            if not yes(t[change] + " " + t["confirm"]):
                return False
        check, current = read_state(fingerprint, pending=changes)
        if (check, current) != before:
            record(check, current, pending=changes)
            print(t["mismatch"])
            return False
        progress.pending, progress.uncertain = (), changes
        try:
            result = trust.run_default(INSTALL_CA, stdin=subprocess.DEVNULL, errors="replace")
        except OSError as error:
            record(*before)
            if isinstance(error, FileNotFoundError):
                progress.pending = ("install_tool", *changes)
                progress.manual = manual_command(system, t, progress.manual)
            print(t["launch"])
            return False
        if result.returncode in (-2, 130):
            raise KeyboardInterrupt
        if result.returncode:
            print(t["failed"])
            return False
    else:
        progress.uncertain += changes
        progress.pending = ("readback",)
        if not yes(t["check_again"]):
            return False
    after, current = read_state(fingerprint, attempted=changes)
    record(after, current, changes)
    if after == "match" and current:
        print(t["trusted"])
        return True
    messages = {UNKNOWN: "unsafe", MISSING: "no_match"}
    print(t["mismatch" if fingerprint and after == "new" else messages.get(after, after)])
    return False


def guide(h, t, progress):
    answer = ask(t["choose"])
    if answer not in ("1", "2", "3", "4", "5", "6"):
        print(t["invalid"])
        return 2 if answer else 1
    number = int(answer)
    system = h.system
    group, reasons = assess(h, number, t)
    plan = PLANS[number - 1][0]
    path = progress.path = guide_path(plan, t)
    if group in ("needs", "unsupported"):
        progress.pending = ("docker_plan" if number == 4 else plan,)
    print(t[group], ", ".join(reasons))
    print(path, f"{REPO}/blob/main/{path}")
    if number == 6 or group == "unsupported":
        return 0 if group == "ready" else 1
    if group == "needs":
        if system != "wsl":
            print(t["solve"])
            if number != 5:
                print(LINUX_WECHAT if system == "linux" else WECHAT)
            if number in (4, 5):
                print(ENGINE if system == "linux" else DESKTOP)
            if number <= 3:
                print(UV, "https://www.python.org/downloads/")
            if number == 1 and h.items.get("uv") in (MISSING, UNKNOWN):
                print("https://brew.sh/")
        return 1

    print(t["manual"])
    if number in (1, 2):
        progress.later = ("native_steps",)
        if os.environ.get("WX_DLH_BOOTSTRAP") != "1":
            print(t["install"], "PowerShell" if number == 2 else "")
            print(f'uv tool install --python 3.12 "wx-dlh @ {REPO}/archive/refs/heads/main.zip"')
            print("wx-dlh --version")
        if not verify_ca(system, False, t, progress):
            return 1
        print(t["start"])
        print(
            "mkdir -p ~/wx-dlh && cd ~/wx-dlh"
            if number == 1
            else r"mkdir -Force ~\wx-dlh; cd ~\wx-dlh"
        )
        print("wx-dlh capture")
    else:
        if number == 3:
            print(t["deps"], "git make cc openssl certutil flatpak · Python ≥ 3.11", t["or"], "uv")
        print(t["checkout"])
        print("git clone", REPO)
        print("cd at_wxclip")
        if number == 3:
            print(BUILD)
            print(t["flat_ca"])
            progress.manual = ".venv/bin/python -m wx_dlh ca --install"
            progress.uncertain = ("repo", "build", "generate", "user_ca")
            progress.later = ("linux_steps",)
            print(progress.manual)
            if yes(t["optional"]) and not verify_ca(system, False, t, progress):
                return 1
            print(t["start"])
            print(".venv/bin/python -m wx_dlh capture")
        elif number == 4:
            if system == "linux":
                print("mkdir -p ~/.config/wx-dlh/ca captures downloads processed")
            print(t["compose_start"])
            progress.manual = "docker compose up -d --build\ndocker compose logs proxy"
            progress.pending, progress.uncertain = ("container_trust",), ("repo", "containers")
            progress.later = ("docker_steps",)
            print(progress.manual)
            print(t["container_ca"])
            if system == "linux":
                print("scripts/trust-ca.sh")
            elif not yes(t["compose_check"]) or not verify_ca(system, True, t, progress):
                return 1
        else:
            print(t["gateway"], LINUX_WECHAT, "sha256sum")
            print(t["params"])
            print("bash scripts/gateway.sh")
            print(t["save"], "proxy", config.DEFAULT_PROXY_PORT)
            print(t["scan"])
            print(t["panel"], DASHBOARD)
            print(t["gateway_off"])
            return 0

    if system == "linux":
        print(t["persist"])
        print("scripts/run-wechat-proxied.sh --persist")
        print(t["linux_proxy"], PROXY)
    else:
        quit_step = t["quit_mac" if system == "macos" else "quit_win"]
        print(quit_step)
        print(t["gear"], PROXY)
    print(t["play"])
    if number == 4:
        print(t["panel"], DASHBOARD)
        print("docker compose down")
    if system == "linux":
        print(t["linux_warning"].format(capture=t["capture_stop"] if number == 3 else ""))
        print(t["reset"])
        print("scripts/run-wechat-proxied.sh --reset")
        print(t["linux_off"])
    else:
        print(t["off"].format(quit=quit_step))
    return 0
