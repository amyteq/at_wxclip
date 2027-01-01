# Install guide: proxy in Docker, WeChat on the computer

[简体中文](docker.md) · **English** · [Other setups](../../i18n/README.en.md#choose-a-setup)

The wx-dlh proxy and dashboard run in Docker while WeChat stays on the computer as usual. This suits people who already use Docker and would rather not install Python. **You still have to trust the certificate and set WeChat's proxy on the computer itself.**

If you have wx-dlh, you can run `wx-dlh setup --check` to check prerequisites and `wx-dlh setup` to choose this setup. The wizard leaves containers stopped. The manual steps below require no Python installation on the host.

| Item | Details |
|---|---|
| System and architecture | macOS (arm64) and Windows 11 (x64) each passed one round of tests. Linux was only tested with simulated requests, not with real WeChat playback. The image has been built on amd64 and on arm64 Macs |
| Verified with | Docker Desktop 4.103.0 and WeChat 4.2.1, 2026-12-28 |
| You need | WeChat that already plays Channels videos, git, and [Docker Desktop](https://docs.docker.com/desktop/). On Linux, Docker Engine with Compose v2 |
| What changes | One locally generated certificate in the computer's certificate store and one HTTP proxy setting in WeChat. Both can be undone |

Version 1.0.0 does not promise support for this setup.

## First-time setup

1. Get the repository and start it. The first run builds the image, which takes a while.

   ```bash
   git clone https://github.com/amyteq/at_wxclip
   cd at_wxclip
   mkdir -p ~/.config/wx-dlh/ca captures downloads processed   # Linux only
   docker compose up -d --build
   docker compose logs proxy      # look for "listening on"
   ```

2. Make the computer trust the certificate that the container created.

   - **macOS**: run `scripts/trust-ca.sh` and type your password when asked.
   - **Windows**: in an administrator PowerShell window, run:

     ```powershell
     certutil -addstore Root "$env:USERPROFILE\.config\wx-dlh\ca\mitmproxy-ca-cert.pem"
     ```

   - **Linux**: run `scripts/trust-ca.sh`, then `scripts/run-wechat-proxied.sh --persist`. The [native Linux guide](linux.en.md) explains why.

3. Set WeChat's proxy to address `127.0.0.1` and port `8899`. Where to find the setting depends on the system: see the [macOS](macos.en.md#each-time-you-use-it), [Windows](windows.en.md#each-time-you-use-it) or [Linux](linux.en.md#first-time-setup) guide.

## Each time you use it

1. Run `docker compose up -d` in the repository folder.
2. Check that WeChat's proxy is set, then play a video in Channels.
3. Open http://127.0.0.1:8080 and click download in the list. Files go to `downloads/` in the repository.
4. When you are done, run `docker compose down` and turn off the proxy in WeChat.

## Troubleshooting

| What you see | What to do |
|---|---|
| Channels does not open, or warns about an insecure connection | The certificate is missing, or WeChat was not fully quit after you installed it. Repeat step 2 and restart WeChat |
| No new entries in the dashboard | Run `docker compose logs -f proxy` to see whether WeChat reaches the proxy |
| The port is in use | Stop any `wx-dlh` running directly on the computer. To change the port, see the [Docker reference](../docker.md#配置) (in Chinese) |

Settings, one-off captures, security notes and the scope of the tests are in the [Docker reference](../docker.md) (in Chinese).

## Uninstall

Turn the proxy off in WeChat first, then run `docker compose down --rmi all`. To remove the certificate on macOS or Linux, run `scripts/trust-ca.sh --remove`. On Windows, open Manage computer certificates and delete the certificate named `mitmproxy` under Trusted Root Certification Authorities. If you have installed other mitmproxy certificates, compare the fingerprints first.
