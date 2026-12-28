"""Single-host trial. No Docker, display, real trust store, login or sockets."""

import base64
import hashlib
import json
import runpy
import shutil
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from ipaddress import ip_network
from pathlib import Path

import pytest
import test_docker
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from mitmproxy.certs import create_ca
from ruamel.yaml import YAML

from wx_dlh import __main__ as cli
from wx_dlh import ca, proxy, server
from wx_dlh.capture import parse_event

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
RECIPE = SCRIPTS / "Dockerfile.wechat"
DISPLAY_RECIPE = SCRIPTS / "Dockerfile.display"
GATEWAY = SCRIPTS / "gateway.sh"
LAUNCH = SCRIPTS / "wechat-entrypoint.sh"
URL = "https://dldir1v6.qq.com/weixin/Universal/Linux/WeChatLinux_x86_64.deb"
DIGEST = hashlib.sha256(b"synthetic package").hexdigest()
SHIM = "libwx-dlh-appex-flags.so"


def stub(directory, name, body):
    path = directory / name
    path.write_text(f"#!/bin/sh\nset -eu\n{body}\n")
    path.chmod(0o755)


@pytest.mark.parametrize(
    "url,digest,allowed",
    [
        (URL, DIGEST, True),
        ("", DIGEST, False),
        (URL, "", False),
        (URL, "0" * 64, False),
        (URL, DIGEST + "  wechat.deb\n", False),
        (URL.replace("https:", "http:"), DIGEST, False),
        (URL.replace(".qq.com", ".qq.com.example"), DIGEST, False),
    ],
    ids=["valid", "missing-url", "missing-digest", "wrong-digest", "extra-line", "http", "host"],
)
def test_package_gate_precedes_install(tmp_path, url, digest, allowed):
    """Run just the recipe's fetch/verify step. Only the fake fetcher can supply bytes."""
    recipe = RECIPE.read_text().replace("\\\n", " ")
    fetch = next(
        line
        for line in recipe.splitlines()
        if line.startswith("RUN ") and "$WECHAT_DEB_URL" in line
    )
    assert "ARG WECHAT_DEB_URL\n" in recipe and "ARG WECHAT_DEB_SHA256\n" in recipe
    assert recipe.index(fetch) < recipe.index("COPY --from=build /build/wechat.deb")
    install = recipe.split("COPY --from=build /build/wechat.deb")[1]
    assert "apt-get install" in install and "/tmp/wechat.deb" in install
    stub(tmp_path, "curl", 'printf "synthetic package" > wechat.deb')
    for tool in ("sha256sum", "grep"):
        (tmp_path / tool).symlink_to(shutil.which(tool))
    result = subprocess.run(
        ["/bin/sh", "-c", fetch.removeprefix("RUN ")],
        cwd=tmp_path,
        env={"PATH": str(tmp_path), "WECHAT_DEB_URL": url, "WECHAT_DEB_SHA256": digest},
        capture_output=True,
    )
    assert (result.returncode == 0) == allowed, result.stderr


@pytest.mark.parametrize(
    "output,code,allowed",
    [
        ("libatomic.so.1 => /lib/libatomic.so.1", 0, True),
        ("libx.so => not found", 0, False),
        ("", 1, False),
    ],
    ids=["complete", "missing-library", "missing-file"],
)
def test_client_runtime_libraries(tmp_path, output, code, allowed):
    runtime = (
        RECIPE.read_text().replace("\\\n", " ").split("COPY --from=build /build/wechat.deb")[1]
    )
    install = next(line for line in runtime.splitlines() if "apt-get install" in line)
    assert "libatomic1" in install.split()
    check = next(
        line for line in runtime.splitlines() if line.startswith("RUN ") and "ldd " in line
    )
    assert runtime.index(install) < runtime.index(check)
    stub(tmp_path, "ldd", 'printf "%s\\n" "$@" >> checked\necho "$OUTPUT"\nexit "$CODE"')
    result = subprocess.run(
        ["/bin/sh", "-c", check.removeprefix("RUN ")],
        cwd=tmp_path,
        env={"PATH": str(tmp_path), "OUTPUT": output, "CODE": str(code)},
        capture_output=True,
    )
    assert (result.returncode == 0) == allowed, result.stderr
    if allowed:
        assert set((tmp_path / "checked").read_text().splitlines()) == {
            "/opt/wechat/wechat",
            "/opt/wechat/RadiumWMPF/runtime/WeChatAppEx",
        }


@pytest.fixture(scope="module")
def certificate():
    _, cert = create_ca("test", "offline", 2048)
    return cert


def invalid_certificate(failure):
    """Isolate the CA constraint and expiry checks with otherwise valid self-signatures."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "offline")])
    now = datetime.now(UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=2))
        .not_valid_after(now + timedelta(days=-1 if failure == "expired" else 1))
        .add_extension(x509.BasicConstraints(ca=failure != "non-ca", path_length=None), True)
        .sign(key, hashes.SHA256())
        .public_bytes(Encoding.PEM)
    )


@pytest.fixture
def client(tmp_path, certificate):
    """Only local PEM operations are real. A closed PATH prevents accidental live probes."""
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("openssl", "cmp", "grep", "base64", "mkdir", "timeout"):
        (tools / name).symlink_to(shutil.which(name))
    stub(tools, "sleep", ":")
    stub(tools, "openbox", ":")
    stub(tools, "xdpyinfo", '[ "$FAIL" != display ]')
    stub(tools, "env", '[ "$FAIL" != loader ] || echo "preload ignored" >&2')
    stub(tools, "cat", 'printf "synthetic roots\\n"; /bin/cat "$2"')
    stub(
        tools,
        "curl",
        """echo "probe $*" >> calls
[ "$FAIL" != unavailable ] || exit 7
[ "$FAIL" != wrong ] || exit 0
echo 'wx-dlh 0.0 proxy is intercepting gateway.invalid'""",
    )
    stub(
        tools,
        "certutil",
        """echo "trust $*" >> calls
case " $* " in
  *" -A "*) [ "$FAIL" != import ] ;;
  *" -L "*) [ "$FAIL" = mismatch ] || /bin/cat expected.der ;;
  *" -V "*) [ "$FAIL" != verify ] ;;
