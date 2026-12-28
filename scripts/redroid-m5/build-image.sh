#!/bin/bash
# Run on macOS. Only the ID of the image built by this invocation goes to stdout.
set -euo pipefail
src=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
work=${1:?Pass the external work directory containing both libraries}
wrapper_hash=2b5a443e864904c4f93ab8e1b0fc64905d3ed5133d1d172576e37693f51bbbf4
stock_hash=0ae2ffa900c5d3d4381f1eaad1c61da1e9a2b0a9cead697db44f20a4e02a9f50
base=redroid/redroid@sha256:5a42a569ee1d7c71796c0385e906cbaa4c3e0a162a56d9f26b29bdb1befac13b

stage=$(mktemp -d "${TMPDIR:-/tmp}/redroid-m5.XXXXXX")
trap 'rm -r -- "$stage"' EXIT
stage_library() {
  local file=$1 expected=$2 actual
  install -m 0644 "$work/$file" "$stage/$file"
  actual=$(shasum -a 256 "$stage/$file")
  if [[ ${actual%% *} != "$expected" ]]; then
    echo "Unexpected SHA-256 for $file: ${actual%% *}" >&2
    exit 1
  fi
}
stage_library gralloc.redroid.so "$wrapper_hash"
stage_library gralloc.redroid.stock.so "$stock_hash"
install -m 0644 "$src/Dockerfile" "$stage/Dockerfile"

# No shared mounts or macOS metadata. Check the same pins again after transfer.
COPYFILE_DISABLE=1 tar --format=ustar --no-xattrs -C "$stage" -cf - \
  Dockerfile gralloc.redroid.so gralloc.redroid.stock.so |
  limactl shell --workdir=/tmp redroid-m5-rebuild bash -c '
set -euo pipefail
stage=$(mktemp -d)
cleanup() { rm -r -- "$stage"; }
trap cleanup EXIT
context=$(mktemp -d "$stage/context.XXXXXX")
cd "$context"
tar --no-same-owner -xpf -
printf "%s  %s\n" "$1" gralloc.redroid.so "$2" gralloc.redroid.stock.so |
  sha256sum -c - >&2
sudo docker image inspect "$3" >/dev/null
sudo docker build --platform=linux/arm64 --pull=false --network=none \
  --iidfile "$stage/iid" "$context" >&2
sudo cat "$stage/iid"
' build "$wrapper_hash" "$stock_hash" "$base"
