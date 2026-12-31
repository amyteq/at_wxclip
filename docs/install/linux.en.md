# Install guide: Linux, native

[简体中文](linux.md) · **English** · [Other setups](../../i18n/README.en.md#choose-a-setup)

WeChat runs as a Flatpak and wx-dlh runs from a checkout of this repository. There are more steps than on macOS or Windows because the web component of WeChat for Linux ignores the system's certificates, so a small helper has to be compiled.

If you have wx-dlh, you can run `wx-dlh setup --check` to check prerequisites and `wx-dlh setup` to choose this setup. In a checkout with the development environment ready, use `.venv/bin/python -m wx_dlh setup --check` and `.venv/bin/python -m wx_dlh setup`.

| Item | Details |
|---|---|
| System and architecture | Linux on x64 with the Flatpak build of WeChat (`com.tencent.WeChat`). Other packages and architectures are untested |
| Verified with | Arch Linux and WeChat 4.0.1.11, 2026-09-11 |
| You need | The Flatpak WeChat that already plays Channels videos, git, a C compiler, openssl, certutil, and Python 3.11+ or [uv](https://docs.astral.sh/uv/getting-started/installation/) |
| What changes | One locally generated certificate in your user certificate stores, a few Flatpak overrides for WeChat and one HTTP proxy setting in WeChat. All can be undone |

WeChat for Linux counts as a computer login. After you scan the code, expect WeChat on your other computer to be logged out.

## First-time setup

1. Install the dependencies.

   ```bash
   sudo pacman -S --needed git gcc make openssl nss uv          # Arch
   sudo apt install git gcc make openssl libnss3-tools python3-venv   # Debian, Ubuntu
   ```

2. Get the repository and install wx-dlh.

   ```bash
   git clone https://github.com/amyteq/at_wxclip
   cd at_wxclip
   make setup
   ```

3. Create and trust the local certificate.

   ```bash
   .venv/bin/python -m wx_dlh ca --install
   ```

4. Start capturing and keep this terminal open.

   ```bash
   .venv/bin/python -m wx_dlh capture
   ```

5. In a second terminal, go to the repository and make WeChat's web component use the proxy and accept the certificate. The script compiles the helper on its first run.

   ```bash
   scripts/run-wechat-proxied.sh --persist
   ```

6. Quit WeChat completely from the tray and open it again.
7. In WeChat, open 设置 → 通用设置 → 网络代理 (Settings → General → Network proxy), choose the HTTP proxy and enter address `127.0.0.1` and port `8899`.
8. Play a video in Channels. `capture` stops by itself after it saves the first video, in `downloads/` inside the repository. Open the file and check the picture: WeChat preloads videos, so the first one captured may not be the one you clicked.

## Each time you use it

Run `.venv/bin/python -m wx_dlh capture` first, then play the video. The settings from step 5 stay in place, so **WeChat cannot open Channels while wx-dlh is not running.**

To go back to a direct connection:

```bash
scripts/run-wechat-proxied.sh --reset
```

Then turn the proxy off in WeChat and restart it. `--reset` clears every user-level Flatpak override for WeChat, including any you added yourself. Repeat steps 3 to 7 before the next use.

## Troubleshooting

| What you see | What to do |
|---|---|
| 您的连接不是私密连接 (Your connection is not private) | The web component does not accept the certificate yet. Repeat steps 5 and 6. Also repeat them after creating a new certificate |
| Chat works but `capture` shows nothing | The web component is not using the proxy. Check that step 5 reported no error and that you quit WeChat from the tray |
| The script says `nothing is listening` | Start `capture` or `proxy` first, then run the script |
| It stopped working after a WeChat update | Run step 5 again. If that does not help, see the runbook |

The full set of checks is in the [Linux runbook](../M0-runbook.md) (in Chinese).

## Uninstall

Go back to a direct connection first, run `.venv/bin/python -m wx_dlh ca --remove`, then delete the repository folder. The certificate and its private key stay in `~/.config/wx-dlh/ca`. Delete that folder when you no longer need it.
