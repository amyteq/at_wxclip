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
    local record name protocol key extra cookie= nested
    mkdir "$WX_DISPLAY_DIR/x11"
    private_dir "$WX_DISPLAY_DIR/x11" || fail "invalid X11 directory"
    # Read just the active display without locking or editing the original file.
    record=$(xauth -i -n list ":$WX_HOST_DISPLAY_NUM") || fail "cannot read desktop auth"
    while read -r name protocol key extra; do
        # A single trailing colon is xauth's wildcard for the display number.
        [[ ( $name == *:"$WX_HOST_DISPLAY_NUM" || ( $name == *: && $name != *:: ) ) &&
            $protocol == MIT-MAGIC-COOKIE-1 && $key =~ ^[[:xdigit:]]{32}$ &&
            -z $extra && ( -z $cookie || $cookie == "$key" ) ]] ||
            fail "invalid or conflicting desktop auth for DISPLAY"
        cookie=$key
    done <<< "$record"
    nested=$(mcookie) || fail "cannot create nested auth"
    [[ $nested =~ ^[[:xdigit:]]{32}$ && ${nested,,} != "${cookie,,}" ]] ||
        fail "invalid nested auth"
    write_auth "$WX_DISPLAY_DIR/desktop.auth" "$WX_HOST_DISPLAY_NUM" "$cookie"
    write_auth "$WX_DISPLAY_DIR/nested.auth" 90 "$nested"
}

run_up() {
    local finished status=0
    # With terminal output the Docker CLI may not forward TERM to Compose.
    setsid "${compose[@]}" up "$@" &
    wait -n -p finished "$!" "${sound_pids[@]}" || status=$?
    [[ ${finished:-} == "$!" ]] || fail "private sound process stopped"
    return "$status"
}

stop_processes() {
    local attempt
    kill -TERM -- "$@" 2>/dev/null || return 1
    for attempt in {1..50}; do
        kill -0 -- "$@" 2>/dev/null || return 0
        sleep 0.1
    done
    kill -KILL -- "$@" 2>/dev/null
}

cleanup() {
    trap '' INT TERM HUP PIPE
    trap - EXIT
    set +e
    local status=$1 up_pid pid output log="$WX_DISPLAY_DIR/down.log"
    # %setsid finds up before we read $!, but can also match an already finished job.
    up_pid=$(jobs -p %setsid 2>/dev/null)
    for pid in $(jobs -pr); do
        [[ $pid == "$up_pid" ]] || continue
        # A signal can arrive before setsid has created the group.
        stop_processes "-$pid" || stop_processes "$pid"
        wait "$pid" 2>/dev/null
    done
    if (( started )); then
        echo "gateway: stopping project" >&2
        # Compose aborts on a broken pipe. A file also avoids waiting for inherited pipes.
        { exec {output}> "$log"; } 2>/dev/null || { log=/dev/null; exec {output}> "$log"; }
        if ! setsid -w timeout -k 5 60 "${compose[@]}" down >&"$output" 2>&1; then
            status=1
            cat "$log" >&2
            echo "gateway: project shutdown failed" >&2
        fi
    fi
    sound_pids=($(jobs -pr))
    if (( ${#sound_pids[@]} )); then
        stop_processes "${sound_pids[@]}"
        wait "${sound_pids[@]}" 2>/dev/null
    fi
    rm -rf -- "$WX_DISPLAY_DIR" || status=1
    exit "$status"
}

(( BASH_VERSINFO[0] > 5 || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] >= 1) )) ||
    fail "Bash 5.1 or later required for wait -n -p"
for tool in setsid timeout; do
    command -v "$tool" >/dev/null || fail "missing tool: $tool"
done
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
WX_DISPLAY_DIR=$(mktemp -d "$XDG_RUNTIME_DIR/wx-dlh.XXXXXXXX") || fail "cannot create runtime directory"
trap 'cleanup "$?"' EXIT
trap 'cleanup 130' INT
trap 'cleanup 143' TERM
trap 'cleanup 129' HUP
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
if ! run_up -d --wait --wait-timeout 30 display; then
    # Use a file so a descendant holding the output open cannot delay cleanup.
    display_log="$WX_DISPLAY_DIR/display.log"
    if diagnostics=$(
        # Hide Bash's "Killed" message without redirecting the launcher's signal traps.
        { timeout -k 1 2 "${compose[@]}" logs display > "$display_log" 2>&1; } 2>/dev/null &&
            cat "$display_log"
    ) && [[ $diagnostics =~ [^[:space:]] ]]; then
        printf '%s\n' "$diagnostics" >&2
    else
        echo "gateway: display logs unavailable" >&2
    fi
    fail "display failed readiness check"
fi
test -S "$WX_DISPLAY_DIR/x11/X90" || fail "missing nested X90 socket"
if (( $# )); then
    start_sound "$2"
fi
run_up --no-recreate --abort-on-container-exit
