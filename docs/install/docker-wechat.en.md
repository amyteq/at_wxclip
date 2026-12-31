# Install guide: proxy and WeChat for Linux, both in Docker

[简体中文](docker-wechat.md) · **English** · [Other setups](../../i18n/README.en.md#choose-a-setup)

The original WeChat for Linux, its display, the proxy and the dashboard run in four separate containers. The certificate is installed only inside a container, so the computer's certificate store is not changed. **This setup is experimental.** It suits people who know Docker and want WeChat isolated from the computer.

If you have wx-dlh, you can run `wx-dlh setup --check` to check prerequisites and `wx-dlh setup` to choose this setup. The wizard leaves containers stopped. The manual steps below require no Python installation on the host.

| Item | Details |
|---|---|
| System and architecture | Linux on amd64 only, with a local X desktop. Wayland-only sessions are untested |
| Verified with | One Linux computer and WeChat 4.1.13.29, 2026-12-28. Login, playback and capture passed. Downloading was only tested with an earlier temporary configuration |
| You need | Docker Engine and a recent Compose v2, Bash 5.1+, xauth, mcookie, a local X desktop, and the download address and SHA-256 of the official WeChat deb package for Linux |
| What changes | Only new Docker images, containers, networks and volumes. The computer's certificate store and system proxy are not changed |

WeChat in the container counts as a computer login. After you scan the code, expect WeChat on your other computer to be logged out. Keep the image that contains WeChat on your own machine and never push it to a registry.

## First-time setup

1. Get the repository and check that ports `8899` and `8080` are free.

   ```bash
   git clone https://github.com/amyteq/at_wxclip
   cd at_wxclip
   ```

2. Find the download address of the x86 deb package on the [official WeChat for Linux site](https://linux.weixin.qq.com/). Download a copy yourself and compute its checksum with `sha256sum`.
3. In one terminal, enter the address and the checksum, then start. The first run builds three images on your machine.

   ```bash
   export COMPOSE_PROJECT_NAME="wx-dlh-trial-$(date +%s)"
   read -r -p 'Official package URL ' WECHAT_DEB_URL
   read -r -p 'Verified SHA-256 ' WECHAT_DEB_SHA256
   export WECHAT_DEB_URL WECHAT_DEB_SHA256
   export WX_DLH_GATEWAY=proxy
   bash scripts/gateway.sh
   ```

   Write down the value of `COMPOSE_PROJECT_NAME`. You need the same name next time to keep your login and downloaded videos.

4. When the WeChat window appears, **do not scan the code yet**. Click the gear in the login window, choose the HTTP proxy, enter address `proxy` and port `8899`, and click Save.
5. Follow the [checks before scanning](../docker.md#机主扫码前检查26) (in Chinese) to confirm that WeChat connects only to the proxy, then scan the code with your phone.
6. Play a video in Channels, open http://127.0.0.1:8080 and click download.

## Each time you use it

Run `bash scripts/gateway.sh` with the same `COMPOSE_PROJECT_NAME` and package values, and keep the terminal open. Press `Ctrl-C` to stop. Containers and temporary files are cleaned up, and the data volumes are kept.

There is no sound by default. To add it, see [optional one-way sound](../docker.md#可选的单向声音) (in Chinese).

## Troubleshooting

| What you see | What to do |
|---|---|
| The start script stops early | Read the reason in the terminal, then check [preparing the machine and the package](../docker.md#准备本机和原版包) (in Chinese) |
| Clicking the gear does nothing | Stop and start again. Do not rebuild the display container on its own |
| Something is left over after stopping | Clean up as described in [stopping and keeping state](../docker.md#停止并保留状态) (in Chinese) |

The isolation design, step-by-step checks and scope of the tests are in the [Docker reference](../docker.md#单机网关试验) (in Chinese).
