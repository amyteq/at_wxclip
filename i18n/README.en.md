# at_wxclip

[简体中文](../README.md) · **English**

This page is translated from the Chinese README at commit [d3db10f](https://github.com/amyteq/at_wxclip/blob/d3db10fa31b65d86e5637b56d7af6c35e009a036/README.md) and may lag behind it.

[![MIT licence](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](../LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue?style=flat-square)](../pyproject.toml)

Save the WeChat Channels videos that you can already play in your own WeChat as ordinary MP4 files. Then, if you like, take screenshots, extract on-screen text, transcribe speech and write a summary. The command-line tool is called **wx-dlh** and comes with a dashboard for picking and downloading videos in your browser.

> **Personal use only.** Use it only to save content that already plays normally in your own WeChat. It does not break paid or restricted content, bulk scrape other people's accounts or redistribute downloaded media. This project is not affiliated with WeChat or Tencent.

## Choose a setup

There are two ways to download a video. **Proxy**: WeChat plays as usual while wx-dlh picks up the link and the key on your computer, downloads the file and decrypts it. **Redroid**: you log in to WeChat on an Android tablet inside a virtual machine, and wx-dlh saves the cache that WeChat has already decrypted.

| Setup | System and architecture | Difficulty | Verified | Main drawbacks |
|---|---|---|---|---|
| [macOS, native](../docs/install/macos.en.md) | macOS on Apple silicon. Intel is untested | Medium | ✅ Capture, download and playback passed | The proxy can only be set in WeChat's login window |
| [Windows, native](../docs/install/windows.en.md) | Windows 11 on x64. ARM and WSL are untested | Medium | ✅ Capture, download and playback passed | Installing the certificate needs administrator rights |
| [Linux, native](../docs/install/linux.en.md) | Linux on x64 with the Flatpak WeChat | Hard | ✅ Capture, download and playback passed | You compile a small helper and change Flatpak settings. A WeChat update may break it |
| [Proxy in Docker, WeChat on the computer](../docs/install/docker.en.md) | macOS (arm64) and Windows (x64). The image is arm64 or amd64 | Medium | ✅ One passing round on each. ⚠️ Not tested with real WeChat on Linux | The certificate and WeChat's proxy still have to be set on the computer |
| [Proxy and WeChat for Linux, both in Docker](../docs/install/docker-wechat.en.md) | Linux on amd64 only, with an X desktop | Hard | ⚠️ Login, playback and capture passed. Download was only tested with an earlier configuration | Experimental, tested on one computer |
| [Tablet WeChat in Redroid](../docs/install/redroid.en.md) | Apple M5 Mac, arm64 containers only | Hardest | ⚠️ Works on one Mac. A clean reinstall has not been verified | You build a virtual machine by hand, and automated tapping puts the account at some risk |

- **Save videos as you watch:** use the native setup for your computer.
- **You would rather not install Python:** run the proxy in Docker and keep WeChat on the computer.
- **Save past videos from a chat unattended:** use Redroid.

With the first five setups you have to play a video in WeChat before it can be captured. WeChat preloads videos, so what is captured may not be the one you clicked. Download links expire, so download soon.

## Quick start

### Use the setup wizard

If you already have wx-dlh, the first command checks this computer and lists the six setups. The second guides you through one choice in a terminal. Add `--lang zh` or `--lang en` to switch languages.

```bash
wx-dlh setup --check
wx-dlh setup
```

If you do not have the command yet, download the script for your system to a file. Open it, read it and then run it from the directory where you saved it.

- On macOS or Linux, download [install.sh](../scripts/install.sh) and run `bash ./install.sh`.
- On Windows, download [install.ps1](../scripts/install.ps1) and run `.\install.ps1` in regular PowerShell. If your execution policy blocks it, follow the manual instructions.

The script asks separately before installing missing tools (uv, Python 3.12 and wx-dlh from the main branch on GitHub), then opens the wizard. It locates commands for the current process only and leaves shell profiles unchanged. Only native macOS offers to run the certificate installation command after confirmation. Make all other changes and sign in yourself. The table shows past results for each setup. See [CLI usage](../docs/usage.md#安装向导) (Chinese) for check coverage and exit codes.

### Manual installation

This example is for macOS. For other systems, see the guides in the table above.

```bash
brew install uv
uv tool install --python 3.12 "wx-dlh @ https://github.com/amyteq/at_wxclip/archive/refs/heads/main.zip"
wx-dlh ca --install                  # create and trust the local certificate, once per computer
mkdir -p ~/wx-dlh && cd ~/wx-dlh
wx-dlh capture                       # start the proxy, stop after saving the first video
```

Once `capture` is running, quit WeChat with ⌘Q and open it again. In the login window, click the settings gear and set the HTTP proxy to `127.0.0.1`, port `8899`. Then log in and play a video. Remember to turn the proxy off in WeChat when you are done. The [macOS guide](../docs/install/macos.en.md) has every step.

wx-dlh is not on PyPI yet, so it installs from GitHub for now.

## After installing

These documents are in Chinese.

| Goal | Where to look |
|---|---|
| Pick, download and play videos in your browser | Run `wx-dlh serve`. See the [dashboard](../docs/dashboard.md) |
| Rules for capturing, resuming, certificates and outbound proxies | [Command-line usage](../docs/usage.md) |
| Screenshots, text extraction, transcription and summaries | Run `wx-dlh process VIDEO`. See [post-processing](../docs/post-processing.md) |
| Run steps automatically after each download | [Configurable pipelines](../docs/post-processing.md#可配置的后处理流水线) |
| Archive to notes and external storage | [Summaries to Obsidian, videos to DS8T](../docs/post-processing.md#将摘要写入-obsidian把视频复制到-ds8t) |
| Upgrade from the old name, wxclip | [Upgrade notes](../docs/usage.md#从-wxclip-升级) |

## How it works

The first 128 KiB of a Channels file is encrypted when it comes from the CDN. wx-dlh runs a proxy on your computer that adds a script to the Channels page, reads each video's link and its key (`decode_key`), downloads the file directly and uses the key to decrypt that first part. The flow chart, common misunderstandings and tech stack are in [how it works](../docs/how-it-works.md) (in Chinese).

## Development

```bash
make setup          # create .venv and install dependencies
make lint test      # lint and test
```

Without uv, `make setup` falls back to `python3 -m venv` and pip. CI runs only when a maintainer starts it, so check locally before you submit. All documents are listed in [docs/](../docs/README.md) (mostly in Chinese), and [AGENTS.md](../AGENTS.md) has the rules for coding agents (in English).

## Sponsors

Sponsorship goes to the `amyteq` organisation through GitHub Sponsors, as named in [`.github/FUNDING.yml`](../.github/FUNDING.yml). The organisation's Sponsors profile is not open yet. Until it is, the repository's Sponsor button does nothing.

## Star history

<a href="https://www.star-history.com/?repos=amyteq%2Fat_wxclip&amp;type=date">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=amyteq/at_wxclip&amp;type=date&amp;theme=dark" />
    <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=amyteq/at_wxclip&amp;type=date" />
    <img alt="at_wxclip star history" src="https://api.star-history.com/chart?repos=amyteq/at_wxclip&amp;type=date" />
  </picture>
</a>

## Credits

The method follows [WeChatVideoDownloader](https://github.com/harrysun2006/WeChatVideoDownloader), a fork of lecepin/WeChatVideoDownloader.

## License

[MIT](../LICENSE)
