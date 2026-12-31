# 安装指南：Linux 原生

**简体中文** · [English](linux.en.md) · [其他方案](../../README.md#选择方案)

微信用 Flatpak 版，wx-dlh 从仓库运行。步骤比 macOS 和 Windows 多，因为 Linux 版微信的网页组件不认系统证书，要另外编译一个小组件。

可选入口。已有 wx-dlh 时，运行 `wx-dlh setup --check` 查看条件，运行 `wx-dlh setup` 选择本方案。在已建好开发环境的仓库里，等价写法是 `.venv/bin/python -m wx_dlh setup --check` 和 `.venv/bin/python -m wx_dlh setup`。

| 项目 | 说明 |
|---|---|
| 系统和架构 | Linux，x64，Flatpak 版微信（`com.tencent.WeChat`）。其他安装包和架构未测 |
| 验证过的版本 | Arch Linux，微信 4.0.1.11，2026-09-11 |
| 需要准备 | 能正常播放视频号的 Flatpak 版微信、git、C 编译器、openssl、certutil、Python 3.11+ 或 [uv](https://docs.astral.sh/uv/getting-started/installation/) |
| 会改动什么 | 用户证书库多一张本机生成的证书，微信的 Flatpak 设置多几项，微信里多一个 HTTP 代理设置。都可以撤销 |

Linux 版微信算电脑端。扫码登录后，你在其他电脑上的微信预计会下线。

## 首次安装

1. 装好依赖。

   ```bash
   sudo pacman -S --needed git gcc make openssl nss uv          # Arch
   sudo apt install git gcc make openssl libnss3-tools python3-venv   # Debian、Ubuntu
   ```

2. 取得仓库并安装 wx-dlh。

   ```bash
   git clone https://github.com/amyteq/at_wxclip
   cd at_wxclip
   make setup
   ```

3. 生成并信任本机证书。

   ```bash
   .venv/bin/python -m wx_dlh ca --install
   ```

4. 启动抓取，保持这个终端打开。

   ```bash
   .venv/bin/python -m wx_dlh capture
   ```

5. 在另一个终端进入仓库，让微信的网页组件也走代理并接受证书。脚本第一次运行时会自动编译小组件。

   ```bash
   scripts/run-wechat-proxied.sh --persist
   ```

6. 从托盘完全退出微信，再重新打开。
7. 在微信的「设置 → 通用设置 → 网络代理」里选择 HTTP 代理，填写地址 `127.0.0.1` 和端口 `8899`。
8. 在视频号播放一条视频。`capture` 存下第一个视频后自动停止，文件在仓库的 `downloads/` 里。请打开核对画面，微信会预加载，抓到的不一定是你点开的那条。

## 每次使用

先运行 `.venv/bin/python -m wx_dlh capture`，再播放视频。第 5 步的设置会一直有效，所以 **wx-dlh 没有运行时，微信打不开视频号。**

不想一直这样，就恢复直连：

```bash
scripts/run-wechat-proxied.sh --reset
```

再关闭微信里的代理并重启微信。`--reset` 会清掉这个微信的全部用户级 Flatpak 设置，包括你自己加的。下次使用前要重做第 3 至 7 步。

## 常见问题

| 现象 | 处理 |
|---|---|
| 弹出「您的连接不是私密连接」 | 网页组件还不接受证书。重做第 5、6 步。重新生成过证书也要重做 |
| 能聊天，但 `capture` 没有反应 | 网页组件没有走代理。确认第 5 步没有报错，并且微信已从托盘退出过 |
| 脚本提示 `nothing is listening` | 先启动 `capture` 或 `proxy`，再运行脚本 |
| 微信更新后失效 | 重新运行第 5 步。仍然不行时，请看操作手册 |

完整的判断方法见 [Linux 操作手册](../M0-runbook.md)。

## 卸载

先恢复直连，再运行 `.venv/bin/python -m wx_dlh ca --remove`，最后删除仓库文件夹。证书和私钥文件留在 `~/.config/wx-dlh/ca`，不再使用时可以自己删除。
