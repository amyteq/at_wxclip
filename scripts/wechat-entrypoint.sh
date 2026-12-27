#!/bin/bash
# Run inside the client image, as wechat, from /opt/gateway-client.
set -euo pipefail
umask 077

fail() { echo "wechat: $1" >&2; exit 1; }

gateway=${WX_DLH_GATEWAY:-proxy}
case "$gateway" in
    proxy|172.30.26.2) ;;
    *) fail "expected the local proxy service or its private address" ;;
esac
proxy="http://$gateway:8899"
shim="$PWD/libwx-dlh-appex-flags.so"
cert="$PWD/ca/mitmproxy-ca-cert.pem"
[[ -r "$shim" && -s "$shim" ]] || fail "missing webview shim"
# glibc may warn, ignore a broken preload and still exit successfully.
loader_log=$(env LD_PRELOAD="$shim" /bin/true 2>&1) || fail "webview shim load failed"
[[ -z "$loader_log" ]] || fail "webview shim load failed"
timeout 5 xdpyinfo >/dev/null || fail "nested display unavailable"

# The existing addon answers this path locally. Ignore Docker's proxy exclusions.
for attempt in {1..10}; do
    if curl -q --silent --fail --proxy "$proxy" --noproxy "" --max-time 2 \
        http://gateway.invalid/__wx-dlh/ping |
        grep -Eq '^wx-dlh [^ ]+ proxy is intercepting gateway\.invalid$'; then
        break
    fi
    (( attempt < 10 )) || fail "gateway did not answer"
    sleep 1
done

# The exporter writes a single canonical PEM. Reject bundles, trailing bytes and keys.
[[ -s "$cert" ]] || fail "missing gateway CA"
openssl x509 -in "$cert" -outform PEM | cmp -s - "$cert" || fail "expected one public certificate"
openssl x509 -in "$cert" -noout -ext basicConstraints | grep -q 'CA:TRUE' || fail "expected a CA"
openssl verify -trusted "$cert" -check_ss_sig "$cert" >/dev/null || fail "invalid gateway CA"

# Main process: NSS plus a process-local bundle for OpenSSL consumers.
db="$HOME/.pki/nssdb"
mkdir -p "$db"
if [[ ! -f "$db/cert9.db" ]]; then
    certutil -d "sql:$db" -N --empty-password
fi
certutil -d "sql:$db" -A -a -n wx-dlh -t 'C,,' -i "$cert"
certutil -d "sql:$db" -V -n wx-dlh -u L
certutil -d "sql:$db" -L -n wx-dlh -r | openssl x509 -inform DER -outform PEM |
    cmp -s - "$cert" || fail "NSS certificate mismatch"
export SSL_CERT_FILE="$db/gateway-bundle.pem"
cat /etc/ssl/certs/ca-certificates.crt "$cert" > "$SSL_CERT_FILE"

# Webview: give only the existing shim the current CA's SPKI, scoped to this launch.
spki=$(openssl x509 -in "$cert" -pubkey -noout | openssl pkey -pubin -outform DER |
    openssl dgst -sha256 -binary | base64)
export WX_DLH_APPEX_FLAGS="--ignore-certificate-errors-spki-list=$spki"
export http_proxy="$proxy" https_proxy="$proxy" all_proxy="$proxy"
export HTTP_PROXY="$proxy" HTTPS_PROXY="$proxy" ALL_PROXY="$proxy"
export no_proxy=localhost,127.0.0.1 NO_PROXY=localhost,127.0.0.1
openbox --sm-disable &
exec dbus-run-session -- env LD_PRELOAD="$shim" wechat