esac""",
    )
    stub(
        tools,
        "dbus-run-session",
        """echo "launch $* $http_proxy $https_proxy $no_proxy $WX_DLH_APPEX_FLAGS" >> calls
[ "$HTTP_PROXY" = "$http_proxy" ] && [ "$HTTPS_PROXY" = "$http_proxy" ]
[ "$ALL_PROXY" = "$http_proxy" ] && [ "$all_proxy" = "$http_proxy" ]
[ "$NO_PROXY" = "$no_proxy" ] && [ -s "$SSL_CERT_FILE" ]""",
    )
    (tmp_path / SHIM).write_bytes(b"shim placeholder")
    (tmp_path / "expected.der").write_bytes(certificate.public_bytes(Encoding.DER))
    pem = tmp_path / "ca/mitmproxy-ca-cert.pem"
    pem.parent.mkdir()
    pem.write_bytes(certificate.public_bytes(Encoding.PEM))
    calls = tmp_path / "calls"
    calls.touch()

    def run(**env):
        assert LAUNCH.is_file()
        result = subprocess.run(
            ["/bin/bash", str(LAUNCH)],
            cwd=tmp_path,
            env={
                "HOME": str(tmp_path),
                "PATH": str(tools),
                "ALL_PROXY": "http://unwanted.invalid",
                "NO_PROXY": "*",
                "FAIL": "",
                **env,
            },
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result, calls.read_text().splitlines()

    return pem, run


@pytest.mark.parametrize("private_ip", [False, True], ids=["service", "private-ip"])
def test_client_launches_once_with_gateway_trust(client, certificate, private_ip, stack):
    pem, run = client
    assert (
        stack["services"]["client"]["environment"]["WX_DLH_GATEWAY"] == "${WX_DLH_GATEWAY:-proxy}"
    )
    address = (
        stack["services"]["proxy"]["networks"]["default"]["ipv4_address"] if private_ip else "proxy"
    )
    result, calls = run(**({"WX_DLH_GATEWAY": address} if private_ip else {}))
    assert result.returncode == 0, result.stderr
    proxy = f"http://{address}:8899"
    assert proxy in calls[0] and "--max-time 2" in calls[0] and "/__wx-dlh/ping" in calls[0]
    assert any("-A" in line and "C,," in line and "mitmproxy-ca-cert.pem" in line for line in calls)
    spki = certificate.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    expected = base64.b64encode(hashlib.sha256(spki).digest()).decode()
    launches = [line for line in calls if line.startswith("launch ")]
    assert launches == [
        f"launch -- env LD_PRELOAD={pem.parents[1]}/{SHIM} wechat "
        f"{proxy} {proxy} localhost,127.0.0.1 --ignore-certificate-errors-spki-list={expected}"
    ]


@pytest.mark.parametrize(
    "failure",
    [
        "missing",
        "invalid",
        "non-ca",
        "expired",
        "key",
        "bundle",
        "import",
        "mismatch",
        "verify",
        "display",
        "shim",
        "loader",
        "unavailable",
        "wrong",
    ],
)
def test_client_fails_closed(client, failure):
    pem, run = client
    if failure == "missing":
        pem.unlink()
    if failure == "invalid":
        pem.write_bytes(b"not X.509")
    if failure in ("non-ca", "expired"):
        pem.write_bytes(invalid_certificate(failure))
    if failure == "key":
        pem.write_bytes(pem.read_bytes() + b"-----BEGIN PRIVATE KEY-----\n")
    if failure == "bundle":
        pem.write_bytes(pem.read_bytes() * 2)
    if failure == "shim":
        (pem.parents[1] / SHIM).unlink()
    result, calls = run(FAIL=failure)
    assert result.returncode == 1
    assert not any(line.startswith("launch ") for line in calls)
    if failure not in ("import", "mismatch", "verify"):
        assert not any(line.startswith("trust ") for line in calls)
    if failure == "non-ca":
        assert "expected a CA" in result.stderr
    if failure == "expired":
        assert "invalid gateway CA" in result.stderr
    if failure in ("unavailable", "wrong"):
        assert 1 < len(calls) <= 10


@pytest.mark.parametrize("address", ["0.0.0.0", "::", "[::]", "8.8.8.8", "proxy:89", "other"])
def test_client_rejects_unknown_destination(client, address):
    _, run = client
    result, calls = run(WX_DLH_GATEWAY=address)
    assert result.returncode != 0 and not calls


def test_client_and_gateway_build_allowlists(monkeypatch):
    excluded = [
        "mitmproxy-ca.pem",
        "ca/mitmproxy-ca-cert.pem",
        "auth.key",
        "wechat.deb",
        ".env",
        ".Xauthority",
        "desktop.auth",
        "nested.auth",
        "x11/X90",
        "sound/pulse/native",
        "wx-dlh.test/desktop.auth",
        "gateway.sh",
        "gateway-sound.sh",
        ".xwechat/Cookies",
        "xwechat_files/login.db",
        ".pki/nssdb/key4.db",
        "traffic-test.jsonl",
        "captures/captures-test.jsonl",
        "flows-test.mitm",
        "downloads/clip.mp4",
        "gateway-ca.py",
        "wechat-seccomp.json",
    ]
    assert not any(
        test_docker.context_takes(p + name) for p in ("", "scripts/") for name in excluded
    )
    rules = (SCRIPTS / ".dockerignore").read_text().splitlines()
    monkeypatch.setattr(test_docker, "dockerignore", lambda: rules)
    assert not any(test_docker.context_takes(name) for name in excluded)
    assert test_docker.allowlisted() == {
        RECIPE.name,
        DISPLAY_RECIPE.name,
        LAUNCH.name,
        "appex-flags-preload.c",
    }
    recipe = RECIPE.read_text()
    assert "COPY appex-flags-preload.c ." in recipe
    assert f"-o {SHIM} appex-flags-preload.c -ldl" in recipe
    assert f"COPY --from=build /build/{SHIM} ." in recipe
    assert "USER wechat" in recipe and 'ENTRYPOINT ["/bin/bash", "wechat-entrypoint.sh"]' in recipe


def test_only_public_ca_is_exported(tmp_path, certificate):
    export = runpy.run_path(str(SCRIPTS / "gateway-ca.py"))["export_ca"]
    public = tmp_path / "public"
    public.mkdir()
    pem = certificate.public_bytes(Encoding.PEM)
    key = b"-----BEGIN PRIVATE KEY-----\n"
    ca.key_path(tmp_path).write_bytes(key + pem)
    with pytest.raises(FileNotFoundError):
        export(tmp_path, public)
    for bad in (b"invalid", pem + key, key + pem, pem * 2):
        ca.cert_path(tmp_path).write_bytes(bad)
        with pytest.raises(ValueError):
            export(tmp_path, public)
    assert not list(public.iterdir())
    ca.cert_path(tmp_path).write_bytes(pem)
    export(tmp_path, public)
    export(tmp_path, public)
    assert list(public.iterdir()) == [ca.cert_path(public)]
    assert ca.cert_path(public).read_bytes() == pem
    ca.cert_path(public).write_bytes(b"stale")
    with pytest.raises(ValueError):
        export(tmp_path, public)
    ca.cert_path(public).write_bytes(pem)
    ca.key_path(public).write_bytes(key)
    with pytest.raises(ValueError):
        export(tmp_path, public)


@pytest.fixture
def stack():
    return YAML(typ="safe").load(ROOT / "compose.gateway.yaml")


def test_client_seccomp(stack):
    services = stack["services"]
    assert services["client"].get("security_opt") == ["seccomp:./scripts/wechat-seccomp.json"]
    for name in ("proxy", "dashboard"):
        assert "security_opt" not in services[name]
    forbidden = {"privileged", "cap_add", "devices", "pid", "userns_mode", "volumes_from"}
    for name, service in services.items():
        assert forbidden.isdisjoint(service)
        assert service.get("network_mode") == ("none" if name == "display" else None)
        assert service.get("ipc") == {"client": "service:display", "display": "shareable"}.get(name)
        assert "--no-sandbox" not in str(service)
    for path in (RECIPE, LAUNCH, SCRIPTS / "appex-flags-preload.c"):
        assert "--no-sandbox" not in path.read_text()

    profile = json.loads((SCRIPTS / "wechat-seccomp.json").read_text())
    assert profile["defaultAction"] == "SCMP_ACT_ERRNO"
    approved = {"names": ["clone", "clone3", "setns", "unshare"], "action": "SCMP_ACT_ALLOW"}
    assert profile["syscalls"].count(approved) == 1
    profile["syscalls"].remove(approved)
    # Docker Engine 29.10.0 default.json with just these four names removed.
    baseline = json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(baseline).hexdigest() == (
        "15c0aa0d452655cb46739817f7a94797837ff91a08f4df4dd4a6448780bdfcee"
    )


def test_trial_subnet(stack):
    (config,) = stack["networks"]["default"]["ipam"]["config"]
    subnet = ip_network(config["subnet"])
    assert subnet.is_private
    pools = [ip_network(f"172.{n}.0.0/16") for n in range(17, 32)]
    assert not any(subnet.overlaps(pool) for pool in [*pools, ip_network("192.168.0.0/16")])
    assert config == {"subnet": "10.213.26.0/28"}
    for index, name in enumerate(("proxy", "dashboard", "client"), start=2):
        network = stack["services"][name]["networks"]["default"]
        assert network["ipv4_address"] == str(subnet[index])


def bind(source, target, *, writable=False):
    return {
        "type": "bind",
        "source": source,
        "target": target,
        "read_only": not writable,
        "bind": {"create_host_path": False},
    }


RUNTIME = "${WX_DISPLAY_DIR:?run scripts/gateway.sh}"
HOST_DISPLAY = "${WX_HOST_DISPLAY_NUM:?run scripts/gateway.sh}"
HOST_UID = "${WECHAT_UID:?run scripts/gateway.sh}"
NESTED_AUTH = bind(f"{RUNTIME}/nested.auth", "/run/xephyr.auth")


def test_private_mounts_and_services(stack):
    services = stack["services"]
    assert set(services) == {"proxy", "dashboard", "display", "client"}
    proxy_service, dashboard, client = (services[s] for s in ("proxy", "dashboard", "client"))
    assert proxy_service["build"] == "."
    assert proxy_service["image"] == dashboard["image"]
    assert client["build"]["context"] == "./scripts"
    assert client["build"]["dockerfile"] == RECIPE.name
    for arg in ("WECHAT_DEB_URL", "WECHAT_DEB_SHA256"):
        assert client["build"]["args"][arg].startswith(f"${{{arg}:?")
    assert client["platform"] == "linux/amd64"
    assert client["build"]["args"]["WECHAT_UID"] == HOST_UID
    assert "user" not in client and client["hostname"] == "wxclient"
    assert "shm_size" not in client
    assert client["environment"] == {
        "WX_DLH_GATEWAY": "${WX_DLH_GATEWAY:-proxy}",
        "DISPLAY": ":90",
        "XAUTHORITY": "/run/xephyr.auth",
    }
    for service in services.values():
        assert "restart" not in service
        assert service["pull_policy"] == "never"
        assert "pulse" not in str(service).lower() and "pipewire" not in str(service).lower()
    assert proxy_service["volumes"] == [
        "private-ca:/data/ca",
        "records:/data/captures",
        "public-ca:/run/gateway-ca",
        bind("./scripts/gateway-ca.py", "/opt/gateway-ca.py"),
    ]
    assert proxy_service["healthcheck"]["test"] == ["CMD", "python", "/opt/gateway-ca.py"]
    assert set(dashboard["volumes"]) == {"records:/data/captures:ro", "downloads:/data/downloads"}
    assert client["depends_on"] == {
        "proxy": {"condition": "service_healthy"},
        "dashboard": {"condition": "service_started"},
        "display": {"condition": "service_healthy"},
    }
    assert client["volumes"] == [
        "profile:/home/wechat",
        "public-ca:/opt/gateway-client/ca:ro",
        bind(f"{RUNTIME}/x11/X90", "/tmp/.X11-unix/X90"),
        NESTED_AUTH,
    ]
    assert all(not options for options in stack["volumes"].values())


def test_display_owns_shared_memory_and_only_desktop_access(stack):
    display = stack["services"]["display"]
    assert display["build"] == {"context": "./scripts", "dockerfile": DISPLAY_RECIPE.name}
    recipe = DISPLAY_RECIPE.read_text()
    assert "FROM debian:bookworm-slim" in recipe and "xserver-xephyr" in recipe
    assert display["user"] == f"{HOST_UID}:{HOST_UID}"
    assert display["hostname"] == "wxclient"
    assert display["shm_size"] == "512m"
    assert display["cap_drop"] == ["ALL"]
    assert display["security_opt"] == ["no-new-privileges:true"]
    assert {"ports", "expose", "networks"}.isdisjoint(display)
    assert display["environment"] == {
        "DISPLAY": f":{HOST_DISPLAY}",
        "XAUTHORITY": "/run/desktop.auth",
    }
    assert display["volumes"] == [
        bind(f"{RUNTIME}/x11", "/tmp/.X11-unix", writable=True),
        bind(f"/tmp/.X11-unix/X{HOST_DISPLAY}", f"/tmp/.X11-unix/X{HOST_DISPLAY}"),
        bind(f"{RUNTIME}/desktop.auth", "/run/desktop.auth"),
        NESTED_AUTH,
    ]
    assert display["command"][:-1] == [
        "Xephyr",
        ":90",
        "-screen",
        "1280x900",
        "-auth",
        "/run/xephyr.auth",
        "-nolisten",
        "tcp",
        "-noreset",
        "-title",
    ]
    assert display["command"][-1]
    check = display["healthcheck"]
    assert check["test"][0] == "CMD-SHELL"
    assert "test -S /tmp/.X11-unix/X90" in check["test"][1]
    assert "XAUTHORITY=/run/xephyr.auth xdpyinfo -display :90" in check["test"][1]
    assert "x11-utils" in recipe
    assert check["timeout"] and check["interval"] and 0 < check["retries"] <= 30
    for unsafe in ("xhost +", " -ac", "-extension MIT-SHM", "NO_MITSHM"):
        assert unsafe not in recipe + str(stack) + GATEWAY.read_text()


def test_sound_override_only_adds_private_pulse_to_client():
    override = YAML(typ="safe").load(ROOT / "compose.gateway.sound.yaml")
    assert override == {
        "services": {
            "client": {
                "environment": {"PULSE_SERVER": "unix:/run/wx-pulse/native"},
                "volumes": [bind(f"{RUNTIME}/sound/pulse", "/run/wx-pulse")],
            }
        }
    }


@pytest.mark.parametrize("override", ["0.0.0.0", "::", "[::]", "8.8.8.8", "localhost:80", "*"])
def test_only_fixed_bindings(stack, override, monkeypatch, tmp_path):
    """Exercise the real CLI parser with hostile legacy settings, stopping before any bind."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_ensure_ca", lambda path: ca.cert_path(path))
    settings = {}

    def record_proxy(config, *, addon, options):
        settings["proxy"] = config
        assert options["ignore_hosts"] == list(proxy.DEFAULT_IGNORE_HOSTS)
        assert addon.on_event is None
        addon.capture_log.append_event(
            parse_event(
                '{"kind":"capture","media":[{"url":"https://media.invalid/a","decode_key":"0042"}]}'
            )
        )
        return 0

    def record_dashboard(config):
        settings["dashboard"] = config
        with closing(server.Dashboard(config)) as panel:
            assert panel.find("https://media.invalid/a").decode_key == "0042"
            assert panel.find("https://media.invalid/unknown") is None
            assert not panel.jobs()
        return 0

    monkeypatch.setattr(proxy, "run", record_proxy)
    monkeypatch.setattr(server, "serve", record_dashboard)
    services = stack["services"]
    assert not services["client"].get("ports")
    for name, port in (("proxy", 8899), ("dashboard", 8080)):
        service = services[name]
        assert service["ports"] == [f"127.0.0.1:{port}:{port}"]
        assert "$" not in str(service)
        assert service["command"][0] == ("proxy" if name == "proxy" else "serve")
        with monkeypatch.context() as env:
            env.setenv("WX_DLH_CAPTURE_DIR", str(tmp_path / "records"))
            env.delenv("WX_DLH_PROXY_PORT", raising=False)
            env.delenv("WX_DLH_SERVER_PORT", raising=False)
            for var in ("WX_DLH_BIND", "WX_DLH_PROXY_HOST", "WX_DLH_SERVER_HOST"):
                env.setenv(var, override)
            for key, value in service["environment"].items():
                env.setenv(key, value)
            assert service["environment"]["WX_DLH_OUTBOUND_PROXY"] == ""
            assert cli.main(service["command"]) == 0
    assert settings["proxy"].proxy_host == "10.213.26.2"
    assert settings["proxy"].proxy_port == 8899
    assert settings["dashboard"].server_host == "10.213.26.3"
    assert settings["dashboard"].server_port == 8080
    assert settings["dashboard"].proxy_host == "proxy"
    assert settings["dashboard"].proxy_port == 8899


