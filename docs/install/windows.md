# 安装指南：Windows 原生

**简体中文** · [English](windows.en.md) · [其他方案](../../README.md#选择方案)

微信和 wx-dlh 都直接装在 Windows 上，适合平时边看边存。

可选入口。已有 wx-dlh 时，运行 `wx-dlh setup --check` 查看条件，运行 `wx-dlh setup` 选择本方案。

| 项目 | 说明 |
|---|---|
| 系统和架构 | Windows 11，x64。ARM 和 WSL 未测 |
| 验证过的版本 | Windows 11 Pro 10.0.26100，微信 4.1.15.12，2026-12-27 |
| 需要准备 | 能正常播放视频号的微信，管理员权限，[uv](https://docs.astral.sh/uv/getting-started/installation/)（它会自动准备 Python） |
| 会改动什么 | 本机证书库多一张本机生成的证书，微信里多一个 HTTP 代理设置。两项都可以撤销，不改系统代理 |

## 首次安装

1. 打开 PowerShell，安装 wx-dlh。

   ```powershell
   winget install --id astral-sh.uv -e
   ```

   重新打开 PowerShell，再运行：

   ```powershell
   uv tool install --python 3.12 "wx-dlh @ https://github.com/amyteq/at_wxclip/archive/refs/heads/main.zip"
   wx-dlh --version
   ```

   提示找不到 `wx-dlh` 时，运行 `uv tool update-shell`，再重新打开 PowerShell。

2. 右键单击 PowerShell，选择「以管理员身份运行」，生成并信任本机证书。

   ```powershell
   wx-dlh ca --install --system
   wx-dlh ca --list
   ```

   `--system` 把证书装进本机证书库（`LocalMachine\Root`），这是验证过的位置。不加 `--system` 会装进当前用户的证书库，不需要管理员权限，但没有测过。

## 每次使用

1. 在普通 PowerShell 里新建一个文件夹并启动，抓取记录和视频都会放在这里。

   ```powershell
   mkdir -Force ~\wx-dlh; cd ~\wx-dlh
   wx-dlh capture
   ```

2. 右键单击系统托盘里的微信图标，选择「退出」，再重新打开微信。
3. **先别登录。** 在登录窗口打开设置，选择 HTTP 代理，填写地址 `127.0.0.1` 和端口 `8899`。
4. 登录微信，在视频号播放一条视频。
5. `capture` 存下第一个视频后自动停止，文件在 `wx-dlh\downloads\`。请打开核对画面，微信会预加载，抓到的不一定是你点开的那条。
6. 用完后从系统托盘退出微信，重新打开，在登录窗口的设置里关闭代理，再登录。

想一次存多条，用 `wx-dlh capture --count 3`。想在网页里挑选，见[面板](../dashboard.md)。

## 常见问题

| 现象 | 处理 |
|---|---|
| 视频号打不开，或提示连接不安全 | 微信还不信任证书。运行 `wx-dlh ca --list` 确认本机证书库里有，再从托盘退出并重启微信 |
| `capture` 一直没有反应 | 微信没有走代理。重做第 2、3 步。只关窗口不算退出 |
| 播放了但没有抓到 | 只预加载、没点开的视频可能没有记录。点开视频再播放一次 |
| 停止 wx-dlh 后微信打不开内容 | 微信还指着已停止的代理。按第 6 步关闭代理 |

仍然不行时，按[验证手册](../cross-platform-verification.md#windows)逐项检查。

## 卸载

先在微信里关闭代理，再在管理员 PowerShell 里运行：

```powershell
wx-dlh ca --remove --system
uv tool uninstall wx-dlh
```

证书和私钥文件留在用户目录的 `.config\wx-dlh\ca`，不再使用时可以自己删除。
