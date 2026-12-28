#!/bin/bash
# Run only inside the new Lima VM, with the ID printed by build-image.sh.
set -euo pipefail
name=redroid-wechat-galaxy
data=/var/lib/redroid-wechat/data-galaxy
image_ref=${1:?Pass the image ID printed by build-image.sh}
wrapper_hash=2b5a443e864904c4f93ab8e1b0fc64905d3ed5133d1d172576e37693f51bbbf4
stock_hash=0ae2ffa900c5d3d4381f1eaad1c61da1e9a2b0a9cead697db44f20a4e02a9f50

existing=$(sudo docker container ls -a --filter "name=^/$name$" --format '{{.Names}}')
if [[ -n $existing ]]; then
  echo "Container $name already exists." >&2
  exit 1
fi
if ! local_id=$(sudo docker image inspect --format '{{.Id}}' "$image_ref") || [[ $local_id != "$image_ref" ]]; then
  echo "Missing or unexpected local image. Required $image_ref" >&2
  exit 1
fi
listeners=$(ss -H -ltn 'sport = :5557')
if [[ -n $listeners ]]; then
  echo 'VM port 5557 is in use.' >&2
  exit 1
fi

# An image ID changes with the build time, so check the libraries inside the image.
tmp=$(mktemp -d)
cid=$(sudo docker create --pull=never --platform=linux/arm64 "$image_ref")
trap 'sudo docker rm -v "$cid" >/dev/null; rm -rf -- "$tmp"' EXIT
cd "$tmp"
for lib in gralloc.redroid.so gralloc.redroid.stock.so; do
  sudo docker cp -a "$cid:/vendor/lib64/hw/$lib" "$lib"
  if [[ $(stat -c '%u:%g %a' "$lib") != '0:0 644' ]]; then
    echo "Unexpected owner or mode for $lib in the image." >&2
    exit 1
  fi
done
printf '%s  %s\n' "$wrapper_hash" gralloc.redroid.so "$stock_hash" gralloc.redroid.stock.so |
  sha256sum -c - >&2

# Only the parent can be reused. An orphaned /data must keep its content and mode.
sudo mkdir -p "${data%/*}"
if ! sudo mkdir -m 0700 "$data"; then
  echo "Cannot create a fresh $data. Leaving existing data intact." >&2
  exit 1
fi
sudo docker run -d --name "$name" --privileged --restart unless-stopped --pull=never \
  --platform linux/arm64 \
  --mount "type=bind,src=$data,dst=/data" \
  --publish 127.0.0.1:5557:5555 \
  "$image_ref" \
  androidboot.use_memfd=1 androidboot.redroid_gpu_mode=guest \
  androidboot.redroid_width=1752 androidboot.redroid_height=2800 \
  androidboot.redroid_dpi=340 androidboot.redroid_fps=30 \
  ro.build.characteristics=tablet \
  ro.product.brand=samsung ro.product.manufacturer=samsung \
  ro.product.model=SM-X800 ro.product.device=gts8pwifi ro.product.name=gts8pwifi