DESKTOP_KEY = "a" * 32
EXACT_AUTH = f"desktop/unix:8  MIT-MAGIC-COOKIE-1  {DESKTOP_KEY}"
WILDCARD_AUTH = f"other/unix:  MIT-MAGIC-COOKIE-1  {DESKTOP_KEY}"


@pytest.fixture
def gateway(tmp_path):
    """Closed PATH. Only the Bash file-type test sees synthetic socket readiness."""
    tools = tmp_path / "bin"
    tools.mkdir()
    for tool in (
        "cat",
        "cut",
        "env",
        "grep",
        "mkdir",
        "mkfifo",
        "mktemp",
        "rm",
        "setsid",
        "stat",
        "timeout",
    ):
        (tools / tool).symlink_to(shutil.which(tool))
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    calls = tools / "calls"
    calls.touch()
    startup = tmp_path / "startup"
    startup.write_text(
        r"""
export GATEWAY_PID=$$
if [[ -n ${STOP_AT:-} ]]; then
    # Interrupt cleanup on entry, or the launcher before it records a new child.
    set -T
    trap 'if [[ $BASHPID == "$$" && ${FUNCNAME[0]:-} == "$STOP_AT" &&
                ( $STOP_AT == cleanup || ${!:-} != "${last_job:-}" ) ]]; then
        trap - DEBUG
        : > "$PATH/signalled"
        if [[ $STOP_AT != cleanup ]]; then echo "$!" >> "$PATH/pids"; fi
        kill -TERM "$$"
    fi
    last_job=${!:-}' DEBUG
fi
if [[ $FAIL == down ]]; then exec 2< "$PATH/calls"; fi
if [[ $FAIL == pipe-* ]]; then
    exec > >(
        for attempt in {1..300}; do
            [[ -e $PATH/disconnect ]] && break
            /bin/sleep 0.01
        done
        exec 0<&-
        : > "$PATH/closed"
    ) 2>&1
fi
test() {
    if [[ $1 != -S ]]; then builtin test "$@"; return; fi
    case "$2" in
        /tmp/.X11-unix/X8)
            [[ $FAIL != missing ]] || return 1
            if [[ $FAIL == regular ]]; then builtin test -S "$PATH/calls"; fi ;;
        "$WX_DISPLAY_DIR/x11/X90") [[ -f $PATH/display-ready ]] ;;
        "$XDG_RUNTIME_DIR/pulse/native") [[ $FAIL != desktop-pulse ]] ;;
        "$WX_DISPLAY_DIR/sound/pipewire-0") [[ -f $PATH/pipewire-ready ]] ;;
        "$WX_DISPLAY_DIR/sound/pulse/native") [[ -f $PATH/pipewire-pulse-ready ]] ;;
        *) return 1 ;;
    esac
}
"""
    )
    stub(tools, "id", 'if [ "$FAIL" = root ]; then echo 0; else echo 1234; fi')
    stub(tools, "sleep", 'if [ "$1" = 0.2 ]; then exec /bin/sleep 0.1; fi; exec /bin/sleep 0.01')
    stub(
        tools,
        "mcookie",
        """if [ "$FAIL" = reused ]; then
    echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
else
    echo bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
fi""",
    )
    stub(
        tools,
        "xauth",
        r"""
case "$*" in
    "-i -n list :8") printf '%s\n' "$AUTH_RECORDS" ;;
    "-q -f "*)
        [ "$FAIL" != empty ] || exit 0
        cat > "$3" ;;
    *) exit 1 ;;
esac""",
    )
    (tools / "plugin.py").write_text(
        """
import os
import signal
import sys
import time
from pathlib import Path

tools = Path(os.environ["PATH"])
launcher = int(os.environ["GATEWAY_PID"])
failure = os.environ["FAIL"]
if sys.argv[1] == "down" and failure == "down-timeout":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    # Keep the output open outside timeout's group until cleanup removes the directory.
    if os.fork() == 0:
        os.setsid()
        (tools / "holding-output").touch()
        for _ in range(200):
            if not Path(os.environ["WX_DISPLAY_DIR"]).exists():
                sys.exit(0)
            time.sleep(0.01)
        (tools / "blocked").touch()
        sys.exit(0)
    time.sleep(2)
elif sys.argv[1] == "down":
    # Compose installs its own handler even if the parent ignores Ctrl-C.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    if not (tools / "down-finished").exists():
        os.killpg(launcher, signal.SIGINT)
    (tools / "down-finished").touch()
elif failure in ("startup", "interrupt", "hangup", "ctrl-c", "lost", "stuck", "pipe-up"):
    def stop(*_):
        with (tools / "calls").open("a") as calls:
            print("plugin stopped", file=calls)
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    if failure == "lost":
        os.kill(int((tools / "player").read_text()), signal.SIGTERM)
    elif failure in ("ctrl-c", "pipe-up"):
        os.killpg(launcher, signal.SIGINT)
    else:
        os.kill(launcher, signal.SIGHUP if failure == "hangup" else signal.SIGTERM)
    time.sleep(2)
    sys.exit("plugin never received TERM")
else:
    time.sleep(0.05)
    sys.exit(int(failure == "client"))
"""
    )
    stub(
        tools,
        "docker",
        r"""
echo "$*" >> "$PATH/calls"
[ "$WECHAT_UID" = 1234 ] && [ "$WX_HOST_DISPLAY_NUM" = 8 ] || exit 1
case "$FAIL $*" in
    "early-up "*" up "*) exec /bin/sleep 1 >/dev/null 2>&1 ;;
    "early-up "*" down") [ ! -d "/proc/$(cat "$PATH/pids")" ] || exit 1 ;;
    "pipe-up "*" up --no-recreate "*|"pipe-down "*" down")
        : > "$PATH/disconnect"
        while [ ! -e "$PATH/closed" ]; do sleep 0.01; done ;;
esac
case " $* " in
    *" ps "*) if [ "$FAIL" = occupied ]; then echo old-container; fi ;;
    *" build "*) [ "$FAIL" != build ] ;;
    *" up -d "*)
        cd "$WX_DISPLAY_DIR"
        if [ "$FAIL" = startup ]; then
            trap '' TERM
            "$PYTHON" "$PATH/plugin.py" up
            exit 0
        fi
        [ "$(stat -c '%a' .)" = 700 ] && [ "$(stat -c '%a' x11)" = 700 ] || exit 1
        [ ! -e x11/X90 ] || exit 1
        for auth in desktop.auth nested.auth; do
            [ "$(stat -c '%a' "$auth")" = 600 ] || exit 1
            cat "$auth" >> "$PATH/calls"
        done
        case "$FAIL" in unhealthy|unhealthy-down) exit 1 ;; esac
        [ "$FAIL" = no-socket ] || : > "$PATH/display-ready" ;;
    *" logs "*)
        case "$LOGS" in
            readable) echo "Xephyr: cannot open display" ;;
            interrupt) kill -TERM "$GATEWAY_PID" ;;
            error) echo "partial output"; exit 17 ;;
            empty) : ;;
            timeout) trap '' TERM; exec /bin/sleep 8 ;;
        esac ;;
    *" up "*)
        # Like the Docker CLI on a terminal, leave signal handling to the plugin.
        trap '' TERM
        "$PYTHON" "$PATH/plugin.py" up
        case "$FAIL" in no-log*) rm -rf -- "$WX_DISPLAY_DIR" ;; esac
        if [ "$FAIL" = stuck ]; then exec /bin/sleep 8; fi ;;
    *" down "*)
        echo "stopping containers" >&2 || exit 1
        echo "removing network" || exit 1
        case "$FAIL" in
            down|no-log-error|unhealthy-down) exit 1 ;;
            ctrl-c|ctrl-c-down|down-timeout) exec "$PYTHON" "$PATH/plugin.py" down ;;
        esac
        : > "$PATH/down-finished" ;;
esac""",
    )

    def run(*args, **env):
        (tools / "failure").write_text(env.get("FAIL", ""))
        result = subprocess.run(
            ["env", "--default-signal=INT", "/bin/bash", str(GATEWAY), *args],
            cwd=ROOT,
            start_new_session=True,
            env={
                "BASH_ENV": str(startup),
                "PYTHON": sys.executable,
                "PATH": str(tools),
                "DISPLAY": ":8.0",
                "AUTH_RECORDS": EXACT_AUTH,
                "XDG_RUNTIME_DIR": str(runtime),
                "COMPOSE_PROJECT_NAME": "offline-trial",
                "WECHAT_DEB_URL": URL,
                "WECHAT_DEB_SHA256": DIGEST,
                "FAIL": "",
                **env,
            },
            text=True,
            capture_output=True,
            timeout=5,
        )
        assert not list(runtime.iterdir())
        for digit in "abc":
            assert digit * 32 not in result.stdout + result.stderr
        if (tools / "pids").exists():
            for pid in (tools / "pids").read_text().splitlines():
                assert not Path(f"/proc/{pid}").exists()
        return result, calls.read_text().splitlines()

    return run, tools, runtime


