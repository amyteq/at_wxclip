# docs

## 使用

| 文件 | 内容 |
|---|---|
| [install/](install/) | 每个方案一份安装指南，中英文各一份：[macOS](install/macos.md)、[Windows](install/windows.md)、[Linux](install/linux.md)、[代理在 Docker](install/docker.md)、[代理和微信都在 Docker](install/docker-wechat.md)、[Redroid](install/redroid.md)。怎么选见 [README](../README.md#选择方案) |
| [usage.md](usage.md) | 命令行用法：证书、抓取、下载、续传、出站代理，从 wxclip 升级 |
| [dashboard.md](dashboard.md) | 浏览器面板：挑选下载、手动运行流水线、受阻时怎么恢复 |
| [post-processing.md](post-processing.md) | 截屏、文字提取、语音转写、总结、可配置的流水线，归档到 Obsidian 和 DS8T |
| [how-it-works.md](how-it-works.md) | 抓取和解密的流程图、容易搞错的地方、技术栈 |

## 参考和维护

| 文件 | 内容 |
|---|---|
| [project-background.md](project-background.md) | 产品目标、原理、技术栈选择的来源（讨论原文） |
| [development-plan.md](development-plan.md) | 里程碑、任务拆分、scope 评估与 specs 建议 |
| [directory-guide.md](directory-guide.md) | 各目录职责与「什么不进 Git」 |
| [M0-runbook.md](M0-runbook.md) | M0 spike 的实操步骤：CA 信任、代理设置、看什么日志、怎么判定 |
| [cross-platform-verification.md](cross-platform-verification.md) | Windows / macOS 上线前要验的四道关、判定标准与结论登记表（[issue #11](https://github.com/amyteq/at_wxclip/issues/11)） |
| [redroid-manual-test.md](redroid-manual-test.md) | 在 redroid 上手动复查 Android 13 平板版微信的步骤，已有实测记录见 [#30](https://github.com/amyteq/at_wxclip/issues/30) |
| [redroid-m5.md](redroid-m5.md) | 在 M5 Mac 的全新 Lima 虚拟机里重建 Redroid 平板，核对镜像、显示和撤销步骤（[#82](https://github.com/amyteq/at_wxclip/issues/82)） |
| [docker.md](docker.md) | 用 Docker 跑代理、面板和 capture：能省什么、省不掉什么，各系统的宿主机步骤，配置与验证范围 |
| [public-release.md](public-release.md) | 公开源码前检查 Git 历史、仓库互动入口和自动化设置 |
| [pypi-publishing.md](pypi-publishing.md) | 把 wx-dlh 发布成 pip 包：现状和已配好的内容，每次发版的自检、一次性准备、试发、正式发布，以及发布后切换安装来源 |
| [test/](test/README.md) | [#16](https://github.com/amyteq/at_wxclip/issues/16) 引入的两个开发流程 skill 的离线验证记录。两者已在 [PR #34](https://github.com/amyteq/at_wxclip/pull/34) 中退役。自动化测试在 [tests/](../tests/) |

规格说明（需求/设计）如果需要，按 `specs/<主题>.md` 增补，不要提前铺目录。
