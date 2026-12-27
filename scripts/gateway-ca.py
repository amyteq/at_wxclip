"""Proxy health check for compose.gateway.yaml. Mounted only at runtime."""

import socket
import ssl
from pathlib import Path

from wx_dlh import ca
from wx_dlh.config import Settings


def export_ca(private: Path, public: Path) -> None:
    # Re-encode the validated bytes. Never copy a path that could change after validation.
    raw = ca.cert_path(private).read_bytes()
    pem = ssl.DER_cert_to_PEM_cert(ca.cert_der(raw.decode("ascii"))).encode("ascii")
    if raw != pem:
        raise ValueError("expected one canonical CA certificate")
    target = ca.cert_path(public)
    if target.is_symlink() or any(path != target for path in public.iterdir()):
        raise ValueError("unexpected contents in the public certificate volume")
    if target.exists():
        if target.read_bytes() != pem:
            raise ValueError("gateway CA changed; stop the trial")
        return
    pending = target.with_suffix(".tmp")
    with pending.open("xb") as stream:
        stream.write(pem)
    pending.chmod(0o644)
    pending.replace(target)


if __name__ == "__main__":
    settings = Settings.from_env()
    socket.create_connection((settings.proxy_host, settings.proxy_port), timeout=2).close()
    export_ca(settings.ca_dir, Path("/run/gateway-ca"))
