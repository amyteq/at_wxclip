# 发布 wx-dlh 到 PyPI

首版计划发布 **1.0.0**。先在 TestPyPI 试发和试装，确认无误后再发布到 PyPI。机主在 [#35](https://github.com/amyteq/at_wxclip/issues/35) 另行确认后，才操作账号、发布者、仓库设置、工作流、标签和 Release。合并[发布准备](https://github.com/amyteq/at_wxclip/issues/124)本身不会上传包。

## 现状（2027-01-01，墨尔本）

- 仓库已公开，Actions 已启用，但 `allowed_actions=local_only` 连 `actions/checkout` 都会拦截。环境、标签和 Release 各为 0。本版还没有在 GitHub 运行过这套发布检查，须先按下文放行动作。
- 当日各查了一次 [PyPI JSON](https://pypi.org/pypi/wx-dlh/json) 和 [TestPyPI JSON](https://test.pypi.org/pypi/wx-dlh/json)，均返回 HTTP 404，只说明当时未看到公开项目。两站的账号、项目和名称相互独立。每站都把 `wx-dlh`、`wx_dlh` 和 `wx.dlh` 视为同名。[Pending publisher 不占名](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)。如果发现他人占用名称，停止配置、上传和试装，先核对归属。
- [GitHub Sponsors 配置](../.github/FUNDING.yml)自 2026-12-31 起指向 `amyteq`。组织的 Sponsors 资料尚未开通，赞助按钮暂时无效。

**历史记录。** 2026-10-12，`uv build` 生成的 wheel 和 sdist 都通过了 `twine check`。当时的 wheel 在全新 Python 3.11 和 3.12 环境里能显示版本，`wx-dlh proxy --dry-run` 能生成 CA 并读取注入脚本。当天的 [#24 评审](https://github.com/amyteq/at_wxclip/pull/24#discussion_r4244264446)确定先公开源码、再发 PyPI，保留 MIT 许可证和个人使用边界，把 mitmproxy 作为默认依赖。2026-10-22 的[公开准备](public-release.md)只处理源码展示及外部互动和自动化限制。1.0.0 的检查结果须按本次候选提交重新记录。

## 已经配好的

| [pyproject.toml](../pyproject.toml) 中的配置 | 核对要点 |
|---|---|
| `name`、`[project.scripts]` | 发行名和命令都是 `wx-dlh`，Python 导入名为 `wx_dlh` |
| `dynamic = ["version"]`、`[tool.hatch.version]` | 包元数据、面板和命令行共用 [wx_dlh/__init__.py](../wx_dlh/__init__.py) 中的 `__version__` |
| `[tool.hatch.build.targets.wheel.force-include]` | 四个网页资源随包安装在 `wx_dlh/_web/`，详见第 1 节 |
| `[tool.hatch.build.targets.sdist]` | 显式清单包含 `CHANGELOG.md` 和构建、测试需要的文件。wheel 和 Docker 构建上下文不需要更新日志 |
| `dependencies`、`[project.optional-dependencies]` | 运行时只依赖 `mitmproxy>=11,<13`，开发环境加 pytest、Ruff。build 和 Twine 仅用于发布检查 |
| `license`、`license-files`、`authors` | Hatchling ≥ 1.27 按 PEP 639 写入 MIT 和 `LICENSE`，PyPI 会显示 Harry Sun 和配置中的作者邮箱 |
| `readme`、`keywords` | PyPI 的长描述取自[中文 README](../README.md)，随版本固定。仓库文件用 `https://github.com/amyteq/at_wxclip/blob/main/` 加路径，仓库内嵌图用 `https://raw.githubusercontent.com/amyteq/at_wxclip/main/` 加路径 |
| `classifiers` | 原生 Linux、Windows 和 macOS（`Operating System :: MacOS :: MacOS X`）均有验证记录。Python 版本只列 3.11、3.12 |
| `[project.urls]` | 保留 [Homepage](https://github.com/amyteq/at_wxclip) 和 [Issues](https://github.com/amyteq/at_wxclip/issues)，增加 [Funding](https://github.com/sponsors/amyteq) 和 [Changelog](https://github.com/amyteq/at_wxclip/blob/main/CHANGELOG.md) |

wheel 不含 `scripts/`。证书安装可用包内的 `wx-dlh ca --install`。需要 Linux 启动脚本和配套组件时，按 [Linux 指南](install/linux.md)从仓库安装。

## 每次发版

### 1. 本地构建并自检

下文以首版 `1.0.0` 为例。以后每版（包括失败后换新版本）先更新[日志](../CHANGELOG.md)和唯一版本源 [`__version__`](../wx_dlh/__init__.py)，合入 `main`。工作流只接受三段十进制数字，如 `1.0.1`，不能加 `rc` 或 `.post`。把示例中的 `1.0.0` 换成本版号，包括日志标题、命令、文件名、标签、版本页地址和预期输出。

提交有变就从本节开头重验。每次自检都用干净、隔离的工作树，避免混用旧产物。重验或已有 `dist/` 时，在仓库根目录执行 `git worktree add --detach ../wx-dlh-check HEAD && cd ../wx-dlh-check`（每次用新目录名）。

- **协调员在 PR 推送前**留在拟交付提交，分离 HEAD 也可以，不切回主线。
- **机主在合并后准备发布时**确认默认分支已有 [.github/workflows/release.yml](../.github/workflows/release.yml)，依次执行 `git fetch origin main` 和 `git switch --detach origin/main`，再核对提交。

以下命令在 Bash 中分段执行。任何命令失败、出现意外文件或结果不符就停。全套测试需要本机回环端口，先确认本机同时运行的 ffmpeg 进程总数有余量，连同其他任务最多 5 个，各轮检查串行运行。

```bash
git rev-parse HEAD
git status --short --branch
```

确认没有待提交改动。试发前核对日志标题“1.0.0（待发布）”和源码中的 `__version__ = "1.0.0"`，第 4 节重验时核对实际发布日期。

使用 Python 3.11+ 和 uv。没有 `.venv` 时先运行 `make setup`。激活环境后执行完整检查，保留 pytest 的跳过原因。版本输出应为 `wx-dlh 1.0.0`。

```bash
source .venv/bin/activate
PYTEST_ADDOPTS=-ra make lint test
python -m wx_dlh --version
```

从仓库根目录新建空输出目录。只应生成以下一个源码包和一个 wheel。先在本地查看两份清单。

```bash
mkdir dist && uv build
SDIST="$PWD/dist/wx_dlh-1.0.0.tar.gz"
WHL="$PWD/dist/wx_dlh-1.0.0-py3-none-any.whl"
ls -l dist/
tar -tzf "$SDIST"
unzip -l "$WHL"
```

**发现白名单外文件、本机配置、凭据、证书、私钥、抓取记录或下载媒体，立即停止解包、安装和后续交付。** 隔离产物，只报告包类型和脱敏原因，不粘贴内容、不附包、不上传。修正来源后在干净目录重建，从头复查。

| 产物 | 逐项核对 |
|---|---|
| sdist 根目录 | `wx_dlh-1.0.0/` 下有 `Dockerfile`、`.dockerignore`、`compose.yaml`、`compose.gateway.yaml`、`compose.gateway.sound.yaml` 五个配置文件，以及 `README.md`、`CHANGELOG.md`、`LICENSE`、`pyproject.toml`、`PKG-INFO` 和构建工具附带的 `.gitignore` |
| sdist 子目录 | 对照候选提交核对 `wx_dlh/`、`tests/`、`scripts/`（含 `scripts/.dockerignore`、`Dockerfile.display`、`Dockerfile.wechat`）。另有 `tools/check-inject.mjs`、`docs/dashboard.md`、`docs/post-processing.md` |
| sdist 网页资源 | `web/` 下只有 `inject.js`、`worker-hook.js`、`dashboard.html` 和 `dashboard.js` |
| wheel | 核对 `wx_dlh/` 内的包代码、`wx_dlh/_web/` 内同名的四个资源，以及 `wx_dlh-1.0.0.dist-info/` 中的构建元数据、入口、文件记录和 `licenses/LICENSE` |

清单无误后，在本地核对两包的名称、版本、许可证、Python 要求、依赖、分类和四个项目链接。长描述应与本次中文 README 一致，检查徽章外链、安装指南和四处章节链接。Twine 对两包都应通过。

```bash
tar -xOzf "$SDIST" wx_dlh-1.0.0/PKG-INFO
unzip -p "$WHL" '*/METADATA'
uvx twine check dist/*
```

在仓库外的独立空目录解开 sdist。下面的子 shell 沿用已装项目和测试依赖的 Python，核实导入路径后运行全部测试，不从仓库补文件、不初始化 Git、不筛选用例。确保 `mktemp -d` 创建的目录在仓库外，两个子 shell 的临时文件、日志和 CA 材料都只在本机私下保管。

```bash
(
  set -e
  cd "$(mktemp -d)"
  tar -xzf "$SDIST"
  cd wx_dlh-1.0.0
  python -c 'from pathlib import Path; import wx_dlh; print(wx_dlh.__file__); assert Path(wx_dlh.__file__).resolve() == Path.cwd() / "wx_dlh/__init__.py"'
  python -m pytest -ra
)
```

另建一个仓库外的空目录和全新的 Python 3.11 环境，按绝对路径安装刚构建的 wheel。确认版本为 `wx-dlh 1.0.0`，代理的试运行能读取网页资源并输出计划。

```bash
(
  set -e
  cd "$(mktemp -d)"
  uv venv --python 3.11 .venv
  uv pip install --python .venv/bin/python "$WHL"
  .venv/bin/wx-dlh --version
  .venv/bin/wx-dlh proxy --dry-run --ca-dir ./ca
)
```

**PR 记录。** 写明最终提交、命令与退出码，分别列出仓库和解包测试的实际通过数、跳过数和每项跳过原因，再写两包清单结论、Twine、版本和独立环境试装结果。检查须退出 0 且无失败或报错。未跑、失败和跳过均不计入通过数。以下是可能出现的情况，以每次 `pytest -ra` 输出为准。

- 解包目录没有 Git，核对跟踪文件的用例会报 `needs a Git checkout`。源码包省略了 `docs/install`、`docs/redroid-m5.md`、发布工作流和部分 README 目标文件，逐项记录相应跳过。源码包清单、包信息、README 地址格式以及随包分发的链接目标仍须检查。
- 发布工作流默认不另装系统工具。缺 ffmpeg 或 ffprobe 会跳过 `test_redroid_real_ssim` 的 26 个参数用例，缺 ffmpeg 还会跳过 `test_redroid_real_bar_crop`。缺 Node 会跳过 `test_hook_script_checks_pass`、`test_capture_time_and_preload_hint_render_in_their_columns` 和 `test_redroid_dashboard_render`。
- OCR、后处理和网关命令测试用替身，容器文件检查不需要守护进程。缺 Tesseract 或 Docker 不会因此跳过这些测试。PyPA 上传动作在 Linux 上另用容器。

### 2. 一次性准备

确认本次改动已合入默认分支，第 1 节已在候选提交上通过。机主在 #35 确认后按顺序操作。

1. 在 [TestPyPI](https://test.pypi.org/) 和 [PyPI](https://pypi.org/) 分别注册账号，两站都开启双重验证（2FA）。配置前再次通过两站的项目页和上面的 JSON 地址核对名称状态。
2. 在 GitHub 仓库的 Settings → Environments 建立 `testpypi` 和 `pypi`。`testpypi` 用于手动试发，允许分支和匹配的版本标签。`pypi` 必须设置 [Required reviewers](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments#required-reviewers)，选能实际批准的维护者或团队，确认正式上传前必须人工放行。如果限制可部署的引用，正式环境允许 `v*` 标签，具体版本仍由工作流逐字核对。
3. 分别进入两站的 Your account → Publishing → Add a new pending publisher → GitHub，按下表填写。Workflow 只填文件名。首发成功后，该站的 pending publisher 转为项目的普通发布者。后续发版复核现有绑定。
4. 核对两个发布者和人工审批规则后，再按下文设置 GitHub Actions 白名单。

| 站点 | Project / Owner / Repository / Workflow / Environment |
|---|---|
| TestPyPI | `wx-dlh / amyteq / at_wxclip / release.yml / testpypi` |
| PyPI | `wx-dlh / amyteq / at_wxclip / release.yml / pypi` |

在 [Settings → Actions → General → Actions permissions](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository/managing-github-actions-settings-for-a-repository#allowing-select-actions-and-reusable-workflows-to-run) 选择允许组织内和指定外部动作的模式 `allowed_actions=selected`。关闭整类 GitHub 官方动作和 Marketplace 已验证作者的放行选项，即 `github_owned_allowed=false`、`verified_allowed=false`。将下表六个完整值填入 `patterns_allowed`，界面中用逗号分隔，不加通配符。

| 动作版本 | 精确放行值 |
|---|---|
| checkout v7.0.1 | `actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1` |
| setup-python v7.1.0 | `actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0` |
| upload-artifact v7.0.2 | `actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9` |
| download-artifact v8.0.2 | `actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333` |
| gh-action-pypi-publish v1.14.3 | `pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086` |
| [PyPA 复合动作](https://github.com/pypa/gh-action-pypi-publish/blob/7245906fb61fa33a13554f9d5fb856fe61758086/action.yml#L113-L125)找不到预装 Python 时使用的 setup-python v6.2.0 | `actions/setup-python@a309ff8b426b58ec0e2a45f0f869d46889d02405` |

原有 [ci.yml](../.github/workflows/ci.yml) 保持手动触发。上表没有放行它的 `@v4`、`@v5` 引用。[release.yml](../.github/workflows/release.yml) 只有手动运行和发布 GitHub Release 两个入口，单独推送标签不会上传。

`build` 只读仓库，在 Python 3.11 上核对版本和引用，运行 Ruff、pytest、构建和 Twine，确认只有一个 wheel 和一个 sdist，再保存为 `dist`。任何一步失败或取消，`publish` 都不会启动。`publish` 仅有 `id-token: write`，只下载本次运行的 `dist`，通过 [Trusted Publishing](https://docs.pypi.org/trusted-publishers/using-a-publisher/) 用 OIDC 上传。取回工件失败就停止，不需要保存上传凭据。

### 3. 先发 TestPyPI 并试装

在 GitHub → Actions → release → Run workflow 选择已检查的 `main`，确认仍指向第 1 节的提交。`target` 保持默认的 `testpypi`。手动试发也接受与源码版本匹配的标签。核对运行的提交、`testpypi` 环境及上传地址 `https://test.pypi.org/legacy/`。

成功后先核对 [TestPyPI 的 1.0.0 页面](https://test.pypi.org/project/wx-dlh/1.0.0/)、项目归属、两个文件和页面链接。两站试装都用 uv 准备 Python 3.11 和 pip。确认环境未配置其他包源。第一条安装命令只从 TestPyPI 取 wx-dlh 的 wheel，第二条只从正式 PyPI 安装本版声明的运行时依赖。不要混用索引。

```bash
(
  set -e
  cd "$(mktemp -d)"
  uv venv --seed --python 3.11 .venv
  .venv/bin/python -m pip --isolated install --no-cache-dir --no-deps --only-binary=:all: --index-url https://test.pypi.org/simple/ "wx-dlh==1.0.0"
  .venv/bin/python -m pip --isolated install --index-url https://pypi.org/simple/ "mitmproxy>=11,<13"
  .venv/bin/python -m pip check
  .venv/bin/wx-dlh --version
)
```

确认输出 `wx-dlh 1.0.0`。试发、试装、页面或链接检查失败时，先按下表处理。再次核实 PyPI 上的项目归属，首发时确认名称仍可用。TestPyPI 成功不会为 PyPI 保留名称。

#### 试发或正式发布失败时

先停下来，查看目标站的 wx-dlh 项目页。对照本版的文件列表和这次运行的 `publish` 作业日志，确认站点收下了哪些文件。若 `publish` 未启动，本次就没有上传文件。

| 目标站收到的文件 | 下一步 |
|---|---|
| 一个也没收到，提交不用改 | 版本号仍可用。修正发布者或环境设置、解决审批问题，或等服务恢复。在原运行中选 **Re-run failed jobs**。也可重新触发，保持提交、分支或标签、目标站不变。 |
| 一个也没收到，但检查、测试或构建失败，需要改提交 | 从 `main` 试发时，合入修复后按第 1 节重验，用原版本号再试发。正式发布时，标签 `v1.0.0` 已指向旧提交。保留原标签，修复后换新版本。 |
| 只收到一个文件，内容正确 | 在原运行中选 **Re-run failed jobs**，只重跑 `publish`，用原运行保存的两个包。站点允许重传逐字节相同的文件，拒绝同名但内容不同的文件。不要选 **Re-run all jobs** 或新开运行，两者都会重新构建。若重传仍被拒绝、取不回原包或无法重跑，换新版本。 |
| 两个文件都已收到，内容正确，只是网络中断或索引还没更新，导致试装失败 | 不换版本，也不 yank。等网络或索引恢复后，重新核对页面和试装。 |
| 已收到文件，内容要改（包括试装或检查页面、链接时发现的错误） | 修复后换新版本。即使删除原文件，该站也不再接受这个文件名。 |

重试时按环境要求重新审批。成功后继续核对页面和试装。

换新版本时，若本版在 PyPI 上不完整或有误，先 [yank](https://docs.pypi.org/project-management/yanking/) 该版本。固定该版本的用户仍可能装到它。然后从第 1 节重新开始。两站分别记录版本。即使 PyPI 还没用过 `1.0.0`，只要 TestPyPI 已收下该版文件，修正内容后就要用新版本试发。试发通过后，PyPI 也发布这个新版本。

### 4. 正式发布到 PyPI

试装通过后，机主在正式发版当天将[更新日志](../CHANGELOG.md)中的“待发布”换成实际日期，把日期变更合入主线。按第 1 节检出主线最新提交并**重跑完整自检**。检查合并的差异，如果还有其他代码或配置变更，先停下重新核对试发范围。确认 `HEAD` 与最终核验的提交一致，目标标签尚不存在，再打标签并推送。

```bash
git rev-parse HEAD
git tag -a v1.0.0 -m "wx-dlh 1.0.0" HEAD
git push origin refs/tags/v1.0.0
```

以下入口只选一个，避免同一版本触发两次上传。

- **发布 GitHub Release（推荐）。** 核对远端标签指向的提交，发布同一标签的 Release。可执行 `gh release create v1.0.0 --verify-tag --generate-notes`。工作流要求事件标签为 `v1.0.0`，完整引用为 `refs/tags/v1.0.0`。
- **手动发布。** 执行 `gh workflow run release.yml --ref v1.0.0 -f target=pypi`。必须从匹配的标签运行，`main` 和同名分支都不能正式上传。选这条路径后不要再发布同版本的 GitHub Release。

在 Actions 中核对本次 `release` 运行的提交、标签、构建检查、两个包、`pypi` 环境和上传地址 `https://upload.pypi.org/legacy/`，由指定评审者人工放行。成功后核对 [PyPI 的 1.0.0 页面](https://pypi.org/project/wx-dlh/1.0.0/)、项目归属、版本、长描述、链接和两个包，再从正式站干净试装。发布、核对或试装失败时，按第 3 节的[失败处理表](#试发或正式发布失败时)操作。

```bash
(
  set -e
  cd "$(mktemp -d)"
  uv venv --seed --python 3.11 .venv
  .venv/bin/python -m pip --isolated install --no-cache-dir --index-url https://pypi.org/simple/ "wx-dlh==1.0.0"
  .venv/bin/python -m pip check
  .venv/bin/wx-dlh --version
)
```

### 5. 正式发布并验证安装后，另行切换安装来源

只有正式站试装成功且版本输出为 `wx-dlh 1.0.0` 后，才另开改动把归档安装切换为 `uv tool install wx-dlh`。在仓库根目录运行 `git grep -n 'archive/refs/heads/main.zip'`，排除本指南里的搜索命令，逐项复查动态拼接、提示和测试。#128 合并后的基线命中以下十个文件，最后一行另列两处没有完整地址的检查点。

| 用途 | 发布后复查的文件 |
|---|---|
| 中英文快速开始 | [README.md](../README.md)、[i18n/README.en.md](../i18n/README.en.md) |
| macOS 安装 | [docs/install/macos.md](install/macos.md)、[docs/install/macos.en.md](install/macos.en.md) |
| Windows 安装 | [docs/install/windows.md](install/windows.md)、[docs/install/windows.en.md](install/windows.en.md) |
| 安装参数、确认文案和向导打印的命令 | [scripts/install.sh](../scripts/install.sh)、[scripts/install.ps1](../scripts/install.ps1)、[wx_dlh/setup.py](../wx_dlh/setup.py) |
| 归档夹具和命令断言 | [tests/test_setup.py](../tests/test_setup.py) |
| 另两处同步核对 | [scripts/README.md](../scripts/README.md) 的归档说明和 [tests/test_install_guides.py](../tests/test_install_guides.py) 的 `--python 3.12` 命令断言 |