@pytest.mark.parametrize(
    "records",
    [
        pytest.param(EXACT_AUTH, id="exact"),
        pytest.param(WILDCARD_AUTH, id="wildcard"),
        pytest.param(
            f"{EXACT_AUTH}\nother/unix:8 MIT-MAGIC-COOKIE-1 {DESKTOP_KEY}", id="duplicate-exact"
        ),
        pytest.param(f"{WILDCARD_AUTH}\n{WILDCARD_AUTH}", id="duplicate-wildcard"),
        pytest.param(f"{EXACT_AUTH}\n{WILDCARD_AUTH}", id="exact-first"),
        pytest.param(f"{WILDCARD_AUTH}\n{EXACT_AUTH}", id="wildcard-first"),
    ],
)
def test_gateway_prepares_independent_authorities_and_waits_for_display(gateway, records):
    run, _, _ = gateway
    result, calls = run(AUTH_RECORDS=records)
    assert result.returncode == 0, result.stderr
    assert "gateway: stopping project" in result.stderr
    assert "stopping containers" not in result.stderr
    assert "removing network" not in result.stdout
    assert "gw=( docker compose -p offline-trial -f compose.gateway.yaml )" in result.stdout
    assert URL not in result.stdout
    assert [line for line in calls if line.startswith("add ")] == [
        "add wxclient/unix:8 . " + "a" * 32,
        "add wxclient/unix:90 . " + "b" * 32,
    ]
    assert [line for line in calls if not line.startswith("add ")] == [
        "compose -p offline-trial -f compose.gateway.yaml " + command
        for command in (
            "config --quiet",
            "ps -aq",
            "build",
            "up -d --wait --wait-timeout 30 display",
            "up --no-recreate --abort-on-container-exit",
            "down",
        )
    ]


