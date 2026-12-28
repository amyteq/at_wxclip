#!/bin/sh
# Run on macOS. Keep the NDK and both HALs in an external work directory.
set -eu
src=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ndk=${1:?Pass the Android NDK r30 directory}
out=${2:?Pass the work directory containing gralloc.redroid.stock.so}
bin="$ndk/toolchains/llvm/prebuilt/darwin-x86_64/bin"
if ! grep -Eq '^Pkg\.Revision[[:space:]]*=[[:space:]]*30\.0\.16248370[[:space:]]*$' "$ndk/source.properties"; then
  echo 'Expected Android NDK r30 (30.0.16248370).' >&2
  exit 1
fi

"$bin/aarch64-linux-android33-clang" -std=c11 -O2 -fPIC -fvisibility=hidden -Wall -Wextra -Werror \
  -shared -Wl,-soname,gralloc.redroid.so -Wl,-Bsymbolic -Wl,-z,defs \
  -Wl,-z,relro -Wl,-z,now -Wl,-z,max-page-size=4096 \
  "$src/gralloc_wrapper.c" -ldl -llog -o "$out/gralloc.redroid.so"
# Keep only what Android loads, so the hash does not depend on the NDK's host system.
"$bin/llvm-strip" --strip-all --remove-section=.comment "$out/gralloc.redroid.so"
