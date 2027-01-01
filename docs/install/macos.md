# 安装指南：macOS 原生

**简体中文** · [English](macos.en.md) · [其他方案](../../README.md#选择方案)

微信和 wx-dlh 都直接装在 Mac 上，适合平时边看边存。

可选入口。已有 wx-dlh 时，运行 `wx-dlh setup --check` 查看条件，运行 `wx-dlh setup` 选择本方案。

| 项目 | 说明 |
|---|---|
| 系统和架构 | macOS，Apple 芯片。Intel 未测 |
| 验证过的版本 | macOS 26.4.1（Apple M5），微信 4.2.1，2026-12-27 |
| 需要准备 | 能正常播放视频号的微信，[uv](https://docs.astral.sh/uv/getting-started/installation/)（它会自动准备 Python） |
| 会改动什么 | 登录钥匙串多一张本机生成的证书，微信里多一个 HTTP 代理设置。两项都可以撤销 |

## 首次安装

1. 安装 wx-dlh。

   ```bash
   brew install uv    # 没有 Homebrew 时，按 uv 官方说明安装
   uv tool install --python 3.12 "wx-dlh @ https://github.com/amyteq/at_wxclip/archive/refs/heads/main.zip"
   wx-dlh --version
   ```

   提示找不到 `wx-dlh` 时，运行 `uv tool update-shell`，再重新打开终端。

2. 生成并信任本机证书。系统会弹出密码框，请自己输入。不要在命令前加 `sudo`。

   ```bash
   wx-dlh ca --install
   wx-dlh ca --list      # 确认已装上
   ```

   验证时证书已在钥匙串里，这条安装命令还没有在 Mac 上单独测过。装完后视频号打不开时，见下面的常见问题。

## 每次使用

1. 新建一个文件夹并在里面启动，抓取记录和视频都会放在这里。

   ```bash
   mkdir -p ~/wx-dlh && cd ~/wx-dlh
   wx-dlh capture
   ```

2. 按 ⌘Q 完全退出微信，再重新打开。
3. **先别登录。** 在登录窗口点击设置齿轮，选择 HTTP 代理，填写地址 `127.0.0.1` 和端口 `8899`。登录后的「设置 → 通用」里没有这一项。
4. 登录微信，在视频号播放一条视频。
5. `capture` 存下第一个视频后自动停止，文件在 `~/wx-dlh/downloads/`。请打开核对画面，微信会预加载，抓到的不一定是你点开的那条。
6. 用完后按 ⌘Q 退出微信，重新打开，在登录窗口的设置齿轮里关闭代理，再登录。

想一次存多条，用 `wx-dlh capture --count 3`。想在网页里挑选，见[面板](../dashboard.md)。

## 常见问题

| 现象 | 处理 |
|---|---|
| 视频号打不开，或提示连接不安全 | 微信还不信任证书。运行 `wx-dlh ca --list` 确认已装上，再按 ⌘Q 重启微信 |
| `capture` 一直没有反应 | 微信没有走代理。重做第 2、3 步，核对地址和端口 |
| 存下的不是想要的视频 | 加大 `--count` 再抓一次，或用面板挑选 |
| 停止 wx-dlh 后微信打不开内容 | 微信还指着已停止的代理。按第 6 步关闭代理 |

仍然不行时，按[验证手册](../cross-platform-verification.md#macos)逐项检查。

## 卸载

先在微信里关闭代理，再运行：

```bash
wx-dlh ca --remove
uv tool uninstall wx-dlh
```

证书和私钥文件留在 `~/.config/wx-dlh/ca`，不再使用时可以自己删除。