@pytest.mark.parametrize(
    "records",
    [
        pytest.param("", id="missing"),
        pytest.param(EXACT_AUTH[:-1], id="short"),
        pytest.param(EXACT_AUTH + "a", id="long"),
        pytest.param(EXACT_AUTH[:-1] + "g", id="non-hex"),
        pytest.param(f"{EXACT_AUTH}\nother/unix:9 MIT-MAGIC-COOKIE-1 {DESKTOP_KEY}", id="other"),
        pytest.param(
            f"{EXACT_AUTH}\nother/unix:: MIT-MAGIC-COOKIE-1 {DESKTOP_KEY}", id="double-colon"
        ),
        pytest.param(f"{EXACT_AUTH}\nother/unix: invalid {DESKTOP_KEY}", id="protocol"),
        pytest.param(f"{EXACT_AUTH}\nother/unix: MIT-MAGIC-COOKIE-1", id="missing-field"),
        pytest.param(f"{EXACT_AUTH}\n{WILDCARD_AUTH} extra", id="extra-field"),
        pytest.param(f"{EXACT_AUTH}\n{WILDCARD_AUTH[:-1]}g", id="bad-wildcard"),
        pytest.param(f"{EXACT_AUTH}\n{EXACT_AUTH[:-1]}c", id="conflicting-exact"),
        pytest.param(f"{WILDCARD_AUTH}\n{WILDCARD_AUTH[:-1]}c", id="conflicting-wildcard"),
        pytest.param(f"{EXACT_AUTH}\n{WILDCARD_AUTH[:-1]}c", id="conflict-exact-first"),
        pytest.param(f"{WILDCARD_AUTH[:-1]}c\n{EXACT_AUTH}", id="conflict-wildcard-first"),
        pytest.param(
            f"{EXACT_AUTH}\nother/unix: MIT-MAGIC-COOKIE-1 {DESKTOP_KEY.upper()}", id="key-case"
        ),
    ],
)
def test_gateway_rejects_invalid_desktop_auth_before_docker(gateway, records):
    run, _, _ = gateway
    result, calls = run(AUTH_RECORDS=records)
    assert result.returncode == 1
    assert "gateway: invalid or conflicting desktop auth for DISPLAY" in result.stderr.splitlines()
    assert not calls


