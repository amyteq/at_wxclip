#!/bin/bash
# Run on macOS. Save the cards of one chat in the background with `wx-dlh redroid-run`.
# After a normal end, stop the VM and let the Mac sleep unless it was used in the last 10 minutes.
# Usage: night.sh VM UNTIL [other redroid-run options]. The chat title is read from stdin.
set -euo pipefail
vm=${1:?Pass the Lima instance to use and to stop afterwards}
until=${2:?Pass the end time, for example 2030-01-02T06:00:00+11:00}
shift 2
for tool in wx-dlh limactl; do
  command -v "$tool" >/dev/null || { echo "$tool not found" >&2; exit 1; }
done
read -r -s -p '单聊标题 ' conversation
umask 077
log=${WX_DLH_CAPTURE_DIR:-captures}/redroid-night.log
mkdir -p "$(dirname "$log")"

run() {
  local code=0 idle
  trap '' HUP
  echo "$(date '+%F %T') start"
  wx-dlh redroid-run --conversation "$conversation" --until "$until" --vm "$vm" "$@" || code=$?
  echo "$(date '+%F %T') redroid-run exit $code"
  # After an early stop, leave the tablet as it is so that the owner can see why.
  [[ $code == 0 ]] || return "$code"
  limactl stop "$vm"
  idle=$(ioreg -c IOHIDSystem -d 4 | awk '/HIDIdleTime/ && !n { n = $NF } END { print n }')
  if ((${idle:-0} > 600000000000)); then
    pmset sleepnow ||
      echo "The Mac did not sleep. If pmset -g shows SleepDisabled 1: sudo pmset -a disablesleep 0"
  else
    echo "The Mac is in use, not forcing sleep"
  fi
}
run "$@" </dev/null >>"$log" 2>&1 &
printf '\nPID %s, log %s\n' "$!" "$log"
