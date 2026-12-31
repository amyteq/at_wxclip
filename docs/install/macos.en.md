# Install guide: macOS, native

[简体中文](macos.md) · **English** · [Other setups](../../i18n/README.en.md#choose-a-setup)

WeChat and wx-dlh both run directly on the Mac. This suits saving videos as you watch.

If you have wx-dlh, you can run `wx-dlh setup --check` to check prerequisites and `wx-dlh setup` to choose this setup.

| Item | Details |
|---|---|
| System and architecture | macOS on Apple silicon. Intel is untested |
| Verified with | macOS 26.4.1 (Apple M5) and WeChat 4.2.1, 2026-12-27 |
| You need | WeChat that already plays Channels videos, and [uv](https://docs.astral.sh/uv/getting-started/installation/), which fetches Python for you |
| What changes | One locally generated certificate in your login keychain and one HTTP proxy setting in WeChat. Both can be undone |

## First-time setup

1. Install wx-dlh.

   ```bash
   brew install uv    # without Homebrew, follow uv's own instructions
   uv tool install --python 3.12 "wx-dlh @ https://github.com/amyteq/at_wxclip/archive/refs/heads/main.zip"
   wx-dlh --version
   ```

   If `wx-dlh` is not found, run `uv tool update-shell` and open a new terminal.

2. Create and trust the local certificate. macOS asks for your password; type it yourself. Do not put `sudo` in front of the command.

   ```bash
   wx-dlh ca --install
   wx-dlh ca --list      # confirm that it is there
   ```

   The certificate was already in the keychain when this setup was verified, so this install command has not been tested on a Mac by itself. If Channels does not open afterwards, see Troubleshooting below.

## Each time you use it

1. Make a folder and start wx-dlh in it. Capture logs and videos go there.

   ```bash
   mkdir -p ~/wx-dlh && cd ~/wx-dlh
   wx-dlh capture
   ```

2. Quit WeChat completely with ⌘Q and open it again.
3. **Do not log in yet.** In the login window, click the settings gear, choose the HTTP proxy and enter address `127.0.0.1` and port `8899`. This option does not exist in Settings → General after you log in.
4. Log in and play a video in Channels.
5. `capture` stops by itself after it saves the first video, in `~/wx-dlh/downloads/`. Open the file and check the picture: WeChat preloads videos, so the first one captured may not be the one you clicked.
6. When you are done, quit WeChat with ⌘Q, open it again, turn the proxy off under the gear in the login window, and log in.

To save several videos in one go, use `wx-dlh capture --count 3`. To pick videos in a web page, see the [dashboard](../dashboard.md) (in Chinese).

## Troubleshooting

| What you see | What to do |
|---|---|
| Channels does not open, or warns about an insecure connection | WeChat does not trust the certificate yet. Check `wx-dlh ca --list`, then restart WeChat with ⌘Q |
| `capture` shows nothing | WeChat is not using the proxy. Repeat steps 2 and 3 and check the address and port |
| The wrong video was saved | Capture again with a larger `--count`, or pick it in the dashboard |
| WeChat loads nothing after wx-dlh stops | WeChat still points at the stopped proxy. Turn it off as in step 6 |

If it still fails, go through the [verification handbook](../cross-platform-verification.md#macos) (in Chinese).

## Uninstall

Turn the proxy off in WeChat first, then run:

```bash
wx-dlh ca --remove
uv tool uninstall wx-dlh
```

The certificate and its private key stay in `~/.config/wx-dlh/ca`. Delete that folder when you no longer need it.