@pytest.mark.parametrize("display", ["", "host:8", "8", ":8.1", ":8x", ":90", ":090.0"])
def test_gateway_rejects_nonlocal_or_conflicting_display(gateway, display):
    run, _, _ = gateway
    result, calls = run(DISPLAY=display)
    assert result.returncode != 0 and not calls
    if display in {":90", ":090.0"}:
        assert "gateway: DISPLAY conflicts with nested :90" in result.stderr.splitlines()
    else:
        assert "gateway: expected local DISPLAY=:N or :N.0" in result.stderr.splitlines()


@pytest.mark.parametrize(
    "name", ["WECHAT_DEB_URL", "WECHAT_DEB_SHA256", "COMPOSE_PROJECT_NAME", "XDG_RUNTIME_DIR"]
)
def test_gateway_rejects_missing_inputs(gateway, name):
    run, _, _ = gateway
    result, calls = run(**{name: ""})
    assert result.returncode != 0 and name in result.stderr and not calls


@pytest.mark.parametrize(
    "failure,reason",
    [
        ("setsid", "setsid"),
        ("timeout", "timeout"),
        ("root", "root"),
        ("runtime", "XDG_RUNTIME_DIR"),
        ("missing", "socket"),
        ("regular", "socket"),
        ("reused", "auth"),
        ("empty", "auth"),
        ("occupied", "project"),
        ("no-socket", "X90"),
        ("build", "build"),
    ],
)
def test_gateway_refuses_unsafe_inputs_or_unready_display(gateway, failure, reason):
    run, tools, runtime = gateway
    if failure == "runtime":
        runtime.chmod(0o755)
    if failure in {"setsid", "timeout"}:
        (tools / failure).unlink()
    result, calls = run(DISPLAY=":8", FAIL=failure)
    assert result.returncode != 0 and reason in result.stderr
    assert not any("--abort-on-container-exit" in line for line in calls)
    assert not any(" logs " in line for line in calls)
    assert any(line.endswith(" down") for line in calls) == (failure == "no-socket")


