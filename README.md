# at_wxclip

**简体中文** · [English](https://github.com/amyteq/at_wxclip/blob/main/i18n/README.en.md)

[![MIT 许可证](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](https://github.com/amyteq/at_wxclip/blob/main/LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue?style=flat-square)](https://github.com/amyteq/at_wxclip/blob/main/pyproject.toml)

把你在自己微信里能播放的视频号视频存成普通 MP4 文件，再按需截屏、提取文字、转写语音和生成总结。命令行工具叫 **wx-dlh**，附带一个在浏览器里挑选和下载的面板。

> **仅限个人使用。** 只用于保存本人微信里已能正常播放的内容。不破解付费或受限内容，不批量抓取他人账号，不再分发下载的媒体。本项目与微信、腾讯没有关系。

## 选择方案

下载视频有两条路。**代理**：微信照常播放，wx-dlh 在本机截取链接和密钥，下载后解密。**Redroid**：在虚拟机里的安卓平板上登录微信，直接保存已经解密的缓存。

| 方案 | 系统和架构 | 安装难度 | 验证情况 | 主要问题 |
|---|---|---|---|---|
| [macOS 原生](https://github.com/amyteq/at_wxclip/blob/main/docs/install/macos.md) | macOS，Apple 芯片。Intel 未测 | 中 | ✅ 抓取、下载、播放都通过 | 只能在微信登录窗口设代理 |
| [Windows 原生](https://github.com/amyteq/at_wxclip/blob/main/docs/install/windows.md) | Windows 11，x64。ARM 和 WSL 未测 | 中 | ✅ 抓取、下载、播放都通过 | 装证书要管理员权限 |
| [Linux 原生](https://github.com/amyteq/at_wxclip/blob/main/docs/install/linux.md) | Linux，x64，Flatpak 版微信 | 难 | ✅ 抓取、下载、播放都通过 | 要编译一个小组件并改 Flatpak 设置，微信更新后可能失效 |
| [代理在 Docker，微信在本机](https://github.com/amyteq/at_wxclip/blob/main/docs/install/docker.md) | macOS（arm64）、Windows（x64）。镜像为 arm64 或 amd64 | 中 | ✅ 两个系统各通过一轮。⚠️ Linux 上没有用真实微信测过 | 证书和微信代理仍要在本机设置 |
| [代理和 Linux 微信都在 Docker](https://github.com/amyteq/at_wxclip/blob/main/docs/install/docker-wechat.md) | Linux，仅 amd64，需要 X 桌面 | 难 | ⚠️ 登录、播放、抓取通过，下载只在较早的配置下测过 | 试验性质，只测过一台电脑 |
| [Redroid 平板微信](https://github.com/amyteq/at_wxclip/blob/main/docs/install/redroid.md) | Apple M5 Mac，容器仅 arm64 | 最难 | ⚠️ 只在一台 Mac 上跑通，没有从零重装验证过 | 要手工搭虚拟机，自动点击有账号风险 |

- **平时边看边存：** 选电脑系统对应的原生方案。
- **不想装 Python：** 选代理在 Docker、微信在本机。
- **要无人值守，补存聊天里的历史视频：** 选 Redroid。

前五种方案都要在微信里播放视频才能抓到，微信会预加载，抓到的不一定是你点开的那条。下载链接会过期，请尽快下载。

## 快速开始

### 使用安装向导

已有 wx-dlh 时，第一条命令只检查本机并列出六种方案，第二条在终端里引导你选择一项。可以加 `--lang zh` 或 `--lang en` 切换语言。

```bash
wx-dlh setup --check
wx-dlh setup
```

还没有命令时，先把对应脚本下载为文件，打开阅读，确认后在保存脚本的目录运行。

- macOS 和 Linux 用 [install.sh](https://github.com/amyteq/at_wxclip/blob/main/scripts/install.sh)，运行 `bash ./install.sh`。
- Windows 用 [install.ps1](https://github.com/amyteq/at_wxclip/blob/main/scripts/install.ps1)，在普通 PowerShell 运行 `.\install.ps1`。执行策略不允许时请走手动路线。

脚本在安装缺少的 uv、Python 3.12 和 wx-dlh 前会逐项征求你的同意，安装来源以运行前显示的命令为准。脚本只在当前进程定位命令，不改启动文件，安装完成后启动向导。向导只在 Mac 原生方案中经你确认后运行证书安装命令。其余改动和登录都由本人操作。上表记录的是各方案以往的测试，向导的检查范围和退出码见[命令行用法](https://github.com/amyteq/at_wxclip/blob/main/docs/usage.md#安装向导)。

### 手动安装

以 macOS 为例，其他系统见上表里的指南。

```bash
brew install uv
uv tool install --python 3.12 "wx-dlh @ https://github.com/amyteq/at_wxclip/archive/refs/heads/main.zip"
wx-dlh ca --install                  # 生成并信任本机证书，每台电脑一次
mkdir -p ~/wx-dlh && cd ~/wx-dlh
wx-dlh capture                       # 启动代理，存下第一个视频后停止
```

`capture` 启动后，按 ⌘Q 退出微信并重新打开，在登录窗口点设置齿轮，把 HTTP 代理设为 `127.0.0.1`、端口 `8899`，登录后播放一条视频。用完记得关闭微信里的代理。完整步骤见 [macOS 指南](https://github.com/amyteq/at_wxclip/blob/main/docs/install/macos.md)。

上面的命令从 GitHub 主分支的源码压缩包安装 wx-dlh。

## 装好之后

| 想做什么 | 说明 |
|---|---|
| 在浏览器里挑选、下载、播放 | 运行 `wx-dlh serve`，见[面板](https://github.com/amyteq/at_wxclip/blob/main/docs/dashboard.md) |
| 了解抓取、续传、证书和出站代理的规则 | [命令行用法](https://github.com/amyteq/at_wxclip/blob/main/docs/usage.md) |
| 截屏、提取文字、转写语音、生成总结 | 运行 `wx-dlh process 视频文件`，见[视频后处理](https://github.com/amyteq/at_wxclip/blob/main/docs/post-processing.md) |
| 下载后自动按步骤处理 | [可配置的后处理流水线](https://github.com/amyteq/at_wxclip/blob/main/docs/post-processing.md#可配置的后处理流水线) |
| 归档到笔记和外接存储 | [将摘要写入 Obsidian，把视频复制到 DS8T](https://github.com/amyteq/at_wxclip/blob/main/docs/post-processing.md#将摘要写入-obsidian把视频复制到-ds8t) |
| 从旧名 wxclip 升级 | [升级说明](https://github.com/amyteq/at_wxclip/blob/main/docs/usage.md#从-wxclip-升级) |

## 工作原理

视频号的文件从 CDN 下载下来后，前 128 KiB 是加密的。wx-dlh 在本机代理里给视频号页面加一段脚本，拿到每条视频的链接和密钥 `decode_key`，再直接下载，用密钥解开开头这一段。流程图、容易搞错的地方和技术栈见[工作原理](https://github.com/amyteq/at_wxclip/blob/main/docs/how-it-works.md)。

## 开发

```bash
make setup          # 创建 .venv 并安装依赖
make lint test      # 检查和测试
```

| 文档 | 内容 |
|---|---|
| [docs/](https://github.com/amyteq/at_wxclip/blob/main/docs/README.md) | 全部文档的目录 |
| [docs/directory-guide.md](https://github.com/amyteq/at_wxclip/blob/main/docs/directory-guide.md) | 各目录的职责，什么不进 Git |
| [docs/development-plan.md](https://github.com/amyteq/at_wxclip/blob/main/docs/development-plan.md) | 里程碑和开发计划 |
| [docs/project-background.md](https://github.com/amyteq/at_wxclip/blob/main/docs/project-background.md) | 背景、协议发现和实测记录 |
| [AGENTS.md](https://github.com/amyteq/at_wxclip/blob/main/AGENTS.md) | 智能体协作约定 |

没有 uv 时，`make setup` 会改用 `python3 -m venv` 和 pip。用 micromamba 时，自己建一个 Python 3.11 以上的环境并激活，运行 `pip install -e '.[dev]'`，之后用 `make lint test PY=python`。仓库的 CI 只能由维护者手动运行，提交前请在本地检查。

### 开发流程 skill

开发流程 skill 来自 [gitmunk](https://github.com/amyteq/gitmunk) 的 `dev-skills` 插件，由每个人在用户级安装（[安装说明](https://github.com/amyteq/gitmunk/blob/main/docs/install.md)），本仓库的 `.claude/settings.json` 不启用它。`/dev-review-pr` 跑有界的 PR 评审和修复循环，不会合并 PR。`/dev-refine-issue` 把一条已有 issue 改写成可派发的工单，不碰代码。在 Codex 里写作 `$dev-skills:dev-review-pr` 和 `$dev-skills:dev-refine-issue`。

它们取代了仓库原先自带的 `at-review-pr` 与 `at-refine-issue`，旧副本留在 `.claude/archived/`，不再加载（[amyteq/tt_tools#33](https://github.com/amyteq/tt_tools/issues/33)）。

## 赞助

赞助通过 GitHub Sponsors 支付给 `amyteq` 组织，由 [`.github/FUNDING.yml`](https://github.com/amyteq/at_wxclip/blob/main/.github/FUNDING.yml) 指定。组织的 Sponsors 资料还没有开通，开通前仓库的赞助按钮没有作用。

## Star 历史

<a href="https://www.star-history.com/?repos=amyteq%2Fat_wxclip&amp;type=date">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=amyteq/at_wxclip&amp;type=date&amp;theme=dark" />
    <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=amyteq/at_wxclip&amp;type=date" />
    <img alt="at_wxclip 的 star 历史" src="https://api.star-history.com/chart?repos=amyteq/at_wxclip&amp;type=date" />
  </picture>
</a>

## 参考

- 参考实现：[WeChatVideoDownloader](https://github.com/harrysun2006/WeChatVideoDownloader)（上游 lecepin/WeChatVideoDownloader，v2.x 起支持加密视频）
- 密钥流算法的黄金样本来源：[`electron/decrypt.js`](https://github.com/harrysun2006/WeChatVideoDownloader/blob/master/electron/decrypt.js)
- [项目介绍讨论](https://github.com/amyteq/at_wxclip/discussions/2)

## 说明

仅用于下载本人 WeChat 客户端中已可正常播放的内容，供个人使用。不做付费/受限内容的 DRM 破解，不做他人账号的批量抓取，不再分发抓取到的媒体文件。

## 许可证

[MIT](https://github.com/amyteq/at_wxclip/blob/main/LICENSE)
