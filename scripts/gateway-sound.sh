#!/bin/bash
# Sourced only for --sound. The launcher reaps each child on exit.
wait_for_endpoint() {
    local attempt
    for attempt in {1..50}; do
        test -S "$1" && return
        sleep 0.1
    done
    fail "missing private $2 endpoint"
}

check_sound_processes() {
    local pid
    for pid in "${sound_pids[@]}"; do
        kill -0 "$pid" 2>/dev/null || fail "private sound process failed"
    done
}

start_sound() {
    local sink=$1 tool attempt sinks sources
    local desktop="$XDG_RUNTIME_DIR/pulse/native" sound="$WX_DISPLAY_DIR/sound"
    local config="$sound/config/wireplumber/wireplumber.conf.d"
    local pulse_config="$sound/config/pipewire/pipewire-pulse.conf.d"
    local server="unix:$sound/pulse/native"
    for tool in pipewire wireplumber pipewire-pulse pactl parec pacat mkfifo; do
        command -v "$tool" >/dev/null || fail "missing sound tool: $tool"
    done
    test -S "$desktop" || fail "missing desktop Pulse endpoint"
    [[ $sink != *$'\n'* ]] && timeout 3 pactl --server="unix:$desktop" list short sinks |
        cut -f2 | grep -Fx -- "$sink" >/dev/null || fail "unknown desktop output"

    # A separate home also keeps state, config and runtime sockets off the desktop.
    mkdir -p "$config" "$pulse_config" "$sound/pulse"
    # A client-loaded module could open desktop audio or files as the host user.
    echo 'pulse.properties = { pulse.allow-module-loading = false }' > "$pulse_config/90-gateway.conf"
    cat > "$config/90-gateway.conf" <<'EOF'
wireplumber.profiles = {
  gateway = {
    inherits = [ main ]
    hardware.audio = disabled
    hardware.bluetooth = disabled
    hardware.video-capture = disabled
  }
}
EOF
    local private=(env -i PATH="$PATH" HOME="$sound" XDG_RUNTIME_DIR="$sound"
        XDG_CONFIG_HOME="$sound/config" PIPEWIRE_RUNTIME_DIR="$sound"
        PULSE_RUNTIME_PATH="$sound/pulse" PULSE_SERVER="$server")
    "${private[@]}" pipewire &
    sound_pids+=("$!")
    wait_for_endpoint "$sound/pipewire-0" PipeWire
    "${private[@]}" wireplumber --profile=gateway &
    sound_pids+=("$!")
    "${private[@]}" pipewire-pulse &
    sound_pids+=("$!")
    wait_for_endpoint "$sound/pulse/native" Pulse

    # The fallback sink may appear just after the listener. Never accept extra devices.
    local query=("${private[@]}" timeout 2 pactl --server="$server" list short)
    for attempt in {1..30}; do
        sinks=$("${query[@]}" sinks | cut -f2) || fail "private sink query failed"
        sources=$("${query[@]}" sources | cut -f2) || fail "private source query failed"
        [[ -z $sinks || $sinks == auto_null ]] || fail "unexpected private sink"
        [[ -z $sources || $sources == auto_null.monitor ]] || fail "unexpected private source"
        [[ -n $sinks && -n $sources ]] && break
        sleep 0.1
    done
    [[ -n $sinks && -n $sources ]] || fail "missing private sink or monitor source"
    check_sound_processes

    # Keep both ends as direct children so either failure stops the session.
    mkfifo "$sound/audio"
    local pcm=(--raw --format=s16le --rate=48000 --channels=2 --latency-msec=50)
    "${private[@]}" parec --server="$server" --device=auto_null.monitor "${pcm[@]}" > "$sound/audio" &
    sound_pids+=("$!")
    pacat --server="unix:$desktop" --playback --device="$sink" "${pcm[@]}" < "$sound/audio" &
    sound_pids+=("$!")
    sleep 0.2
    check_sound_processes
}
