"""Single-host trial. No Docker, display, real trust store, login or sockets."""

import base64
import hashlib
import runpy
import shutil
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
import test_docker
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from mitmproxy.certs import create_ca
from ruamel.yaml import YAML

from wx_dlh import __main__ as cli
from wx_dlh import ca, proxy, server
from wx_dlh.capture import parse_event

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
RECIPE = SCRIPTS / "Dockerfile.wechat"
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


@pytest.fixture(scope="module")
def certificate():
    _, cert = create_ca("test", "offline", 2048)
    return cert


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


@pytest.mark.parametrize("address", ["proxy", "172.30.26.2"], ids=["service", "private-ip"])
def test_client_launches_once_with_gateway_trust(client, certificate, address, stack):
    pem, run = client
    assert (
        stack["services"]["client"]["environment"]["WX_DLH_GATEWAY"] == "${WX_DLH_GATEWAY:-proxy}"
    )
    result, calls = run(**({} if address == "proxy" else {"WX_DLH_GATEWAY": address}))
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
    if failure == "key":
        pem.write_bytes(pem.read_bytes() + b"-----BEGIN PRIVATE KEY-----\n")
    if failure == "bundle":
        pem.write_bytes(pem.read_bytes() * 2)
    if failure == "shim":
        (pem.parents[1] / SHIM).unlink()
    result, calls = run(FAIL=failure)
    assert result.returncode == 1
    assert not any(line.startswith("launch ") for line in calls)
    if failure in ("missing", "invalid", "key", "bundle", "unavailable", "wrong"):
        assert not any(line.startswith("trust ") for line in calls)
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
        ".xwechat/Cookies",
        "xwechat_files/login.db",
        ".pki/nssdb/key4.db",
        "traffic-test.jsonl",
        "captures/captures-test.jsonl",
        "flows-test.mitm",
        "downloads/clip.mp4",
        "gateway-ca.py",
    ]
    assert not any(
        test_docker.context_takes(p + name) for p in ("", "scripts/") for name in excluded
    )
    rules = (SCRIPTS / ".dockerignore").read_text().splitlines()
    monkeypatch.setattr(test_docker, "dockerignore", lambda: rules)
    assert not any(test_docker.context_takes(name) for name in excluded)
    assert test_docker.allowlisted() == {RECIPE.name, LAUNCH.name, "appex-flags-preload.c"}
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


def test_private_mounts_and_services(stack):
    services = stack["services"]
    assert set(services) == {"proxy", "dashboard", "client"}
    proxy_service, dashboard, client = (services[s] for s in ("proxy", "dashboard", "client"))
    assert proxy_service["build"] == "."
    assert proxy_service["image"] == dashboard["image"]
    assert client["build"]["context"] == "./scripts"
    assert client["build"]["dockerfile"] == RECIPE.name
    for arg in ("WECHAT_DEB_URL", "WECHAT_DEB_SHA256"):
        assert client["build"]["args"][arg].startswith(f"${{{arg}:?")
    assert client["platform"] == "linux/amd64"
    for service in services.values():
        assert not service.get("privileged") and not service.get("cap_add")
        assert "network_mode" not in service and "restart" not in service
        assert service["pull_policy"] == "never"
    assert set(proxy_service["volumes"]) == {
        "private-ca:/data/ca",
        "records:/data/captures",
        "public-ca:/run/gateway-ca",
        "./scripts/gateway-ca.py:/opt/gateway-ca.py:ro",
    }
    assert proxy_service["healthcheck"]["test"] == ["CMD", "python", "/opt/gateway-ca.py"]
    assert set(dashboard["volumes"]) == {"records:/data/captures:ro", "downloads:/data/downloads"}
    assert client["depends_on"]["proxy"]["condition"] == "service_healthy"
    assert set(v for v in client["volumes"] if isinstance(v, str)) == {
        "public-ca:/opt/gateway-client/ca:ro",
        "profile:/home/wechat",
    }
    ui = [v for v in client["volumes"] if isinstance(v, dict)]
    assert {v["target"]: v["source"] for v in ui} == {
        "/tmp/.X11-unix/X90": "/tmp/.X11-unix/X90",
        "/run/xephyr.auth": "${XDG_RUNTIME_DIR:?use a local session}/${COMPOSE_PROJECT_NAME}.auth",
    }
    assert all(v["read_only"] and not v["bind"]["create_host_path"] for v in ui)
    assert all(not options for options in stack["volumes"].values())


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
    assert stack["networks"]["default"]["ipam"]["config"] == [{"subnet": "172.30.26.0/28"}]
    for name, ip, port in (("proxy", "172.30.26.2", 8899), ("dashboard", "172.30.26.3", 8080)):
        service = services[name]
        assert service["ports"] == [f"127.0.0.1:{port}:{port}"]
        assert service["networks"]["default"]["ipv4_address"] == ip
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
    assert settings["proxy"].proxy_host == "172.30.26.2"
    assert settings["proxy"].proxy_port == 8899
    assert settings["dashboard"].server_host == "172.30.26.3"
    assert settings["dashboard"].server_port == 8080
    assert settings["dashboard"].proxy_host == "proxy"
    assert settings["dashboard"].proxy_port == 8899