@pytest.mark.parametrize(
    "failure,code",
    [("startup", 143), ("interrupt", 143), ("hangup", 129), ("ctrl-c", 130), ("stuck", 143)],
)
def test_gateway_stops_plugin_before_down(gateway, failure, code):
    run, tools, _ = gateway
    result, calls = run(FAIL=failure)
    assert result.returncode == code
    assert calls[-2] == "plugin stopped"
    assert calls[-1].endswith(" down")
    if failure == "ctrl-c":
        assert (tools / "down-finished").exists()
    if failure == "startup":
        assert not any("--abort-on-container-exit" in line for line in calls)


@pytest.mark.parametrize("failure,code", [("pipe-up", 130), ("pipe-down", 0)])
def test_gateway_finishes_down_when_pipe_closes(gateway, failure, code):
    run, tools, _ = gateway
    result, _ = run(FAIL=failure)
    assert result.returncode == code
    assert (tools / "closed").exists()
    assert (tools / "down-finished").exists()


@pytest.mark.parametrize("failure,code", [("no-log", 0), ("no-log-error", 1)])
def test_gateway_runs_down_without_log_directory(gateway, failure, code):
    run, tools, _ = gateway
    result, calls = run(FAIL=failure)
    assert result.returncode == code, result.stderr
    assert calls[-1].endswith(" down")
    assert (tools / "down-finished").exists() == (code == 0)
    assert ("project shutdown failed" in result.stderr) == (code == 1)
    assert "down.log" not in result.stderr


def shorten_timeouts(tools):
    (tools / "timeout").unlink()
    stub(
        tools,
        "timeout",
        f"""
echo "$1 $2 $3" >> "$PATH/limits"
shift 3
exec {shutil.which("timeout")} -k 0.1 0.5 "$@"
""",
    )


@pytest.mark.parametrize("args", [(), ("--sound", "speakers")], ids=["silent", "sound"])
@pytest.mark.parametrize("logs", ["readable", "error", "empty", "timeout"])
def test_gateway_reports_display_failure_before_shutdown(gateway, args, logs):
    run, tools, _ = gateway
    shorten_timeouts(tools)
    result, calls = run(*args, FAIL="unhealthy", LOGS=logs)
    assert result.returncode == 1
    compose = "compose -p offline-trial -f compose.gateway.yaml"
    if args:
        compose += " -f compose.gateway.sound.yaml"
    assert [line for line in calls if line.startswith("compose ")] == [
        f"{compose} config --quiet",
        f"{compose} ps -aq",
        f"{compose} build",
        f"{compose} up -d --wait --wait-timeout 30 display",
        f"{compose} logs display",
        f"{compose} down",
    ]
    assert (tools / "limits").read_text().splitlines() == ["-k 1 2", "-k 5 60"]
    diagnostic = (
        "Xephyr: cannot open display" if logs == "readable" else "gateway: display logs unavailable"
    )
    assert result.stderr.splitlines() == [
        diagnostic,
        "gateway: display failed readiness check",
        "gateway: stopping project",
    ]
    assert "gateway:" not in result.stdout
    assert "Xephyr:" not in result.stdout and "partial output" not in result.stdout
    assert (tools / "down-finished").exists()


def test_gateway_reports_shutdown_failure_when_interrupted_during_display_logs(gateway):
    run, _, _ = gateway
    result, calls = run(FAIL="unhealthy-down", LOGS="interrupt")
    assert result.returncode == 1
    assert calls[-2].endswith(" logs display")
    assert sum(line.endswith(" down") for line in calls) == 1
    assert result.stderr.splitlines() == [
        "gateway: stopping project",
        "stopping containers",
        "removing network",
        "gateway: project shutdown failed",
    ]


def test_gateway_bounds_down_despite_inherited_output(gateway):
    run, tools, _ = gateway
    shorten_timeouts(tools)
    result, _ = run(FAIL="down-timeout")
    assert result.returncode == 1
    assert (tools / "limits").read_text().strip() == "-k 5 60"
    assert "project shutdown failed" in result.stderr
    assert "stopping containers" in result.stderr
    assert (tools / "holding-output").exists()
    assert not (tools / "blocked").exists()


def test_gateway_stops_child_before_setsid_creates_group(gateway):
    run, tools, _ = gateway
    (tools / "setsid").unlink()
    stub(
        tools,
        "setsid",
        f"""
if [ "$1" = -w ]; then exec {shutil.which("setsid")} "$@"; fi
exec "$PYTHON" "$PATH/plugin.py" up
""",
    )
    result, calls = run(FAIL="startup")
    assert result.returncode == 143
    assert calls[-2] == "plugin stopped"
    assert calls[-1].endswith(" down")


@pytest.mark.parametrize("failure", ["client", "down"])
def test_gateway_cleans_up_even_when_shutdown_cannot_report_failure(gateway, failure):
    run, _, _ = gateway
    result, calls = run(FAIL=failure)
    assert result.returncode != 0
    assert calls[-1].endswith(" down")


