# 用 Docker 运行 wx-dlh

本文前半部分使用默认的 `compose.yaml`，微信在宿主机上运行。要试验容器里的 Linux 微信，请直接看[单机网关试验](#单机网关试验)，不要执行下文的宿主机信任和代理设置。

把 Python 环境、mitmproxy、代理（`wx-dlh proxy`）、一次性抓取（`wx-dlh capture`）和面板（`wx-dlh serve`）都放进容器。镜像基于 `python:3.12.12-slim-trixie`（Debian 13），文件是仓库根目录的 `Dockerfile`、`compose.yaml`、`.dockerignore` 和 `scripts/docker-entrypoint.sh`。

## 能省什么，省不掉什么

先说结论：**容器省掉的是宿主机上的 Python 环境和各系统的启动方式，省不掉 CA 信任和 WeChat 的代理设置。** 原因是「信不信这张证书」「走不走代理」都是宿主机上 WeChat 进程自己做的决定，读的是宿主机的信任库和 WeChat 自己的设置，容器碰不到它们。

| 事项 | 原生安装 | Docker |
|------|---------|--------|
| Python 3.11+ / uv / micromamba、mitmproxy 依赖 | 要装 | 在镜像里 |
| 起代理、面板、capture | 各系统各自的 shell | `docker compose up -d` |
| Windows：代理跑在 WSL 里时的 NAT / mirrored 网络 | 要处理 | 不用：Docker Desktop 把端口直接发布到 Windows 的 `127.0.0.1` |
| CA 证书信任 | 要做 | **仍然要做**，在宿主机上，每台机器一次 |
| WeChat 指向代理 | 要做 | **仍然要做** |
| Linux：webview 的 SPKI shim（`run-wechat-proxied.sh --persist`） | 要做 | **仍然要做** |

容器做到的是让这两步只做一次：CA 由容器生成，但存在宿主机的 `~/.config/wx-dlh/ca`（和原生安装同一个目录），重建、升级镜像都不会换 CA，信任过一次就一直有效。

## 准备

- macOS / Windows：[Docker Desktop](https://docs.docker.com/desktop/)。Windows 用 WSL 2 后端，`docker compose` 在 PowerShell 或 WSL 里跑都行。
- Linux：[Docker Engine](https://docs.docker.com/engine/install/) + [Compose 插件](https://docs.docker.com/compose/install/linux/)。
- Compose v2（`docker compose`，不是旧的 `docker-compose`）。不需要 BuildKit / buildx：`Dockerfile` 用的都是旧构建器也认的语法，Podman 也能构建。

## 快速开始

```bash
# Linux 上先把要挂载的目录建好，不然 Docker 会以 root 身份创建它们（容器会接管最内层那个，但父目录留成 root 的）
mkdir -p ~/.config/wx-dlh/ca captures downloads processed

docker compose up -d --build        # 代理 127.0.0.1:8899，面板 http://127.0.0.1:8080
docker compose logs proxy           # 看到 "wx-dlh proxy listening on http://0.0.0.0:8899" 即可
```

第一次启动时容器生成 CA，宿主机上就有了 `~/.config/wx-dlh/ca/mitmproxy-ca-cert.pem`。接下来在宿主机上做两步。

### 1. 信任 CA（每台机器一次）

```bash
scripts/trust-ca.sh                 # 默认就读 ~/.config/wx-dlh/ca/mitmproxy-ca-cert.pem
```

**这一步在宿主机上做，脚本要宿主机有 openssl**：证书先用它解析过才会进信任库，查库、删库也按它算出来的指纹，没有就直接报错退出。宿主机上本来就装了 wx-dlh 的话，`wx-dlh ca --install` 是同一件事、同样的参数，不需要 openssl。

- macOS：装进登录钥匙串（会弹密码框）。
- Windows：在 Git Bash 或 WSL 里跑，装进 `CurrentUser\Root`（会弹确认框）。不想装 Git Bash 的话，PowerShell 里 `certutil -user -addstore Root "$env:USERPROFILE\.config\wx-dlh\ca\mitmproxy-ca-cert.pem"` 是同一件事。注意 `~` 是各自环境的家目录：在 PowerShell 里起的 `docker compose`，CA 在 `C:\Users\<你>\.config\wx-dlh\ca`，这时在 WSL 里跑脚本要加 `--cert /mnt/c/Users/<你>/.config/wx-dlh/ca/mitmproxy-ca-cert.pem`；在同一个环境里跑就不用。
- Linux：装进 Flatpak 沙箱的 NSS 库。但 webview 根本不看信任库（见 `docs/M0-runbook.md`），所以还要 `scripts/run-wechat-proxied.sh --persist`：它把这张 CA 的公钥指纹交给 webview，并让 webview 也走代理。代理在容器里也一样，脚本只看 `127.0.0.1:8899` 有没有人在听。

macOS 和 Windows 的[原生安装验证](https://github.com/amyteq/at_wxclip/issues/11)与[容器代理测试](#验证过什么)分开记录。

### 2. 让 WeChat 走代理

- **Linux**　WeChat 设置 → 通用设置 → 网络代理 → HTTP，`127.0.0.1`，端口 `8899`。Linux 上再加上一步的 `run-wechat-proxied.sh --persist`。
- **macOS 和 Windows**　微信内的代理入口见验证手册的 [macOS](cross-platform-verification.md#macos) 和 [Windows](cross-platform-verification.md#windows) 小节。

### 3. 播放、下载

在 WeChat 里打开视频号播放，`docker compose logs -f proxy` 能看到 `injected hook script` 和带 `decode_key` 的 `[invoke]` 行；打开 http://127.0.0.1:8080 点下载，文件落在仓库下的 `downloads/`。

```bash
docker compose down                 # 用完就停；WeChat 里的代理设置记得一起关
```

## 一次性抓取（capture）

和原生的 `wx-dlh capture` 一样：起代理、抓到就下载、然后退出。它要占用代理端口，所以先停掉常驻的那两个：

```bash
docker compose stop
docker compose run --rm --service-ports capture --count 1
docker compose run --rm --service-ports capture --count 3 --max-size 200m --wait 120
```

## 其他命令

`cli` 服务挂的是同一组目录，后面接任意子命令：

```bash
docker compose run --rm cli download --list
docker compose run --rm cli download --from-capture --index 2
docker compose run --rm cli --help
```

截屏、转写这些后处理要 ffmpeg 和 tesseract，镜像默认不带（多几百 MB）。需要的话用 `WX_DLH_MEDIA_TOOLS=1 docker compose build` 重建。

## 配置

都是可选的，写在 shell 环境里或 `compose.yaml` 旁边的 `.env` 里（`.env` 不进 Git）。

| 变量 | 默认 | 作用 |
|------|------|------|
| `WX_DLH_CA_HOST_DIR` | `~/.config/wx-dlh/ca` | 宿主机上的 CA 目录。和原生安装同一个，已经信任过的 CA 直接接着用 |
| `WX_DLH_BIND` | `127.0.0.1` | 端口发布在宿主机哪个地址上。`0.0.0.0` 会把一个不带认证的代理和面板暴露给整个局域网 |
| `WX_DLH_PROXY_PORT` | `8899` | 代理端口，宿主机和容器里用同一个号，面板上显示的地址因此就是 WeChat 该填的地址 |
| `WX_DLH_SERVER_PORT` | `8080` | 面板端口，同上 |
| `WX_DLH_UID` / `WX_DLH_GID` | 挂载目录的属主 | 容器写文件用的身份，见下 |
| `WX_DLH_OUTBOUND_PROXY` | 空 | 容器的出站 HTTP 代理。未设置或为空时，媒体下载默认直连 CDN |
| `WX_DLH_MEDIA_TOOLS` | `0` | `1`：构建时装上 ffmpeg 和 tesseract |

容器日志里打印的是容器内路径，对照关系：

| 容器内 | 宿主机 |
|--------|--------|
| `/data/ca` | `WX_DLH_CA_HOST_DIR`（默认 `~/.config/wx-dlh/ca`） |
| `/data/captures` | `./captures` |
| `/data/downloads` | `./downloads` |
| `/data/processed` | `./processed` |

所以 `docker compose run --rm cli ca` 打印的信任提示（`/data/ca/...`、容器里的信任库）不用照做，以上面的宿主机路径和 `scripts/trust-ca.sh`（要宿主机有 openssl，见「信任 CA」那一节）为准。

### 文件属主

容器不以 root 写宿主机的目录。运行身份由 `WX_DLH_UID` / `WX_DLH_GID` 指定；不设的话入口脚本取第一个不属于 root 的挂载目录的属主（通常就是你），再没有就是 1000。设了 `WX_DLH_UID` 就以它为准，挂载目录现在属于谁都不影响。Docker 刚替你建出来、属于 root 的目录会交给这个用户。macOS / Windows 的 Docker Desktop 本来就会映射属主，这一步基本是空操作。

## 已经在用原生安装 / 从 wxclip 升级

- 已经有 `~/.config/wx-dlh/ca`：什么都不用做，容器用的就是这张已经信任过的 CA；Linux 上 flatpak override 里固定的 SPKI 也还对得上。
- 只有 `~/.config/wxclip/ca`（改名前的 CA，还没跑过新版本）：**先在宿主机上跑一次 `wx-dlh ca`**（会把它原样搬到新目录），或者手动 `mv ~/.config/wxclip/ca ~/.config/wx-dlh/ca`，再 `docker compose up`。容器只看得到挂进来的那一个目录，搬迁的逻辑在容器里跑不了；直接起容器会在新目录里生成一张全新的 CA，之前的信任和 SPKI 就都对不上了。
- 想让容器用别的 CA：`WX_DLH_CA_HOST_DIR=/path/to/ca docker compose up -d`。

## 安全

- 端口默认只发布在 `127.0.0.1`。代理和面板都没有认证，别轻易改成 `0.0.0.0`。
- CA 私钥（`mitmproxy-ca.pem`）留在宿主机的 CA 目录里，不进镜像、不进 Git。拿到它的人能对这台机器上信任它的程序做中间人。构建上下文是白名单，而且放行到文件一级：`wx_dlh/` 下只有 `*.py` 进得去（这个包是纯 Python，没有数据文件），所以就算有人把 CA 目录、抓取记录、flow 存档或下载的视频放在包目录底下（`WX_DLH_CAPTURE_DIR=wx_dlh/captures` 之类，Git 也看不见它们），构建器一样拿不到。`.env`、`*.pem`、`*.key`、`*.cer`、`*.p12` 这几条还排在所有白名单之后（Docker 按最后一条匹配的规则算）再兜一层，防的是以后有人加一条更宽的白名单。
- **媒体下载默认直连 CDN。** 进程环境里的 `WX_DLH_OUTBOUND_PROXY` 未设置或为空时，`cli download`、`capture` 和面板下载都忽略系统代理和通用代理环境变量。WeChat 使用的抓取代理负责获取 URL 和 `decode_key`，请勿把它设为出站代理。
- **需要出站代理时**，在宿主机的 shell 环境或 `compose.yaml` 旁的 `.env` 里设 `WX_DLH_OUTBOUND_PROXY=http://proxy.example:3128`，把示例地址换成容器能访问的 HTTP 代理。Compose 会把它传给各服务，HTTP 和 HTTPS 下载都使用这个代理。原生安装则需要直接传入进程环境。
- 入口脚本会清除 Docker 客户端注入的 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 及其小写形式。若 `WX_DLH_OUTBOUND_PROXY` 非空，入口脚本会把这六个变量都设为指定的地址。两种情况下都保留容器已有的 `NO_PROXY` 和 `no_proxy`，匹配的目标仍直连。
- 镜像只在本地构建（`wx-dlh:local`），不推送到任何仓库。
- 代理和原生版本一样会把 flow 存档写进 `captures/flows-*.mitm`；常驻运行时它会一直增长，不需要就在 `compose.yaml` 的 `proxy` 命令里加 `--no-save-flows`。`compose.yaml` 故意没有设 `restart:`：一个中间人代理在开机后悄悄自己起来，不该是默认行为。

## 验证过什么

在 Linux（amd64，Docker 29.7 + Compose v5.5）上：

- `docker compose build`（旧构建器，没有 BuildKit）通过，镜像 235 MB，里面是 Python 3.12.12、mitmproxy 12.2.3。
- curl 通过容器里的代理访问真实的 `https://channels.weixin.qq.com/`：信任容器生成的 CA 后 TLS 正常，hook 脚本被注入，原始页面存进了宿主机的 `captures/pages/`。
- 模拟一次 hook 回传（带 `decode_key` 的 capture 事件），面板列出这条，点下载后容器直连下载、解密前 128 KiB，结果和明文逐字节一致，文件属主是宿主机用户。
- `capture` 服务：抓到一条就下载、解密并以 0 退出；`cli download --list` 能读到同一批记录。
- `docker compose stop` 不到 1 秒，代理正常收尾（打印统计、写完日志）。
- 入口脚本：挂载目录属于其他 uid 时以那个 uid 运行，并接管 Docker 新建的 root 目录。
- 当时验证代理变量时，下载器还沿用 `urllib` 的默认代理设置。Docker 客户端配置了 `proxies` 后，`wx-dlh download` 会走容器里注入的 `HTTP_PROXY` / `http_proxy`。入口脚本清掉这些变量后下载直连，设置 `WX_DLH_OUTBOUND_PROXY` 后走指定的代理。现在下载器本身也默认直连。
- 构建上下文：在 `wx_dlh/` 下放 `ca/mitmproxy-ca.pem`、`.env.local`、`captures/events.jsonl`、`captures/flows-*.mitm`、`captures/pages/*.html`、`downloads/*.mp4`、`temp/`、`__pycache__/`、`_web/inject.js` 再构建，build 阶段的 `/src` 里只剩包的 `.py` 模块和白名单里的那几个文件，镜像照常构建、`import wx_dlh` 和三个 web 资源都正常（白名单收窄到 `wx_dlh/*.py` 之前，除了 `.pem` / `.env` 那两类，其余全都进去了）。`tests/test_docker.py` 里按同一套规则算出来的结果和真实构建逐个文件一致。

没有验证的：

- Linux 上尚未用宿主机的真实微信客户端通过容器代理播放视频。上面的测试用的是 curl 和模拟回传。
- ARM Linux 上的构建仍未验证。上述 Linux（amd64）环境没有 QEMU，未能构建 arm64 镜像。已确认所有依赖都有 `manylinux aarch64` 的 cp312 wheel，构建不需要编译器。

### 宿主机微信连接 Docker 代理（macOS 和 Windows）

2026-12-28（UTC），**macOS 和 Windows 在下列配置下各通过了一轮测试。** 1.0.0 在这两个平台上均不声明支持这种用法。详见 [macOS 实测记录](https://github.com/amyteq/at_wxclip/issues/53#issuecomment-8142270741)和 [Windows 实测记录](https://github.com/amyteq/at_wxclip/issues/53#issuecomment-8151359827)。

#### macOS（arm64）

- **环境**　宿主机运行 macOS 26.4.1（arm64）和微信 4.2.1（270627）。wx-dlh 1.0.0（[`d596cf6`](https://github.com/amyteq/at_wxclip/commit/d596cf6bbec97d5637eaa0075cb50cf71fcb78d9)）的镜像在这台 Mac 上构建成功。代理和面板在 Docker Desktop 4.103.0（Engine 29.10.2，Compose 5.8.1）的容器中运行。
- **路由与信任**　机主在微信登录窗口点击设置齿轮，手动将应用内 HTTP 代理设为 `127.0.0.1:8899`，未用系统代理。视频号请求到达容器代理。安装证书前，微信拒绝 TLS 握手，视频号打不开。机主只在登录钥匙串中安装并信任本轮容器专用 CA 的公有证书，重启微信后视频号恢复正常。
- **注入与抓取**　代理收到 6 次探针回传，按 liteapp 判据确认注入成功。抓到 3 条记录，每条都有对应视频的链接和字符串形式的 `decode_key`。微信可能预加载未点开的视频，不能据此判断机主点播了几条。
- **下载与播放**　协调人负责启停容器、核对抓取记录和下载结果。3 条都通过面板下载成功，文件大小与各自的记录一致。`ffprobe` 确认 3 个文件的视频编码均为 `h264`，音频编码均为 `aac`。完整解码无错误。机主确认微信内播放正常，下载的文件在本地播放时画面和声音也正常。
- **收尾**　机主关闭应用内代理，重启微信后恢复直连。测试证书、容器和网络已移除，两个端口已释放，测试目录已清理。按机主决定保留 Docker Desktop。
- **验证范围**　本轮未测断点续传和链接过期后的处理。结果仅限上述配置，不能推及 Intel Mac、其他架构或其他版本。

#### Windows（x64）

- **环境**　宿主机为 x64 实体机，运行 Windows 11 Pro 10.0.26100.9711 和微信 4.2.1.57。安装 Docker Desktop 时启用了 WSL 功能，机主重启了一次系统。wx-dlh 1.0.0（[`aced253`](https://github.com/amyteq/at_wxclip/commit/aced2537802d3a9f474ea398af4315f35fda5087)）的镜像在这台电脑上构建成功。代理和面板在 Docker Desktop 4.103.0（WSL 2 后端，Engine 29.10.2，Compose 5.8.1）的容器中运行。
- **路由与信任**　机主在微信登录窗口点击设置齿轮，手动将应用内 HTTP 代理设为 `127.0.0.1:8899`，未用系统代理。视频号请求到达容器代理。协调人只在 `LocalMachine\Root` 中安装了本轮容器专用 CA 的公有证书。未出现 TLS 握手失败，代理收到解密脚本的 200 响应并完成改写。
- **注入与抓取**　代理收到 6 次探针回传，按 liteapp 判据确认注入成功。解密脚本回传 2 条抓取记录，每条都有对应视频的链接和字符串形式的 `decode_key`。
- **下载与播放**　协调人负责启停容器、核对抓取记录和下载结果。2 条都通过面板下载成功，文件大小与各自的记录一致。`ffprobe` 确认 2 个文件的视频编码均为 `h264`，音频编码均为 `aac`。完整解码无错误。机主确认微信内播放正常，下载的文件在本地播放时画面和声音也正常。
- **收尾**　关闭应用内代理后，微信不再连接代理端口。测试证书已删除，`LocalMachine\Root` 和 `CurrentUser\Root` 均无残留。容器、网络、镜像和测试目录已删除，两个端口已释放。按机主决定保留 Docker Desktop。
- **验证范围**　未测安装证书前的 TLS 握手，也未验证仅使用本指南默认的 `CurrentUser\Root` 能否通过。Docker Desktop 使用 WSL 2 后端，未测在 WSL 中运行 Compose 启动容器。本轮未测断点续传和链接过期后的处理。结果仅限上述 x64 配置，不能推及 ARM 版 Windows 或其他版本的 Windows、微信和 Docker。

## 单机网关试验

在一台 Linux amd64 机器上用独立项目运行原版微信、显示、代理和面板，默认无声。2026-12-28（UTC），协调人在 `d74290d` 上完成了 [#75 两种模式的未登录检查](https://github.com/amyteq/at_wxclip/pull/76#issuecomment-8138130764)。同日，机主在合并后的 `5ef1340` 上用声音模式完成了 [#26 正式复测](https://github.com/amyteq/at_wxclip/issues/26#issuecomment-8144857789)，登录、播放和网关抓取均成功。

**再次核对时，任何一步失败、缺证据或无法判断，立即[停机](#停止并保留状态)。** 只记录候选提交、阶段和脱敏原因，后续项标为待验。不要换客户端、借用缓存、另加钩子或转发界面。提交变化后重查受影响的项目。上面的 Docker 探针和 [M0 的 Flatpak 结果](M0-runbook.md)不能替代网关核对。

### 既往试跑的范围

#### 临时配置（#26）

2026-12-27 至 28（UTC），协调人在单台 Linux amd64 上使用候选 [`18eed27`](https://github.com/amyteq/at_wxclip/commit/18eed2776c98e4e0045b8023fcf474f59b4d1d22) 和本机临时配置，结果仅适用于那次试跑。

- [未登录对照](https://github.com/amyteq/at_wxclip/issues/26#issuecomment-8132410468)及[续试](https://github.com/amyteq/at_wxclip/issues/26#issuecomment-8135348120)以点击齿轮后能否切到设置页为准。旧指南、只关闭服务端 MIT-SHM、只隔离 IPC、改用 `QT_XCB_NO_MITSHM` 都打不开。容器外开启共享内存、显示容器用 Xvfb 或 Xephyr（两次）、仓库 Compose 加临时覆盖都能打开。
- 当时先单独起显示容器，客户端按容器名加入它的 IPC。显示端无网络、已去掉全部能力，客户端无特权、无新增能力，不用宿主 IPC，只见 `X90`，看不到桌面授权。Docker 拒绝加入别的 IPC 时另设客户端共享内存大小。单独重建显示容器会导致加入 IPC 失败。窗口能移动，关闭窗口会结束显示容器。
- [机主配合试跑](https://github.com/amyteq/at_wxclip/issues/26#issuecomment-8135348120)时，设置页在原窗口，有返回箭头和“保存”。保存后直连为零，重启仍保留设置。扫码前仅见代理上的普通 HTTP，登录后才有多次成功的 HTTPS 响应。登录、播放、抓取成功，起初无声，接私有通道后有声。[补测](https://github.com/amyteq/at_wxclip/issues/26#issuecomment-8135406681)中面板和命令行下载、解密成功。
- 其他机器、无 X 显示的纯 Wayland 会话、长时间运行、断点续传、大文件和链接过期均未测。

#### 隐藏显示上的未登录检查（#75）

2026-12-28（UTC），协调人在 [PR #76 的 `d74290d`](https://github.com/amyteq/at_wxclip/commit/d74290dc71117b55ed27eb3b675640701ad159e3) 上用真实 Docker 分别构建并启动默认无声和可选声音模式，[两轮均通过 #75 的 AC6](https://github.com/amyteq/at_wxclip/pull/76#issuecomment-8138130764)。[合并记录](https://github.com/amyteq/at_wxclip/pull/76#issuecomment-8138211025)确认合入的文件树相同。

两轮都在本机隐藏显示上点击登录窗口的齿轮，原窗口出现返回箭头和“保存”（英文界面为“Save”）。显示与客户端共享 IPC，与宿主隔离。网络、挂载、权限、端口和桌面授权隔离均符合要求。声音模式下只有虚拟输出 `auto_null` 和监听源 `auto_null.monitor`，没有麦克风。每轮检查后都停机，未扫码、登录、播放或实际听音。

#### 声音模式下的正式复测（#26）

2026-12-28（UTC），[机主正式复测](https://github.com/amyteq/at_wxclip/issues/26#issuecomment-8144857789)用的是 [`5ef1340`](https://github.com/amyteq/at_wxclip/commit/5ef1340293e6cd0d05a6e065736a3a41a2e73375)、微信 4.1.13.29 和 `scripts/gateway.sh --sound`，没有临时配置。声音单向送往机主选定的输出。机主亲自启动、设置代理、扫码、播放和停止，协调人只读核对条数、域名和状态。

- **启动与登录**　四个服务都在运行，重启 0 次。代理和面板只发布到回环，显示服务没有网络，微信容器只见嵌套显示。扫码前微信只连接代理，直连为零。首次手机确认后提示“网络错误，请稍后再试”，原因未明，当时代理无报错，也没有握手失败。第二次登录成功。
- **通信**　登录后，视频号等多个域名经代理返回成功的 HTTPS 响应。登录和播放期间持续观察连接约 50 分钟，直连始终为零。3 个域名各有 1 次握手失败，之后均有成功响应。
- **播放与抓取**　机主确认画面和声音正常。代理返回改写后的解密脚本 6 次，收到 7 次探针回传。6 次抓取事件均有链接和字符串形式的密钥，条数不能用来推算点播数。
- **停机**　没有残留容器、网络、端口或桌面授权副本，按设计保留了 5 个数据卷。
- **范围**　只测了一台 Linux amd64 机器上的一种桌面。机主未单独确认音画同步，未测其他机器、桌面或长时间播放。约 50 分钟是观察连接的时长。下载和解密已在临时配置下补测通过，相关代码此后未变，正式复测未重测这两项。

### 服务与隔离

| 服务 | 本机上的数据流 |
|------|----------------|
| `proxy` | 根目录镜像运行 `wx-dlh proxy`，只在专用网桥的固定私有地址监听，宿主机仅发布到 `127.0.0.1:8899`。保留默认 mmtls 排除规则。只写必要的流量和事件日志到 `records`，关闭完整流归档、页面存档和响应片段。 |
| `dashboard` | 同一镜像运行 `wx-dlh serve`，在自己的私有地址监听，宿主机仅发布到 `127.0.0.1:8080`。通过服务名探测代理，每次请求从只读的 `records` 重读记录。保留只接受已捕获记录的校验和默认直连下载，下载卷独立。本轮不点下载，也不启动 `wx-dlh capture`。 |
| `display` | 以当前非 root 用户的 UID 运行 Xephyr，窗口为 1280×900。仅它只读挂入桌面当前显示的单个套接字和单独的授权副本。另只读挂入嵌套授权，在可写的私有目录创建 `X90`。无网络、无发布端口、无 Linux 能力、禁止提权，不挂数据卷。 |
| `client` | 保留专用 `profile` 登录卷和网桥。界面只读挂入 `X90` 和嵌套授权，使用 `:90`，没有界面端口。只加入 `display` 的独立 IPC，共用显示端的 512 MiB 共享内存，保留 MIT-SHM。可选声音只读挂入私有 Pulse 目录。 |

按[机主选定的方案 A](https://github.com/amyteq/at_wxclip/issues/26#issuecomment-8122635318)，只有客户端使用 `scripts/wechat-seccomp.json`。它以 Docker Engine 29.10.0 的默认规则（`moby/profiles` 中的 `seccomp/default.json`）为准，只把 `clone`、`clone3`、`unshare` 和 `setns` 改为无条件允许，让网页进程建立沙箱。保留其他限制，不加容器能力。

代理自行在 `private-ca` 卷生成 CA。只有代理能看到这个卷。健康检查确认代理在监听，用 `wx_dlh.ca` 校验 `mitmproxy-ca-cert.pem`，只把单张公共证书原子写入 `public-ca`。已有副本不一致或卷中有其他文件时，健康检查失败，客户端不会启动。带私钥的 `mitmproxy-ca.pem` 不得离开代理。客户端只读挂载公共卷，不接触抓取和下载卷。

客户端先检查显示，再向选定的代理请求本地应答的 `/__wx-dlh/ping`，最多 10 次，每次限时 2 秒，间隔 1 秒。主进程使用容器用户的 NSS 库和进程专用证书包。入口校验 CA、导入并回查证书后才启动。webview 单独依靠 `http_proxy` 等环境变量和原有 `LD_PRELOAD` shim，把这张 CA 的 SPKI 交给 `WeChatAppEx`。不修改微信、不全局关闭校验，也不改宿主机信任、桌面权限或代理。探针和环境变量都不能证明微信实际选用了代理。

### 离线复核

在已安装开发依赖的 Python 3.11+ 环境里，从仓库根目录运行 `python -m ruff check .`、`python -m ruff format --check .`、`python -m pytest -q tests/test_gateway.py tests/test_docker.py`、`bash -n scripts/gateway.sh`、`bash -n scripts/gateway-sound.sh`、`git diff --check` 和 `git status --short`。另查未跟踪文件的内容。测试用合成包和证书，替代下载、显示、声音、网络、NSS 和微信启动命令，无需打开套接字、启动 Docker 或登录。协调人在推送前对同一版改动跑完整的 `make lint test`，记录通过、失败、跳过数和原因。失败就停。

### 准备本机和原版包

1. 核对 `git rev-parse HEAD` 和候选差异。使用本机 Docker Engine、本地构建器和支持 `up --wait --wait-timeout`、`ipc: service:display` 及 `bind.create_host_path: false` 的 Compose v2 或更新版本。先释放上一轮网络，确认两个回环端口空闲。用 `docker network inspect $(docker network ls -q)` 和 `ip route` 检查私有子网 `10.213.26.0/28` 无冲突。禁止特权容器、宿主 IPC、通配监听和远程转发。
2. 在当前非 root 用户的本地 X 会话准备 Bash 5.1+、GNU coreutils（含 `timeout`）、`xauth` 和 util-linux 的 `mcookie`、`setsid`。Xephyr 和显示健康检查工具由镜像提供。`XDG_RUNTIME_DIR` 必须归当前用户、可写、权限为 `0700`。`DISPLAY` 只接受本地十进制 `:N` 或 `:N.0`，不得与嵌套显示 `:90` 冲突。需有对应的单个 X 套接字和有效的 MIT-MAGIC-COOKIE-1 记录。同一显示有多条记录时，每条都须有效且授权值相同。PR 核对用带授权的本机隐藏 X 显示，机主复测用只有本人能看到的桌面。不要使用 `xhost +` 或 `-ac`，不要截图、录屏或转发二维码。
3. 协调人从微信官方 Linux 下载页核对原版 amd64 Debian 包直链，在仓库外独立核验同一包的 SHA-256。只传无凭据的 HTTPS 直链和 64 位十六进制摘要。构建仅接受 `dldir1.qq.com` 或 `dldir1v6.qq.com` 下的 `/weixin/` 直链，不跟随跳转。缺参数、校验失败、架构或包名不符都停。客户端镜像使用 Debian 12，构建需要访问官方包和 Debian 软件源。保留原版包依赖、中文字体、Openbox、D-Bus、X11、NSS 工具和 `libatomic1` 等运行库。安装后对微信主程序和 `WeChatAppEx` 运行 `ldd`，命令失败或有 `not found` 就停止构建。

在仓库根目录的 Bash 中准备输入，每轮试验用独立项目名和新卷。`WX_DLH_GATEWAY` 只影响客户端，默认 `proxy`，也可填 `proxy` 的固定私有 IPv4 地址，不带协议和端口。其余值由客户端入口拒绝。普通工作流的 `WX_DLH_BIND`、端口和出站代理变量不会传入试验。

```bash
export COMPOSE_PROJECT_NAME="wx-dlh-trial-$(date +%s)"
read -r -p '官方包直链 ' WECHAT_DEB_URL
read -r -p '已核验的 SHA-256 ' WECHAT_DEB_SHA256
export WECHAT_DEB_URL WECHAT_DEB_SHA256
export WX_DLH_GATEWAY=proxy
```

### 前台启动

默认只用 `compose.gateway.yaml`，不需要声音工具。保持这个终端打开。

```bash
bash scripts/gateway.sh
```

脚本用 `umask 077` 在 `XDG_RUNTIME_DIR` 下新建本轮私有目录 `WX_DISPLAY_DIR`。`WECHAT_UID` 取自当前用户，`WX_HOST_DISPLAY_NUM` 取自桌面显示号。`desktop.auth` 只含当前显示在 `wxclient/unix:N` 下的记录，`nested.auth` 用 `mcookie` 为 `wxclient/unix:90` 另建。原件不变，不复制整份授权。两个文件都只允许机主读写。桌面授权副本允许显示容器在运行期访问该桌面，停机时删除。

同一组 Compose 参数先执行 `config --quiet`，拒绝已有容器的项目，再用 `build` 本地构建三个镜像。代理和面板共用根目录镜像，显示和客户端分别用 `scripts/Dockerfile.display` 和 `scripts/Dockerfile.wechat`，共用 `scripts/` 白名单。核对两个构建上下文和镜像层均无授权、登录状态、CA、流量、抓取或下载文件。不要推送含微信的镜像，也不要把运行中的容器制成镜像。

脚本先执行 `up -d --wait --wait-timeout 30 display`。显示端检查 `X90` 是套接字并用嵌套授权运行 `xdpyinfo`。宿主复查套接字后才会执行 `up --no-recreate --abort-on-container-exit`，客户端还会等显示和代理健康、面板已启动。不要手动创建 `X90` 或单独重建显示端。缺少绑定源时 Compose 不会代建。

### 可选的单向声音

先[停掉无声试验](#停止并保留状态)，按上文准备下一轮输入。宿主还需 PipeWire 1.2+、支持配置片段和 `--profile` 的 WirePlumber 0.5.6+、`pipewire-pulse`、`pactl`、`parec`、`pacat`、`mkfifo` 和 `grep`。桌面须有本地 Pulse 端点。机主从下列命令的第二列选定一个实际输出名。

```bash
pactl --server="unix:$XDG_RUNTIME_DIR/pulse/native" list short sinks
read -r -p '输出名 ' SINK
bash scripts/gateway.sh --sound "$SINK"
```

只有这条启动命令叠加 `-f compose.gateway.sound.yaml`。宿主在本轮 `sound/` 下运行私有 PipeWire、WirePlumber 和 Pulse 服务。私有 WirePlumber 禁用音频、蓝牙和视频采集硬件，私有 Pulse 禁止客户端加载模块，防止借宿主进程访问桌面声音或文件。只允许一个输出 `auto_null` 和一个源 `auto_null.monitor`。`parec` 只读这个监听源，经本轮管道单向送到桌面 `pacat --playback` 指定的输出，两端均设置 `--latency-msec=50`。客户端仅设 `PULSE_SERVER=unix:/run/wx-pulse/native` 并只读挂载私有 `pulse/` 目录，不接触桌面 Pulse 或 PipeWire 套接字。工具、输出、端点或隔离检查失败就停，不回退到桌面服务。

### 在第二个终端检查四个服务

在同一检出的另一个本机 Bash 终端，重新执行准备输入块里两行 `read` 及其后的两行 `export`，填写完全相同的包、摘要和网关。不要重新生成项目名。核对并执行启动脚本输出的 `export COMPOSE_PROJECT_NAME=…` 和 `gw=( … )` 两行，取得本轮项目名、UID、显示号、临时目录和文件组合。数组 `gw` 已包含 `docker compose -p` 及本轮所有 `-f` 参数。本节后续命令均在这个终端执行。

```bash
"${gw[@]}" config
"${gw[@]}" ps -a
docker inspect $("${gw[@]}" ps -aq)
readlink /proc/self/ns/ipc
for service in display client; do
  "${gw[@]}" exec -T "$service" readlink /proc/self/ns/ipc
done
"${gw[@]}" exec -T client sh -c 'ls -A /tmp/.X11-unix && test -S /tmp/.X11-unix/X90 && test ! -e /run/desktop.auth'
```

1. 对照[服务与隔离](#服务与隔离)核对展开配置、四个服务的运行状态、健康检查、重启次数、实际用户、权限、网络、发布和挂载方向。`display` 和 `client` 的 IPC 编号必须相同且与宿主不同。客户端只见 `X90` 和嵌套授权，只有它使用指定 seccomp。检查显示端无网络、无额外卷，客户端未挂入桌面授权或桌面声音服务。
2. 用本机 `ss -lnt` 和容器内 `/proc/net/tcp`、`/proc/net/tcp6` 核对监听。只可忽略 Docker 自带 DNS 在 `127.0.0.11` 上的监听。代理和面板应只监听各自指定的私有地址，发布只在回环。界面不监听 TCP。确认客户端指向本次代理且探针已通过。访问 http://127.0.0.1:8080 ，面板必须显示代理在线。不要另发测试流量。
3. 未登录时点击登录窗口的齿轮，原窗口必须切到设置页并出现返回箭头和“保存”（英文界面为“Save”）。确认窗口可移动并连续响应 30 秒，前后复查客户端未退出或重启。只有机主可查看真实登录二维码。
4. 声音模式另在宿主执行下面三行，核对输出只有 `auto_null`、源只有 `auto_null.monitor`，没有麦克风。在本机记下以本轮启动脚本为共同父进程的五个 PID，供停机后对照。

```bash
pactl --server="unix:$WX_DISPLAY_DIR/sound/pulse/native" list short sinks
pactl --server="unix:$WX_DISPLAY_DIR/sound/pulse/native" list short sources
ps -C pipewire,wireplumber,pipewire-pulse,parec,pacat -o pid,ppid,comm
```

**[#75 的 AC6](https://github.com/amyteq/at_wxclip/issues/75#验收用例) 到此为止。** 协调人在 `d74290d` 上核对默认无声和声音模式后逐轮[停机](#停止并保留状态)。复查隐藏显示时也只报提交、构建、启动和脱敏核对结果。首次失败或缺证据即停，不扫码、不登录、不验证播放。

### 机主扫码前检查（#26）

再次复测时，机主在本机重新启动并通过上面的窗口和隔离检查后，从登录窗口点击齿轮，在同一窗口选择 HTTP 代理，填写本轮 `WX_DLH_GATEWAY` 的值和端口 `8899`，不填账号和密码，点击“保存”。入口缺失、保存失败或无法返回就停。

保存后先观察本轮微信进程的连接。用 `"${gw[@]}" exec -T client sh` 在客户端查看 `/proc/net/tcp`、`/proc/net/tcp6` 和微信各进程的 `/proc/进程号/fd`，按套接字编号归属连接，结合[代理连接查询](#核对-https-通信)的时间和对端端口交叉核对。必须实际看到微信到本轮代理 `8899` 的连接，直连为零。没有流量、仍有直连或无法归因就停。扫码前可能只有普通 HTTP，此时无需成功的 HTTPS 响应。环境变量和入口探针不能替代微信连接证据。

用下面的命令逐字节比较客户端 NSS 回读证书和网关当前公共证书，只记录退出是否成功。在客户端按 `scripts/wechat-entrypoint.sh` 的算法计算该证书的 SPKI。用 `tr '\0' ' ' < /proc/进程号/cmdline` 检查完整命令行，子进程参数可能已用空格拼接。确认 `WeChatAppEx` 主进程和 `network.mojom.NetworkService` 网络进程都在运行，都带有本次的 `--ignore-certificate-errors-spki-list` 值。GPU 进程无需带此值。所有微信进程都不得带 `--no-sandbox`。

```bash
set -o pipefail
"${gw[@]}" exec -T client sh -c 'certutil -d "sql:$HOME/.pki/nssdb" -L -n wx-dlh -r' |
  "${gw[@]}" exec -T proxy python -c 'import sys
from pathlib import Path
from wx_dlh import ca
sys.exit(sys.stdin.buffer.read() != ca.load_cert(ca.cert_path(Path("/data/ca"))))'
```

### 复测登录、HTTPS 和播放（#26）

只有扫码前检查全部通过，才由机主亲自登录和播放，协调人只读核对连接、响应和事件。**扫码确认会占用微信的「电脑」名额，预计让本人原来电脑上的微信下线。** 不能接受就停在扫码前。

1. 扫码前立即按[核对 HTTPS 通信](#核对-https-通信)记下基线并开始观察连接。机主独自在本机窗口查看二维码，用自己的手机扫码并确认登录。登录和播放会在本机产生敏感记录。
2. 登录后重新计数，按下文核对至少一次来自微信、经代理成功的新增 HTTPS 响应，确认直连仍为零。没有证据就停，不进入播放检查。
3. 打开视频号前再次按[核对 HTTPS 通信](#核对-https-通信)记录流量和事件基线并开始观察连接。机主只播放一条自己原本能看的视频，确认画面正常，不点下载。播放后重新计数。
4. 按下文核对本次播放的 HTTPS 通信。视频号网页看 `channels.weixin.qq.com`。微信用自带的本地包（liteapp）时，看 `res.wx.qq.com` 上已改写的解密脚本。两种都算通过。还须新增至少一条 `kind=capture` 事件，在原始 `payload.media` 的**同一项**里同时有非空 `url` 和 1–20 位十进制数字组成的字符串 `decode_key`。不要使用顶层已转成字符串的 `media`。原始数值、仅有 URL、探针或只有播放画面都不通过。
5. 停止播放。机主可在容器微信里退出登录，这会结束该登录会话。原电脑可能需要本人重新登录。

### 核对 HTTPS 通信

1. 保存代理后可单独使用下方的连接查询核对扫码前的连接。登录和播放分别核对 HTTPS，每次先用本节末尾的计数命令记下基线，再运行连接查询。查询实时显示连接，约 5 分钟后自动结束。可在另一个按同样方法准备的本机终端核对客户端连接和代理流量。看到所需响应或播放结束后，可按 `Ctrl-C` 提前停止显示，容器内的查询仍会运行到循环结束。显示结束后重新计数。不要保存或转发连接表。
2. 先按 `DEFAULT_IGNORE_HOSTS` 排除原样转发的主机。只从基线后新增的 `traffic-*.jsonl` 记录里选一条未排除的 `kind=flow`、状态为 2xx 的响应，在本机核对其 `at` 和 `host`。播放时只看 `channels.weixin.qq.com`，或 `res.wx.qq.com` 上 `injected` 为 `true` 的解密脚本响应。
3. 在 `proxy` 容器用 `getent ahostsv4 主机名` 核对该主机的全部地址。响应同期必须有两条已建立的连接，一条从客户端到代理的 `8899`，另一条从代理到该主机的 `443`。同期代理不能连该主机任一地址的 `80`。在客户端用 `/proc/net/tcp` 的端口和套接字编号对照微信进程的 `/proc/进程号/fd`，确认来源。`tls_failed_client` 不必为零。同一主机最后一次中断后又有 2xx 响应，就算恢复，继续试验。计数结束时 `tls_unrecovered` 必须为零，否则停。
4. 流量记录没有协议和来源。共享地址、其他请求、采样遗漏等导致无法唯一对应时就停。探针、普通 HTTP、无关的 443 连接、模拟事件和旧记录均不算。

下面显示代理侧的 UTC 时间、本地端点、对端和 TCP 状态。`01` 表示已建立。也保留目的端口为 80 的其他状态，避免漏看刚关闭的连接。

```bash
"${gw[@]}" exec -T proxy python - <<'PY'
import time
from datetime import UTC, datetime
from pathlib import Path
from socket import inet_ntoa

def endpoint(value):
    ip, port = value.split(":")
    return inet_ntoa(bytes.fromhex(ip)[::-1]), int(port, 16)

for _ in range(1500):
    now = datetime.now(UTC).isoformat(timespec="milliseconds")
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        _, local, peer, state, *_ = line.split()
        if state == "01" or peer.endswith(":0050"):
            print(now, endpoint(local), endpoint(peer), state)
    time.sleep(0.2)
PY
```

计数命令读取共享卷里的全部记录。`tls_unrecovered` 只看结束值，必须为零。基线前就中断的主机到结束时仍未恢复，也要停止试验。其余各项看本轮增量。流量记录不含协议，同一主机随后返回普通 HTTP 2xx 也会被计为恢复，不能据此判定 HTTPS 成功。

```bash
"${gw[@]}" exec -T dashboard python - <<'PY'
import json
import re
from pathlib import Path
from wx_dlh.capture import is_valid_decode_key
from wx_dlh.inject import is_decrypt_worker
from wx_dlh.proxy import DEFAULT_IGNORE_HOSTS

def rows(name):
    for path in sorted(Path("/data/captures").glob(name + "-*.jsonl")):
        with path.open() as log:
            for line in log:
                yield json.loads(line)

def paired(item):
    url = item.get("url")
    return (isinstance(url, str) and bool(url.strip())
            and is_valid_decode_key(item.get("decode_key"))
            and item.get("decode_key_json_type") != "number")

success = channels = worker = refused = 0
broken = set()
for row in rows("traffic"):
    host = str(row["host"]).lower().rstrip(".")
    if row["kind"] == "tls_failed_client":
        refused += 1
        broken.add(host)
    if row["kind"] == "flow" and 200 <= row["status"] < 300:
        broken.discard(host)
        if any(re.search(pattern, host + ":") for pattern in DEFAULT_IGNORE_HOSTS):
            continue
        success += 1
        channels += host == "channels.weixin.qq.com"
        worker += row["injected"] and is_decrypt_worker(host, row["path"])
events = sum(row["kind"] == "capture" and any(map(paired, row["payload"]["media"]))
             for row in rows("captures"))
print(dict(success=success, channels=channels, worker=worker, tls_failed_client=refused,
           tls_unrecovered=len(broken), paired_events=events))
PY
```

### 停止并保留状态

显示服务未通过就绪检查时，脚本会先读取并输出 `display` 日志（读取命令超过 2 秒会收到终止信号，再等 1 秒仍未退出就会被强制结束），若读取失败、超时、日志为空或仅含空白字符，则显示 `gateway: display logs unavailable`，随后停机。

在启动终端按 `Ctrl-C`，或关闭嵌套窗口。任一容器或私有声音进程退出、启动中断或失败时也由脚本收尾。脚本先停止本轮 `up`，再用同一项目和文件组合执行 `down` 移除容器和网络。终端会显示 `gateway: stopping project`，只有 `down` 失败时才显示其输出。若无法创建停机日志，脚本仍会执行 `down`，失败时只提示 `gateway: project shutdown failed`。`down` 超过 60 秒会收到终止信号，5 秒后仍未退出会被强制结束。脚本随后结束本轮私有声音进程，删除 `desktop.auth`、`nested.auth`、套接字目录及整个本轮临时目录。保留全部命名卷和原桌面配置。不要加 `-v` 或删除卷。

等脚本退出，在第二个终端检查。前两行应没有容器和网络，第三行应成功。声音模式再运行上面的 `ps`，确认记下的五个 PID 均已消失，桌面原有服务仍在。

```bash
"${gw[@]}" ps -aq
docker network ls -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"
test ! -e "$WX_DISPLAY_DIR"
```

若脚本被强制结束或停机失败，先核对项目名和本轮绑定来源。仍有容器或网络时，在第二个终端执行 `"${gw[@]}" down`。等本轮 `up` 退出后，再查停机结果。声音模式下，对照记下的 PID，只向确认属于本轮的残留声音进程发送 `TERM`。

确认本轮容器和私有声音进程都已退出后，若临时目录仍在，核对 `WX_DISPLAY_DIR` 与启动时输出的路径一致，且确实是 `XDG_RUNTIME_DIR` 下本轮的 `wx-dlh.XXXXXXXX` 目录。只删除该目录及其中的授权副本，执行 `rm -r -- "${WX_DISPLAY_DIR:?}"`。归属不明就停，不要清空运行目录。

确认收尾完成、网段和端口释放后才能重启。复用本轮命名卷时保留项目名和包参数，重新执行启动脚本。新一轮独立试验重新生成项目名。每次启动都重新创建授权、套接字、显示和客户端，避免沿用已失效的 IPC。

原始日志、授权文件和检查输出只留本机。对外只报候选提交、服务名、状态、绑定类别、条数和是否通过。不要贴二维码、路径、私有地址、设备标识、账号、媒体细节、URL 或密钥值。
