#!/bin/bash
# Run from the checkout. A single foreground session owns the project until down.
set +x
set -euo pipefail
umask 077

fail() { echo "gateway: $1" >&2; exit 1; }

private_dir() {
    [[ $1 == /* && -d $1 && ! -L $1 && -O $1 && -w $1 && -x $1 &&
        $(stat -c %a "$1") == 700 ]]
}

write_auth() {
    local file=$1 number=$2 key=$3
    : > "$file"
    printf 'add wxclient/unix:%s . %s\n' "$number" "$key" |
        xauth -q -f "$file" >/dev/null 2>&1 || fail "cannot write $number auth"
    [[ -f $file && ! -L $file && -s $file && -O $file && -r $file &&
        $(stat -c %a "$file") == 600 ]] || fail "invalid $number auth file"
}

prepare_display() {
    local record name protocol cookie extra nested
    mkdir "$WX_DISPLAY_DIR/x11"
    private_dir "$WX_DISPLAY_DIR/x11" || fail "invalid X11 directory"
    # Read just the active display without locking or editing the original file.
    record=$(xauth -i -n list ":$WX_HOST_DISPLAY_NUM") || fail "cannot read desktop auth"
    read -r name protocol cookie extra <<< "$record"
    [[ $record != *$'\n'* && $name == *:"$WX_HOST_DISPLAY_NUM" &&
        $protocol == MIT-MAGIC-COOKIE-1 && $cookie =~ ^[[:xdigit:]]{32}$ && -z $extra ]] ||
        fail "expected one valid desktop auth record for DISPLAY"
    nested=$(mcookie) || fail "cannot create nested auth"
    [[ $nested =~ ^[[:xdigit:]]{32}$ && ${nested,,} != "${cookie,,}" ]] ||
        fail "invalid nested auth"
    write_auth "$WX_DISPLAY_DIR/desktop.auth" "$WX_HOST_DISPLAY_NUM" "$cookie"
    write_auth "$WX_DISPLAY_DIR/nested.auth" 90 "$nested"
}

cleanup() {
    local status=$?
    trap - EXIT
    trap '' INT TERM HUP
    if [[ -n $up_pid ]]; then
        kill "$up_pid" 2>/dev/null || :
        wait "$up_pid" 2>/dev/null || :
    fi
    if (( started )); then
        "${compose[@]}" down || { echo "gateway: project shutdown failed" >&2; status=1; }
    fi
    if (( ${#sound_pids[@]} )); then
        kill "${sound_pids[@]}" 2>/dev/null || :
        wait "${sound_pids[@]}" 2>/dev/null || :
    fi
    rm -rf -- "$WX_DISPLAY_DIR" || status=1
    exit "$status"
}

(( BASH_VERSINFO[0] > 5 || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] >= 1) )) ||
    fail "Bash 5.1 or later required for wait -n -p"
[[ -n ${COMPOSE_PROJECT_NAME:-} ]] || fail "set a dedicated COMPOSE_PROJECT_NAME"
: "${WECHAT_DEB_URL:?supply the official HTTPS package URL}"
: "${WECHAT_DEB_SHA256:?supply its verified SHA-256 digest}"
compose=(docker compose -p "$COMPOSE_PROJECT_NAME" -f compose.gateway.yaml)
sound_pids=()
if (( $# )); then
    [[ $# == 2 && $1 == --sound && -n $2 ]] || fail "usage: bash scripts/gateway.sh [--sound SINK]"
    source scripts/gateway-sound.sh
    compose+=(-f compose.gateway.sound.yaml)
fi

WECHAT_UID=$(id -u)
[[ $WECHAT_UID =~ ^[1-9][0-9]*$ ]] || fail "use a non-root desktop user"
private_dir "${XDG_RUNTIME_DIR:-}" || fail "expected a private, writable XDG_RUNTIME_DIR (0700)"
[[ ${DISPLAY:-} =~ ^:0*([0-9]{1,5})(\.0)?$ ]] || fail "expected local DISPLAY=:N or :N.0"
WX_HOST_DISPLAY_NUM=$((10#${BASH_REMATCH[1]}))
(( WX_HOST_DISPLAY_NUM != 90 )) || fail "DISPLAY conflicts with nested :90"
desktop_socket="/tmp/.X11-unix/X$WX_HOST_DISPLAY_NUM"
test -S "$desktop_socket" && [[ ! -L $desktop_socket ]] || fail "invalid desktop X socket"

started=0
up_pid=
WX_DISPLAY_DIR=$(mktemp -d "$XDG_RUNTIME_DIR/wx-dlh.XXXXXXXX") || fail "cannot create runtime directory"
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
export WECHAT_UID WX_HOST_DISPLAY_NUM WX_DISPLAY_DIR
private_dir "$WX_DISPLAY_DIR" || fail "invalid private display directory"
prepare_display

"${compose[@]}" config --quiet
existing=$("${compose[@]}" ps -aq) || fail "cannot check project"
[[ -z $existing ]] || fail "project already has containers; stop the previous run first"

# Give a second local terminal the exact per-run values needed for inspection.
printf 'export COMPOSE_PROJECT_NAME=%q WECHAT_UID=%q WX_HOST_DISPLAY_NUM=%q WX_DISPLAY_DIR=%q\n' \
    "$COMPOSE_PROJECT_NAME" "$WECHAT_UID" "$WX_HOST_DISPLAY_NUM" "$WX_DISPLAY_DIR"
printf 'gw=('
printf ' %q' "${compose[@]}"
printf ' )\n'
"${compose[@]}" build || fail "build failed"

# Create X90 before Compose can even create the client bind. Never replace the
# healthy display under a client that would keep its old IPC namespace.
started=1
"${compose[@]}" up -d --wait --wait-timeout 30 display || fail "display failed readiness check"
test -S "$WX_DISPLAY_DIR/x11/X90" || fail "missing nested X90 socket"
if (( $# )); then
    start_sound "$2"
fi
"${compose[@]}" up --no-recreate --abort-on-container-exit &
up_pid=$!
status=0
wait -n -p finished "$up_pid" "${sound_pids[@]}" || status=$?
[[ ${finished:-} == "$up_pid" ]] || fail "private sound process stopped"
up_pid=
exit "$status"