@pytest.fixture
def sound(gateway):
    run, tools, runtime = gateway
    for tool in ("pipewire", "wireplumber", "pipewire-pulse"):
        stub(
            tools,
            tool,
            r"""
name=${0##*/}
if [ "${PIPEWIRE_REMOTE+x}" = x ]; then echo "$name inherited PIPEWIRE_REMOTE" >&2; fi
[ "$XDG_RUNTIME_DIR" = "$HOME" ] && [ "$PIPEWIRE_RUNTIME_DIR" = "$HOME" ] || exit 1
[ "$PULSE_SERVER" = "unix:$HOME/pulse/native" ] || exit 1
if [ "$name" = wireplumber ]; then
    [ "$1" = --profile=gateway ]
    [ "$(cat "$PATH/failure")" != manager ] || exit 1
    cat "$XDG_CONFIG_HOME"/wireplumber/wireplumber.conf.d/*.conf >> "$PATH/calls"
elif [ "$name" = pipewire-pulse ]; then
    [ "$XDG_CONFIG_HOME" = "$HOME/config" ]
    cat "$XDG_CONFIG_HOME"/pipewire/pipewire-pulse.conf.d/*.conf > "$PATH/pulse-config"
fi
echo "$$" >> "$PATH/pids"
if [ "$name" != pipewire-pulse ] || [ "$(cat "$PATH/failure")" != endpoint ]; then
    : > "$PATH/$name-ready"
fi
exec /bin/sleep 8""",
        )
    stub(
        tools,
        "pactl",
        r"""
echo "pactl $*" >> "$PATH/calls"
case "$*" in
    "--server=unix:"*/runtime/pulse/native" list short sinks")
        printf '1\tspeakers\tdriver\n' ;;
    "--server=unix:"*/sound/pulse/native" list short sinks")
        [ "$(cat "$PATH/failure")" != no-sinks ] || exit 0
        printf '1\tauto_null\tdriver\n'
        if [ "$(cat "$PATH/failure")" = hardware ]; then printf '2\tspeaker\tdriver\n'; fi ;;
    "--server=unix:"*/sound/pulse/native" list short sources")
        [ "$(cat "$PATH/failure")" != no-sources ] || exit 0
        printf '2\tauto_null.monitor\tdriver\n'
        if [ "$(cat "$PATH/failure")" = mic ]; then printf '3\tmicrophone\tdriver\n'; fi ;;
    *) exit 1 ;;
esac""",
    )
    stub(
        tools,
        "parec",
        r"""
echo "parec $*" >> "$PATH/calls"
echo "$$" >> "$PATH/pids"
echo sample
exec /bin/sleep 8""",
    )
    stub(
        tools,
        "pacat",
        r"""
read -r sample
echo "pacat $sample $*" >> "$PATH/calls"
echo "$$" >> "$PATH/pids"
echo "$$" > "$PATH/player"
[ "$(cat "$PATH/failure")" != playback ] || exit 1
exec /bin/sleep 8""",
    )
    return run, tools, runtime


def test_gateway_ignores_ctrl_c_during_down_after_normal_exit(sound):
    run, tools, _ = sound
    result, calls = run("--sound", "speakers", FAIL="ctrl-c-down")
    assert result.returncode == 0, result.stderr
    assert sum(line.endswith(" down") for line in calls) == 1
    assert (tools / "down-finished").exists()


@pytest.mark.parametrize(
    "point,failure",
    [("cleanup", "interrupt"), ("run_up", "early-up"), ("cleanup", ""), ("start_sound", "")],
)
def test_gateway_handles_term_between_commands(sound, point, failure):
    run, tools, _ = sound
    args = ()
    if point == "start_sound":
        args = ("--sound", "speakers")
        stub(tools, "pipewire", "exec /bin/sleep 1 >/dev/null 2>&1")
    result, calls = run(*args, STOP_AT=point, FAIL=failure)
    assert (tools / "signalled").exists()
    assert result.returncode == 143, result.stderr
    assert sum(line.endswith(" down") for line in calls) == 1
    assert (tools / "down-finished").exists()


def test_gateway_sound_is_one_way_and_private(sound):
    run, tools, runtime = sound
    result, calls = run("--sound", "speakers", PULSE_SERVER="unwanted", PIPEWIRE_REMOTE="unwanted")
    assert result.returncode == 0, result.stderr
    assert "inherited PIPEWIRE_REMOTE" not in result.stderr
    assert "-f compose.gateway.yaml -f compose.gateway.sound.yaml )" in result.stdout
    for feature in ("audio", "bluetooth", "video-capture"):
        assert f"hardware.{feature} = disabled" in "\n".join(calls)
    config = (tools / "pulse-config").read_text().strip()
    assert config == "pulse.properties = { pulse.allow-module-loading = false }"
    for line in calls:
        if line.startswith("compose "):
            assert "-f compose.gateway.yaml -f compose.gateway.sound.yaml" in line
            assert " logs " not in line
    (record,) = [line for line in calls if line.startswith("parec ")]
    assert "/sound/pulse/native" in record and "--device=auto_null.monitor" in record
    (playback,) = [line for line in calls if line.startswith("pacat sample ")]
    assert f"--server=unix:{runtime}/pulse/native" in playback
    assert "--device=speakers" in playback and "--playback" in playback
    for line in (record, playback):
        assert "--latency-msec=50" in line.split()
    assert len((tools / "pids").read_text().splitlines()) == 5
    assert calls[-1].endswith(" down")


@pytest.mark.parametrize(
    "failure,reason",
    [
        ("sink", "output"),
        ("desktop-pulse", "desktop"),
        ("tool", "parec"),
        ("endpoint", "endpoint"),
        ("no-sinks", "missing private sink or monitor source"),
        ("no-sources", "missing private sink or monitor source"),
        ("mic", "source"),
        ("hardware", "sink"),
        ("manager", "sound"),
        ("playback", "sound"),
        ("lost", "sound"),
    ],
)
def test_gateway_sound_fails_closed(sound, failure, reason):
    run, tools, _ = sound
    if failure == "tool":
        (tools / "parec").unlink()
    sink = "other" if failure == "sink" else "speakers"
    result, calls = run("--sound", sink, FAIL=failure)
    assert result.returncode != 0 and reason in result.stderr
    if failure == "lost":
        assert calls[-2] == "plugin stopped"
        assert calls[-1].endswith(" down")
    elif failure != "playback":
        assert not any("--abort-on-container-exit" in line for line in calls)
        assert not any("pacat " in line or "parec " in line for line in calls)
