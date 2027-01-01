# Install guide: Windows, native

[简体中文](windows.md) · **English** · [Other setups](../../i18n/README.en.md#choose-a-setup)

WeChat and wx-dlh both run directly on Windows. This suits saving videos as you watch.

If you have wx-dlh, you can run `wx-dlh setup --check` to check prerequisites and `wx-dlh setup` to choose this setup.

| Item | Details |
|---|---|
| System and architecture | Windows 11 on x64. ARM and WSL are untested |
| Verified with | Windows 11 Pro 10.0.26100 and WeChat 4.1.15.12, 2026-12-27 |
| You need | WeChat that already plays Channels videos, administrator rights, and [uv](https://docs.astral.sh/uv/getting-started/installation/), which fetches Python for you |
| What changes | One locally generated certificate in the machine's certificate store and one HTTP proxy setting in WeChat. Both can be undone. The system proxy is not touched |

## First-time setup

1. Open PowerShell and install wx-dlh.

   ```powershell
   winget install --id astral-sh.uv -e
   ```

   Open a new PowerShell window, then run:

   ```powershell
   uv tool install --python 3.12 "wx-dlh @ https://github.com/amyteq/at_wxclip/archive/refs/heads/main.zip"
   wx-dlh --version
   ```

   If `wx-dlh` is not found, run `uv tool update-shell` and open a new PowerShell window.

2. Right-click PowerShell, choose Run as administrator, then create and trust the local certificate.

   ```powershell
   wx-dlh ca --install --system
   wx-dlh ca --list
   ```

   `--system` puts the certificate in the machine store (`LocalMachine\Root`), which is the location that was verified. Without `--system` it goes into the current user's store. That needs no administrator rights but is untested.

## Each time you use it

1. In a normal PowerShell window, make a folder and start wx-dlh in it. Capture logs and videos go there.

   ```powershell
   mkdir -Force ~\wx-dlh; cd ~\wx-dlh
   wx-dlh capture
   ```

2. Right-click the WeChat icon in the system tray, quit WeChat, and open it again.
3. **Do not log in yet.** In the login window, open the settings, choose the HTTP proxy and enter address `127.0.0.1` and port `8899`.
4. Log in and play a video in Channels.
5. `capture` stops by itself after it saves the first video, in `wx-dlh\downloads\`. Open the file and check the picture: WeChat preloads videos, so the first one captured may not be the one you clicked.
6. When you are done, quit WeChat from the tray, open it again, turn the proxy off in the login window's settings, and log in.

To save several videos in one go, use `wx-dlh capture --count 3`. To pick videos in a web page, see the [dashboard](../dashboard.md) (in Chinese).

## Troubleshooting

| What you see | What to do |
|---|---|
| Channels does not open, or warns about an insecure connection | WeChat does not trust the certificate yet. Check that `wx-dlh ca --list` finds it in the machine store, then quit WeChat from the tray and restart it |
| `capture` shows nothing | WeChat is not using the proxy. Repeat steps 2 and 3. Closing the window does not quit WeChat |
| You played a video but nothing was captured | Videos that WeChat only preloaded may leave no record. Click into the video and play it again |
| WeChat loads nothing after wx-dlh stops | WeChat still points at the stopped proxy. Turn it off as in step 6 |

If it still fails, go through the [verification handbook](../cross-platform-verification.md#windows) (in Chinese).

## Uninstall

Turn the proxy off in WeChat first, then run in an administrator PowerShell window:

```powershell
wx-dlh ca --remove --system
uv tool uninstall wx-dlh
```

The certificate and its private key stay in `.config\wx-dlh\ca` under your user folder. Delete that folder when you no longer need it.
