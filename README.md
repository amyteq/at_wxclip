# at_wxclip

把 Linux 版 WeChat 里能播放的视频号视频抓下来、解密成可播放文件，再做截屏、文字提取和总结。一个 headless 命令行工具 + 一个轻量 web server 作为 GUI。

命令行工具与 Python 包叫 **wx-dlh**（原名 wxclip，[#11](https://github.com/amyteq/at_wxclip/issues/11) 里改的名），仓库名 `at_wxclip` 不变。从旧名升级见下面「从 wxclip 升级」。

## 工作原理

机制以参考实现 [`WeChatVideoDownloader`](https://github.com/harrysun2006/WeChatVideoDownloader) 的代码为准（已逐行核对，见 `docs/project-background.md`）：

```text
① WeChat 打开视频号页面
        │
        ▼
② wx-dlh MITM 代理（必须安装并信任本地 CA，否则看不到 HTTPS 内容）
        ├── 改写 channels.weixin.qq.com 的 HTML 响应，在 </body> 前注入一个 <script>
        ├── 脚本走页面同源 /__wx-dlh/inject.js，由代理自己应答
        │   （参考实现是顶替 res.wx.qq.com 上某个脚本的响应体）
        └── 视频号页面是微信自带的本地包时（macOS 微信 4.2.1）没有 HTML 可改，
            改在它从 res.wx.qq.com 加载的解密脚本前面加钩子
        │
        ▼
③ 网页脚本 hook window.WeixinJSBridge.invoke，从 JSAPI 响应里取出每条
   media[] 的 url + url_token、decode_key、file_size、描述、作者
   （实测一次 capture 带 8 条，不是一条；参考实现只取 media[0]）
   解密 Worker 的钩子从 CUT 消息里取单个视频的链接、decode_key 和文件大小
        │
        ▼
④ 网页同源 POST 到 /__wx-dlh/capture，解密 Worker 跨源 POST 到 https://res.wx.qq.com/__wx-dlh/capture，两种请求都由代理拦截，不转发给上游。
   （参考实现用哨兵域名 aaaa.com 做这件事）
        │
        ▼
⑤ 默认直连 CDN 下载，可另指定出站代理
        │
        ▼
⑥ 以 decode_key 为种子生成 ISAAC64 keystream（131072 字节 = 128 KiB），
   XOR 掉文件的前 128 KiB，其余字节原样保留 → 可播放的 mp4
        │
        ▼
⑦ 截屏 / 文字提取 / 内容总结
```

### 三个容易搞错的地方

1. **decoder 不是「解析真实下载地址」，而是解密已下载文件的头部。** 下载地址本身不需要解析，它就是 JSAPI 响应里的 `url + url_token`；`decrypt.js` 只负责用 `decode_key` 生成 keystream。项目介绍讨论里「再经过 decoder 来解析出真实的下载地址」这句话与参考实现的代码不一致，以代码为准。
2. **只被动抓 URL 是不够的。** 网页脚本从 `WeixinJSBridge` 的 JSAPI 响应里读 `decode_key`，解密 Worker 的钩子从 `CUT` 消息里读它。拿到 URL 却没有 `decode_key`，下载到的文件前 128 KiB 是密文，播不了。
3. **`decode_key` 全程当字符串传。** 它是 64 位整数，wasm 侧签名是 `std::string`；一旦被当成 JS number 解析就会丢精度，keystream 完全不同而且不会报错。实测 `13835058055282163712` 与其 number 化后的 `13835058055282164000` 生成的 keystream 毫无关系。

## 技术栈

- **Python**：MITM 代理（注入 + 抓取 `decode_key`）、keystream、直连下载、XOR 解密、以及提供管理与下载面板的 web server。运行时**只有一个第三方依赖** `mitmproxy`（代理与 CA），其余都是标准库：下载走 `urllib`，面板走 `http.server`
- **JavaScript**：注入到视频号页面里的 hook 脚本 `web/inject.js`，和加在微信解密脚本前面的 `web/worker-hook.js`
- [1.0.0 的目标平台](https://github.com/amyteq/at_wxclip/issues/11#issuecomment-8113179232)包括 Linux、Windows 和 macOS。**三个平台的原生安装均已验证**，WSL 未验证。

每个平台都要确认微信是否使用代理、是否信任本地 CA。在 WSL 里运行 `wx-dlh` 时，微信在 Windows 宿主机上，`wx-dlh ca` 默认使用 Windows 的证书库。这种用法还没有验证，`wx-dlh proxy` 和 `wx-dlh capture` 会提示。各平台的验证进度见 [#11](https://github.com/amyteq/at_wxclip/issues/11)。

**keystream 不再需要 Node。** 参考实现把它交给 `decrypt.js`（5.2 MB 的 Emscripten 产物，wasm 以 base64 内嵌，导出 `getDecryptionArray(seedString)`）；M1 把它认出来是标准 ISAAC64，用 `decode_key` 作种子填进结果数组第 0 槽，每个 64 位字按**大端**吐出 131072 字节。`wx_dlh/keystream.py` 就是这个算法的 Python 实现，和 `decrypt.js` 的输出**逐字节一致**——`evals/README.md` 的黄金样本表由 `decrypt.js` 生成，`tests/test_keystream.py` 每次都比对，`tools/keystream-golden.mjs` 可以重新生成这张表并顺手校验移植版。

## 快速开始

### Python 环境

需要 Python 3.11+。推荐用 [uv](https://docs.astral.sh/uv/) 或 [micromamba](https://mamba.readthedocs.io/en/latest/installation/micromamba-installation.html) 管理，它们怎么安装以各自的官方文档为准，这里不重复。

- **uv**：`make setup` 会直接用它建 `.venv`（没有 uv 时回落到 `python3 -m venv` + pip）。
- **micromamba**：自己建一个 Python ≥ 3.11 的环境并激活，在仓库根目录 `pip install -e '.[dev]'`；之后跑 `make lint test PY=python`（Makefile 默认找 `.venv/bin/python`）。

### 只想用，不改代码

```bash
pip install wx-dlh                                             # 发布到 PyPI 之后
pip install "wx-dlh @ git+https://github.com/amyteq/at_wxclip"  # 从源码安装；若仓库仍私有，需要访问权限
```

一条命令就装齐，`capture` / `proxy` 要用的 mitmproxy 是默认依赖。想装成独立的命令行工具就用 `pipx install wx-dlh` 或 `uv tool install wx-dlh`。信任 CA 也在这条命令里（`wx-dlh ca --install`，见下）；`scripts/` 下的辅助脚本不在包里，用 pip 装的人只有 Linux 上「带代理启动 WeChat」那一套（`run-wechat-proxied.sh` 和它编译的 preload shim）要从仓库取。发布流程见 `docs/pypi-publishing.md`。

### 开发

```bash
make setup          # 创建 .venv 并安装依赖（uv，回落到 pip；含代理用的 mitmproxy）
make lint test      # 检查 + 测试
python -m wx_dlh --help
```

公开展示时，仓库 CI 只保留维护者手动触发，不因 push、PR、issue、评论或提及自动运行；本地检查仍用 `make lint test`。GitHub App、仓库互动入口和 Actions 开关是独立设置，不能仅靠 workflow 文件关闭，公开前按 [公开检查清单](docs/public-release.md) 分别核实。源码公开不代表 PyPI 已发布，也不扩大下文记录的跨平台或模型验证范围。

首次逐关验证时，请按 [Windows](docs/cross-platform-verification.md#windows) 或 [macOS](docs/cross-platform-verification.md#macos) 手册启动代理，按各自的顺序在微信内设置代理。若尚未安装 CA，先检查路由，安装 CA 后再重启微信。下面介绍日常抓取，Linux 详见 `docs/M0-runbook.md`。

```bash
.venv/bin/python -m wx_dlh ca             # 生成本地 CA，打印指纹，列出这台机器有哪些信任库
.venv/bin/python -m wx_dlh ca --install   # 装进探测到的信任库（本机 WeChat 是 Flatpak → 沙箱内 NSS）
```

`wx-dlh ca --install` 按操作系统挑信任库，没有 CA 时先生成一张；装完都会去真库里回查一次（Linux 上「命令全成功、客户端照样不认」的教训）。`--list` 查看、`--remove` 撤销，两者都按指纹认证书：同名的旧 CA 会被说成「another CA」，不会冒充当前这张，`--remove` 也只删指纹对得上的那一张——同名（或同文件名）但属于别的 CA 的那张只报告、不删，读不出来的也不删，并且退出码非 0。**库本身查不动**（NSS 库打不开、钥匙串打不开、certutil 查不了 Root 库）同样算失败：不会说成「没装」「没什么可删的」，退出码非 0 —— 查不动的库里那张 CA 可能还在。`--cert` 给的文件会先交给 openssl 读一遍，而且要求 openssl 重新编码出来的字节跟文件里的一模一样，才会进信任库：带私钥的、PEM 壳里装着别的东西的、一个文件里塞了好几张的、证书后面还跟着别的字节的、以及不是 CA 证书的（信任库装的是信任锚），都在碰信任库之前就拒掉；长度、标签写法不合 DER 的也拒——openssl 会把它们悄悄改写之后再算指纹，这边按文件原样算，两个指纹对不上，装进去也就再也查不到、删不掉。要修就按提示跑 `openssl x509 -in FILE -out FILE` 重写一遍。给了 `--flatpak` / `--user` / `--system` 之类的参数就**只**装那几个，不是在默认之上再加一个，要全装用 `--all`。

**别用 `sudo` 跑它**：它只在 `--system` 时自己要 sudo，整个命令跑在 root 下会把 root 的家目录和钥匙串卷进来，所以会直接拒绝（WSL 也一样——它装的是 Windows 宿主机的证书库，但自己是 POSIX，sudo 还是 sudo）。`--cert` 只收**纯证书**的 `mitmproxy-ca-cert.pem`：带私钥的 `mitmproxy-ca.pem` 会被当场拒掉，不然 `--system` 会把 CA 私钥按 0644 装进系统信任锚目录。

`scripts/trust-ca.sh` 是同一套逻辑的 shell 版，参数完全一样（`scripts/trust-ca.sh --install --system` ≡ `wx-dlh ca --install --system`），留给本机没装 wx-dlh 的情况，比如 wx-dlh 跑在 Docker 里、宿主机只需要信任 CA。**它要有 openssl**：证书先用 openssl 解析过才会进信任库，查库、删库也都按它算出来的指纹；没有 openssl 就直接报错退出，不会把一个没读过的文件装进信任库。`wx-dlh ca` 不需要 openssl。

| 系统 | 默认（不要 sudo） | `--system` | 端到端验证 |
|------|------------------|-----------|------|
| Linux | Flatpak 沙箱 NSS + `~/.pki/nssdb` | 发行版的信任锚目录：Arch、Fedora/RHEL（`update-ca-trust`）、Debian/Ubuntu、openSUSE（`update-ca-certificates`） | 已实测（M0） |
| macOS | 登录钥匙串（`--keychain`），仅当前用户信任（会弹密码框） | 系统钥匙串，admin 域信任（sudo） | [原生安装已验证](https://github.com/amyteq/at_wxclip/issues/11#issuecomment-8131564470)。复测前登录钥匙串和系统钥匙串都已信任同一张证书，未单独测试任一处，也未验证安装命令 |
| Windows | `CurrentUser\Root`（certutil，会弹确认框） | `LocalMachine\Root`（要「以管理员身份」开的 shell） | 证书在 `LocalMachine\Root` 时已实测，默认位置和 WSL 未验证（#11） |

Windows 上用 Windows 自己的 Python 跑就行，不需要 Git Bash（shell 版才要 Git Bash / MSYS2 / Cygwin）；**在 WSL 里跑也是装进 Windows 宿主的证书库**，因为 WeChat 跑在宿主上，WSL 发行版自己的信任库它根本不看（`--os linux` 可以改回去）。查找证书按指纹，不按名字（所有 mitmproxy CA 都叫 `mitmproxy`）；指纹由 Python 自己算，不需要 openssl（shell 版要）。

装好 CA 后，运行 `wx-dlh capture` 即可启动代理，无需另开 `wx-dlh proxy`。默认下载并解密第一个文件后，`capture` 会自动停止代理，文件保存在 `downloads/`。

`capture` 只把成功下载的文件计入 `--count`。下载失败后，代理会继续等待，只有收到新的抓取事件才会重试。网络中断时，请先检查连接，恢复后在 `capture` 运行期间尝试重播这条视频。微信预加载视频时，抓到的链接和密钥可能分别来自两次播放。如果提示链接和密钥可能不匹配，或链接可能已过期，也可以尝试重播。微信不一定会再次上报。只要本次运行有过下载失败，即使后来成功，退出码仍为 1。

```bash
.venv/bin/python -m wx_dlh capture           # 起代理 → 注入 → 抓 key → 下载 → 解密
.venv/bin/python -m wx_dlh capture --count 3 --max-size 200m --wait 120
```

在 macOS 和 Windows 上原生安装时，只需在微信内手动设置 HTTP 代理，无需更改系统代理。1.0.0 不提供自动配置。

**macOS（微信 4.2.1）**　代理入口只在登录窗口，登录后的「设置 → 通用」没有此项。

1. 等代理启动后，按 ⌘Q 完全退出微信，重新打开微信。在登录窗口点击设置齿轮，选择 HTTP 代理，填写地址 `127.0.0.1` 和端口 `8899`，再登录并在视频号播放一条视频。
2. 代理停止后，按 ⌘Q 完全退出微信，重新打开微信。在登录窗口点击设置齿轮，关闭代理，再登录。

**Windows**　代理入口也在登录窗口。

1. 等代理启动后，从系统托盘退出微信，重新打开微信。在登录窗口打开设置，选择 HTTP 代理，填写地址 `127.0.0.1` 和端口 `8899`，再登录并在视频号播放一条视频。
2. 代理停止后，从系统托盘退出微信，重新打开微信。在登录窗口打开设置，关闭代理，再登录。

- **首次设置时不要加 `--wait`。** 它从代理启动时开始计时，设置代理、重启微信和播放都算在内，120 秒可能不够。
- **下载后核对画面。** 微信可能会预加载，抓到的第一条不一定是你点开的视频。不对就加大 `--count` 再抓一次。

拆开来用也行：

```bash
wx-dlh proxy                                 # 只抓，不下载；事件写进 captures/
wx-dlh download --list                       # 查看最近写入的日志中的视频、编号和抓取时间
wx-dlh download --from-capture --index 2     # 按序号下载并解密
wx-dlh download <url> --key <decode_key>     # 手工给地址和 key
wx-dlh decrypt <file> --key <decode_key>     # 只对已下载的密文重跑解密
```

`download --list` 每行末尾的 `captured 2026-01-02 03:04:05 UTC` 表示代理收到抓取事件的时间。同一事件里的视频共用这个时间。时间缺失或无效时显示 `capture time unknown`。微信可能会预加载视频，单凭抓取时间无法判断你点开了哪一条。

`--list` 和 `--from-capture` 每次都读取最近写入的一份日志，按记录顺序从 0 给可下载的条目编号，重复出现的视频也各占一个编号。只要这份日志没变，就可以用 `--index` 选择列表中对应的条目。日志更新或切换后，请重新运行 `--list` 核对编号。

`download --from-capture`、`capture` 和面板下载都先用抓到的链接。只有用该条记录的密钥解密后未识别出 MP4 文件头，程序才会在同一抓取目录的 `traffic-*.jsonl` 里查找同一视频的旧链接，按从新到旧的顺序最多试 3 个不同的链接。每次只读取开头最多 128 KiB。找到匹配的链接后，程序会从头完整下载并再次检查。找不到就报错，可以在代理运行时尝试重播并重新抓取。直接指定网址、改用其他密钥或加 `--no-decrypt` 都不会查找旧链接。

用 `download <url> --key <decode_key>` 或 `download --from-capture` 时，如果目标文件已存在，必须加 `--force` 才会发起下载。即使用了 `--force`，下载失败也会保留原文件。首次下载失败不会生成目标文件。解密下载时，只有传输完成且 MP4 文件头通过检查，程序才会把 `.part` 改名为目标文件。文件头检查只看第 5 至 8 个字节是否为 `ftyp`，不能保证整段视频都能播放。

加 `--no-decrypt` 时，程序按服务器原样保存数据，不校验成品的 MP4 文件头。续传前，若已有的 `.part` 不足 8 字节或开头可识别为 MP4，程序会自动从头下载，否则尝试续传。这样从头下载时，程序收到有效响应（如 HTTP 200）后就会覆盖旧的 `.part`，不会先检查新内容的 MP4 文件头。此后即使传输中断，旧进度也已丢失。如果在写入前收到 HTTP 403 或连接失败，旧的 `.part` 保持不变。若同时加 `--no-resume`，程序会在发起请求前删除已有的 `.part`。

下载并解密时，如果传输中断，已写入的解密数据会留在目标旁的 `.part` 文件里。重试时，程序默认先读取当前链接开头最多 128 KiB，解密后与 `.part` 的开头比对。只有前缀相同且 `.part` 不超过本次探测的文件大小，才从上次中断处续传。如果新文件头有效但前缀不同，或部分文件过长，程序会从头下载。服务器忽略范围请求时也会从头下载。加 `--no-resume` 可跳过探测，直接从头下载。从抓取记录下载时，这次探测不占用 3 个旧链接的名额，通过旧链接恢复时总是从头下载。

从头下载时，新内容通过文件头检查后，程序才会覆盖可用的 `.part`。探测失败或密钥不匹配时，可用的 `.part` 会保留。在内存中未通过文件头检查的新数据不会写到磁盘。如果程序确认已有的 `.part` 文件头不合格，就把它移到目标旁新建的 `.failed-*` 子目录里，保留原始字节供排查，不再用于续传或列为可播放文件。

网络恢复后，直接下载请先核对网址和密钥再重试。从抓取记录下载时，可用 `download --list` 核对编号，再用 `download --from-capture` 选择同一条记录重试，也可以在面板上再次点击下载。如果提示范围信息缺失或不完整，可在 `download` 命令中加 `--no-resume`。如果提示链接可能已过期，请在代理运行时尝试重播，再用新抓到的记录下载。

**媒体下载默认直连 CDN。** 手动下载（`download`）、自动下载（`capture`）和面板下载（`serve`）共用这条规则。WeChat 使用的抓取代理负责获取 URL 和 `decode_key`，下载器不会自动使用它。进程环境里的 `WX_DLH_OUTBOUND_PROXY` 未设置或为空时，下载器忽略系统代理和 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`（含小写形式）。

需要出站代理时，把 `WX_DLH_OUTBOUND_PROXY` 设为 HTTP 代理地址。HTTP 和 HTTPS 下载都使用这个代理，匹配 `NO_PROXY` 或 `no_proxy` 的目标仍直连。原生安装时，单写进 `.env` 不生效，请只给需要代理的 `download`、`capture` 或 `serve` 进程传入变量，例如在 Bash 中运行 `WX_DLH_OUTBOUND_PROXY=http://proxy.example:3128 wx-dlh download --from-capture`。

在 macOS 和 Windows 上，`urllib` 发现非空的 `*_PROXY` 环境变量后就不再读取系统代理。如果在整个 shell 中导出 `WX_DLH_OUTBOUND_PROXY`，随后运行的 `process` 和 `summarize` 发出的模型请求可能因此改为直连。

用 Docker 时，Compose 会把 shell 环境或 `.env` 中的设置传进容器，详见 [Docker 配置](docs/docker.md#配置)。

实测 `file_size` 从 3.8 MB 到 585 MB 不等。下载时程序分块读写并显示进度，无需将整个文件读入内存。解密下载通过前缀比对后才会续传，密钥流从 `.part` 已有的字节数对应的位置接上。

### 面板（浏览器里挑）

网页一次抓取可能带回一整屏视频（实测 8 条）。在面板上可以对照抓取时间和说明，点选要下载的视频。

```bash
.venv/bin/python -m wx_dlh serve            # 默认 http://127.0.0.1:8080
.venv/bin/python -m wx_dlh serve --port 9000 --dir ./downloads
```

它和 `wx-dlh proxy` 是两个进程：面板只探一下代理端口通不通，并把该跑的命令显示出来。典型用法是两个终端，一个跑 `wx-dlh proxy`，一个跑 `wx-dlh serve`，然后在 WeChat 里播视频、在浏览器里点下载。面板每次请求都重读 `captures/`，所以不用重启它。

面板显示代理状态、捕获列表、下载进度和下载目录里的文件。文件可以直接播放或另存为，`/files/` 支持 Range，可以拖动播放进度条。

**下载和手动运行都要从面板本页发起。** 可以用 HTTP 直接打开本机回环地址或 `localhost`，也可以通过 Compose 发布到回环地址的端口或 SSH 本地转发端口打开。浏览器须发送唯一的 `Host` 和 `Origin`，后者须逐字等于 `http://` 加前者。主机限 `localhost`、标准点分十进制 IPv4 回环地址和 `[::1]`，端口可省略或为 1 到 65535 的十进制数。以浏览器所见端口为准。来源不符时直接拒绝请求。此检查只限制网页来源，不能验证客户端身份，请勿对外开放面板。

配置好[后处理流水线](#可配置的后处理流水线)后，在「本地视频和图文」查看每个成品 MP4 的流程和步骤。每页最多 50 项，面板自动更新本页进度。点「详情」按需查看步骤的状态、时间、简短原因、退出码和本轮文字结果，不显示程序输出。只显示本轮目录内不超过 256 KiB 的普通 UTF-8 文本文件（`.md`、`.txt`、`.json`），不显示链接、隐藏文件、内部清单及备份。请把可能含私人信息的文字留在本机。

勾选一个或多个视频，选定一条流水线，点「续跑」复用同版且产物齐全的成功步骤，或点「全部重跑」从第一步开启新一轮，保留旧产物。**重试和重跑都可能重复执行外部操作或再次收费。** 手动运行无需开启自动运行。文件大小和纳秒修改时间都没变时无法识别内容替换，此时请选「全部重跑」。

任务按勾选顺序处理，与命令行共用运行锁。面板单独显示等待中的请求和已记录的进度。关闭或重启面板不取消已受理的任务。等待期间文件或配置变更可能导致请求失败，请刷新后重新选择。没有配置文件时不显示流水线，配置出错时仍可下载、播放和另存。

面板不会自动重跑失败或受阻的请求。为同一视频重新提交同一条流水线并收到「已受理」后，旧提示会消失。面板能确认这条流水线又运行了一次时，也会清除提示。提交时已经在跑的那次不算。找不到记录或无法判断时，面板会保留提示。如果提交时读不到状态文件，即使后来用命令行跑成功了，提示也可能保留到面板再次受理请求。

只替换视频不会让旧提示回来。如果替换后先运行了另一条流水线，原流水线的运行记录会被清掉，旧提示可能重新出现。再运行一次原流水线，或在面板重新提交这条流水线并收到「已受理」，就能清除这条提示。

显示「受阻」时，请先查看配置目录里的 `workflows/batches/blocked.log`，按下文的恢复说明核对记录和进程。日志按视频列出本批受阻的原因和出错位置。下一批写入时会覆盖它。单个视频的记录或产物目录损坏时，其他视频照常处理。无法确认步骤已结束时，整批停止。后台进程意外退出也会显示受阻，可能来不及写日志。确认步骤及其子进程都已结束后，可以重新提交。

如果一直显示等待，可能是系统复用了进程号，或旧记录没有进程号。确认本机没有 `wx_dlh.dashboard_workflow` 进程后，删除配置目录里 `workflows/panel/` 下的文件。这只会清除等待记录和提示，处理结果仍保留。

如果 `processed` 或本轮用到的子目录是链接，命令行可以运行，面板会拒绝运行。请把 `WX_DLH_PROCESS_DIR` 设为产物目录的真实路径，并确保用到的子目录也没有链接。

默认的 `compose.yaml` 只挂载 CA 证书、抓取、下载和产物目录。要在容器里的面板使用流水线，请另外挂载配置目录到容器内的 `/data/.config/wx-dlh`，并确保该目录可写。自定义步骤用的程序也要装在容器里。

捕获列表的「抓取时间」是代理收到事件的时间（UTC），缺失或无效时显示「未知」。同一链接只列一次，时间取自最新记录。来自 liteapp 的视频如果仍没有标题，「说明」栏会提示「来自 liteapp，可能是微信预加载的视频」。抓到记录并不表示你点开过这条视频。列表还会显示大小、`decode_key` 和下载状态。

**面板不接受 URL**，只接受它刚展示过的那条记录的裸 `url`，不在抓取记录里的一概拒绝 —— 否则浏览器里的任意页面都能驱使这个进程去抓任意地址并写进下载目录。同理，`decode_key` 出去是 JSON 字符串，页面只把它当文本显示：裸数字一经 `JSON.parse` 就会静默丢精度。

下载用的仍然是 `wx-dlh download` 那套代码、同一套文件命名，所以面板和 CLI 看到的是同一批文件：已经下过的那条会标上「已下载」、按钮变成「重新下载」—— 明确点它才会再抓一遍。文件是在上一次轮询之后才出现的话（比如 CLI 那边刚下完），服务端会直接回「已存在」，不会重抓 585 MB。

代理运行时的产物都在 `captures/`（git 忽略）：`traffic-*.jsonl` 每条 flow 的摘要、`captures-*.jsonl` 注入脚本回传的事件（含 `decode_key`）、`pages/*.html` 注入前的原始页面、`flows-*.mitm` 完整 flow 存档（`mitmproxy -r` 回看）。

同源的 `/__wx-dlh/*` 比参考实现的 `res.wx.qq.com` + 哨兵域名 `aaaa.com` 少一层 CSP 与跨域风险，代价是页面必须是 HTML 响应。M0 已经确认 Linux 客户端走的就是 `channels.weixin.qq.com` 的 H5 页面，注入路线成立。

### 用 Docker 跑

宿主机上的微信连接 Docker 容器内的 `wx-dlh` 代理时，macOS 和 Windows 在所测配置下各通过了一轮测试。1.0.0 在这两个平台上均不声明支持这种用法。详见 [Docker 指南](docs/docker.md#验证过什么)。

Python 环境、mitmproxy、代理、面板和 `capture` 也可以都放进容器（`python:3.12.12-slim-trixie`）：

```bash
docker compose up -d --build        # 代理 127.0.0.1:8899，面板 http://127.0.0.1:8080
```

**省掉的是宿主机上的 Python 环境，省不掉 CA 信任和 WeChat 的代理设置**：这两件事发生在宿主机的 WeChat 客户端上，容器碰不到。CA 默认放在宿主机的 `~/.config/wx-dlh/ca`，和原生安装同一个目录，所以 `scripts/trust-ca.sh`、`run-wechat-proxied.sh` 不用改参数，信任过的 CA 也接着有效。信任这一步在宿主机上做，用的是宿主机的 openssl（`trust-ca.sh` 没有它就报错退出）；宿主机本来就装了 wx-dlh 的话，`wx-dlh ca --install` 是同一件事，不需要 openssl。细节、各系统的步骤和验证范围见 `docs/docker.md`。

### 从 wxclip 升级

- 重新 `make setup`，命令变成 `wx-dlh`（或 `python -m wx_dlh`）。
- CA 不用重新生成、也不用重新信任：第一次跑 `wx-dlh ca` / `proxy` / `capture` 时，`~/.config/wxclip/ca` 会被原样搬到 `~/.config/wx-dlh/ca`（同一对文件、同一把私钥），终端里会提示一行；旧路径留一个指向新目录的软链接，切回旧版本的 checkout 也还是同一张 CA。
- 环境变量前缀从 `WXCLIP_` 改成 `WX_DLH_`，`.env` 里的要跟着改（模板见 `.env.example`）；旧名字不再读取。
- Linux webview 的 shim：已有的 flatpak override 不受影响、照常工作；想换成新名字（`~/.var/app/<app-id>/.wx-dlh/`、`WX_DLH_APPEX_FLAGS`）就重跑一次 `scripts/run-wechat-proxied.sh --persist`。

### 从 Redroid 保存当前卡片

在 M5 Mac 上，机主打开一条可正常观看的视频号卡片后，可用 `wx-dlh redroid-save --card-date "${card_date:?}"` 只读核对缓存和画面，保存视频或整组图片与本地 OCR 文字。若已在开卡前一刻记下虚拟机的 Unix 纳秒时间，可加 `--opened-at-ns T`，优先比对从该时刻起更新的原图。前提、退出码和面板用法见 [Redroid 指南第 9 节](docs/redroid-m5.md#9-保存当前卡片)。

## 视频后处理：截屏 / 文字 / 总结

拿到可播放文件之后，一条命令走完三步，产物落在 `processed/<文件名>/`（不进版本库）：

```bash
wx-dlh process downloads/xxx.mp4              # 截屏 → OCR → 总结
wx-dlh process downloads/xxx.mp4 --no-summary # 只到文字，不调模型、不需要凭据
```

```text
processed/xxx/
├── shots.json              # 选了哪几帧、为什么选、当时的场景分
├── shot-001-t0.00s.jpg …   # 关键帧截屏
├── text.txt                # 去重后的 OCR 文字
├── text.json               # 每张截屏各读出什么，原始输出也留着
└── summary.md              # 总结、模型和截图数，非默认服务另列服务名和 token 用量
```

三步也能单独跑，产物互相复用 —— 改 prompt 重跑一次总结，不会重新截屏、重新 OCR：

```bash
wx-dlh shots <视频>                    # 只截屏
wx-dlh extract --check                 # 先看 OCR 能不能跑（缺哪个语言包）
wx-dlh extract <视频|目录>             # 只提文字
wx-dlh summarize <视频|目录>           # 只总结
wx-dlh summarize <目录> --dry-run      # 把请求体打出来看，不发请求
```

**截屏**时，`wx-dlh shots` 默认在第 0、1、2 秒各截一张，跳过超出画面范围的时刻（片长未知时片头只截第 0 秒）。片头截图计入 `--max-shots` 上限（默认 12 张）。接着按 ffmpeg 的场景分数挑选后续变化最大的画面，检测结果（含首帧）少于 `--min-shots` 时则在片头之后均匀取帧。如果只选到了片头，第 2 秒之后还有可截的画面且张数未达上限，程序会再截一张。优先选场景切换处，没有合适的切换点就取剩余画面的中点。指定 `--every` 则只按固定间隔截屏，不受张数上限限制。音频可能比画面长，因此程序会用 ffprobe 探测视频末帧，把截图时间限制在末帧及以前。`shots.json` 仍记录文件总时长。若视频流时长未知、探测失败、超时或读满 512 个包，就沿用原来的片长规则。此时仍可能截不到画面，命令会报错退出。

**文字提取先走 OCR 这条路**：视频号下载下来没有字幕流（字幕是烧进画面的），而实测样本本身就是一张文字卡片 —— 内容全在画面上，没有旁白。截屏已经有了，OCR 只是每张多调一次 `tesseract`，不下模型、不加 Python 依赖。同一张卡片跨帧重复的行会按相似度合并，但**数字不同就不算重复**（宁可留一条近似重复，也不能把金额、版本号删掉）。语音转写单独保存在 `transcript.txt` 和 `transcript.json`，不改 OCR 结果。

```bash
# 缺中文语言包时 extract --check 会把两种装法都告诉你
sudo pacman -S tesseract-data-chi_sim tesseract-data-eng     # Arch
wx-dlh extract <目录> --tessdata-dir ~/.local/share/tessdata # 不用 root 的那条路
```

#### 本地语音转写（可选）

对一条已能播放的本地视频运行 `wx-dlh transcribe VIDEO [--out DIR] [--redo]`。只做转写，不截屏、不做 OCR、不生成摘要。装好程序和模型后可离线使用，声音和文字都留在本机。跳过这步时，其他命令照常使用，无需安装转写工具或增加 Python 依赖。

在一台 16 GB 的 M5 Mac 上比较了三条视频，包括普通话口播和带背景音乐的片段。SenseVoice 更快，快速口播漏字较多。whisper.cpp 1.9.6 的 large-v3-turbo 自动语言模式在中英混说时比固定中文少漏英文，术语命中也多于 SenseVoice。术语命中是间接指标，没有人工标准答案。这台 Mac 每秒约处理 11 秒音频，峰值内存约 1 GB，其他平台未测。默认用 `whisper-cli`，自动识别语言（`auto`），4 线程。语音活动检测（VAD）始终开启，在 46 段无语音或接近无语音的样本中，出字的片段从 46 段降到 3 段。

**安装工具**。macOS 用 `brew install whisper.cpp`，Arch 用 `pacman -S whisper-cpp`。若缺少 `ffmpeg` 或 `ffprobe`，分别用 `brew install ffmpeg` 或 `pacman -S ffmpeg`。1.9.6 发布页没有现成的 Windows 程序，Windows 未测试。

**准备模型**。在自选的空目录手动下载主模型（约 547 MiB）和 VAD 模型（约 0.9 MiB）。程序不会自动下载。另请为临时的单声道 16 kHz PCM WAV 每分钟留约 1.9 MB 空间。

```sh
curl -fLO https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin
curl -fLO https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v5.1.2.bin
shasum -a 256 ggml-large-v3-turbo-q5_0.bin ggml-silero-v5.1.2.bin
```

Arch 也可用 `sha256sum` 核对这两个文件。逐项对照下面的 SHA-256，任一不符就停下。

```text
394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2  ggml-large-v3-turbo-q5_0.bin
29940d98d42b91fbd05ce489f3ecf7c72f0a42f027e4875919a28fb4c04ea2cf  ggml-silero-v5.1.2.bin
```

两项都匹配后，在模型目录执行以下命令。单独运行时也可把这两个绝对路径写到当前目录的 `.env`，进程环境优先。流水线只用进程导出的绝对路径。

```sh
export WX_DLH_WHISPER_MODEL="$PWD/ggml-large-v3-turbo-q5_0.bin"
export WX_DLH_WHISPER_VAD_MODEL="$PWD/ggml-silero-v5.1.2.bin"
```

回到视频所在项目目录，按需执行：

```sh
wx-dlh transcribe downloads/xxx.mp4
wx-dlh transcribe downloads/xxx.mp4 --out processed --redo
wx-dlh summarize downloads/xxx.mp4 --dry-run
```

`--out` 指定产物根目录，默认取 `WX_DLH_PROCESS_DIR` 或 `processed`。在其下的 `xxx/` 中，`transcript.txt` 每段一行，带毫秒起止时间，如 `[00:00:01.250 --> 00:00:03.500] 文字`。`transcript.json` 记录版本、输入指纹、请求和检测语言、语音判定及过滤后的分段。超过面板单文件上限 256 KiB 的文件仍保留本地全文，面板不显示。

无音轨时只需用 ffprobe 探测。对于有音轨的视频，程序按句比较字母和数字，忽略大小写与标点，连续重复至少三次就整组移除。剩下少于 16 个字母或数字（包括汉字）和无音轨一样，写入“没有识别到语音”和空分段，视为成功。这套规则能减少音乐误报，也可能漏掉真实极短句或滤掉正常重复，不能完全区分人声和音乐。

复用要求两份文件完整、时间和文字一致，且视频和两个模型的规范绝对路径、大小、纳秒修改时间、请求语言和过滤规则版本匹配。同名视频不能互用。原位换过内容而大小和修改时间均未变时，用 `--redo` 重做转写，流水线用 `--force` 开新一轮。请勿同时手动写同一目录。单写者下每份文件单独替换，第二份发布失败会回滚。两次替换之间的瞬时读取、断电和强杀不在保证范围内。FFmpeg 和 whisper-cli 各限时 600 秒，流水线的整步超时若先到则提前停止。Linux 和 macOS 上只清理没有自行脱离进程组的前台子树。

#### 总结

自选一个服务生成摘要时，`wx-dlh summarize` 和 `wx-dlh process` 会发送提示词、视频基本信息、去重后的 OCR 文字、有效的语音转写文字、所选截图和时标，不发送视频、音频或转写 JSON。**订阅 CLI 也会把这些资料交给所选服务，可能计费或消耗额度。** 只想在本地截屏和提取文字时，用 `process --no-summary` 跳过转写读取、模型配置、登录检查和总结。

`summarize` 可指定视频或已有 `shots.json` 的目录。它和 `process` 即使加 `--redo` 也不会启动转写。`summarize`、`process` 和流水线只读同目录中与视频匹配的转写，都需沿用转写时的两个模型变量。缺少任一变量就按没有转写处理，流水线可能再次生成摘要并收费。

`summarize --text FILE` 只读指定文字。缺少转写、转写无效或没有语音时，OCR 文字保持原格式和长度。有语音时，画面 OCR 和语音正文分栏，各取前 6,000 个字符（含内部换行），合计最多 12,000 个，不互借额度。十分钟口播约 4,500 字。此时即使 OCR 为空，`--max-images 0` 也能生成摘要，但空 OCR 仍会让 `extract` 和 `process` 退出 1。

先在仓库根目录用公开文字样本预览。下面的模型名是占位值，实际调用前请换成账户可用的模型。预览无需密钥或登录，不调用模型，也不写 `summary.md`。API 预览显示请求体，订阅预览显示服务、模型、标准输入和附图数量。图片数据会隐藏，文字仍可见，请勿公开私人资料的预览。

```bash
wx-dlh summarize --provider anthropic --model your-anthropic-model --text evals/summarize/m0-mac-duo/text.txt --dry-run
wx-dlh summarize --provider openai --model your-openai-model --text evals/summarize/m0-mac-duo/text.txt --dry-run
wx-dlh summarize --provider claude-cli --model your-claude-model --text evals/summarize/m0-mac-duo/text.txt --dry-run
wx-dlh summarize --provider codex-cli --model your-codex-model --text evals/summarize/m0-mac-duo/text.txt --dry-run
```

下面的命令会实际调用所选接口。确认基址和费用后再运行。它发送提示词、基本信息、去重文字和有效语音转写文字，不附图。

```bash
wx-dlh process downloads/xxx.mp4 --provider openai --model your-openai-model --max-images 0
```

**选择服务和模型**

每项设置依次取命令行参数、进程环境、当前目录的 `.env`、默认值。进程环境里的空值也会遮住文件中的同名值。先按 `--provider` 或 `WX_DLH_PROVIDER` 选服务，再读 `--model` 或该服务对应的变量。只填密钥或其他服务的模型不会切换服务。密钥只能通过环境或 `.env` 提供。

| 服务 | 模型变量 | 模型和登录方式 |
|---|---|---|
| `anthropic`（默认） | `WX_DLH_ANTHROPIC_MODEL` | 默认 `claude-opus-5`，使用 Anthropic Messages API |
| `openai` | `WX_DLH_OPENAI_MODEL` | 必填模型名，Azure v1 填部署名，使用兼容 Chat Completions 的 API |
| `claude-cli` | `WX_DLH_CLAUDE_CLI_MODEL` | 必填模型名，安装官方 Claude Code，本人在本机运行 `claude auth login` 选择 Claude 订阅 |
| `codex-cli` | `WX_DLH_CODEX_CLI_MODEL` | 必填模型名，安装官方 Codex CLI，本人在本机运行 `codex login` 选择 ChatGPT 登录 |

**凭据和费用**

- 默认服务使用 `ANTHROPIC_API_KEY`，按 Anthropic API 规则计费。原有 `ANTHROPIC_AUTH_TOKEN` 入口保留，同时设置时优先使用 API 密钥。**不要把 Claude 订阅的登录凭据填进 `ANTHROPIC_AUTH_TOKEN`。** [Claude Code 凭据使用说明](https://code.claude.com/docs/en/legal-and-compliance)要求通过官方流程登录，开发者不得收集、保存或中转 Claude.ai 凭据或会话令牌。
- 选择 `openai` 时设置 `OPENAI_API_KEY` 和模型名，用 `--openai-base-url` 或 `OPENAI_BASE_URL` 指定包含版本路径的基址，默认 `https://api.openai.com/v1`。只向你信任的地址发送密钥，服务商按 API 用量收费。Azure v1 的基址须包含 `/openai/v1`。
- [Claude 订阅调用](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan)和 [ChatGPT 登录的 Codex](https://learn.chatgpt.com/docs/auth)使用相应计划的额度。实际额度和额外用量规则以账户设置为准。密钥登录会走 API 计费。

**本项目的限制**

- 两个 API 都接受正整数 `--max-tokens`（默认 16000）。Anthropic 使用 `max_tokens`，仅它支持 `--effort`（默认 `medium`）。OpenAI 兼容接口默认使用 `max_completion_tokens`，只支持旧字段的服务加 `--openai-token-field max_tokens` 或设置 `WX_DLH_OPENAI_TOKEN_FIELD=max_tokens`。程序只发送一个上限字段，失败后不改字段重试。基址末尾会自动追加 `/chat/completions`。只接受 HTTPS，直连本机的 `localhost` 和回环 IP 可用 HTTP，不跟随重定向。
- 两种订阅入口都不接受 `--effort` 或 `--max-tokens`。程序只通过本机官方 CLI 检查已有登录，拒绝密钥登录和无法确认的状态。预检限时 10 秒，无法检查剩余额度或锁定账号，请勿中途切换。遇到额度错误立即停止，不切换到 API。模型调用默认限时 120 秒。Windows 下请让 `PATH` 指向官方可执行程序，程序会拒绝可能调用命令解释器的 `.cmd` 和 `.bat` 包装脚本。
- 登录检查和总结时，wx-dlh 都会把进程环境中已设置的 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY` 及其小写形式原样传给所选的订阅 CLI（`claude-cli` 或 `codex-cli`）。其他代理变量和仅写在 `.env` 里的代理设置不会传给 CLI。代理地址可能含密码，请勿公开。
- 在 Linux 和 macOS 上，主线程调用订阅 CLI 时收到 `SIGHUP` 或 `SIGTERM`，wx-dlh 会终止 CLI 和同进程组的子进程，回收 CLI 进程并删除临时目录和附图。原本已忽略的 `SIGHUP` 仍会被忽略。Windows 关闭窗口时不保证完成这些清理。
- 默认从全片均匀选最多 4 张截图，宽度最多 768 像素。用 `--max-images 0` 只发文字，适合不支持图片的模型。用 `--image-width 0` 保留原图尺寸。没有文字也没有可发送的截图时，只能预览。
- `summary.md` 保留原有的模型和截图数，`process` 还写入视频路径和文字来源。Anthropic 的文件格式不变，另外三种服务在模型行下方增加服务名、输入和输出 token 数。终端也会显示用量，缺失或无效的计数显示“未知”，实际为 0 时显示 0。输入用量只取服务返回的输入计数，Claude Code 从缓存读写的部分另计，所以显示的数字可能很小。拒答或截断会返回失败。Anthropic 仍会写入拒答提示，新服务失败及任何已识别的截断都不会覆盖旧总结。

**验证范围**

自动测试使用模拟响应和进程。两种订阅入口于 2026-12-29 在 Linux 上各用一段合成视频实测过一次，都读出了只在图中出现的短码：Claude Code 2.1.358（`sonnet`）和 Codex CLI 0.180.0（`gpt-6-luna`）。macOS、Windows 和其他版本尚未实测。Claude Code 使用安全模式并禁用工具，部分托管设置仍可能生效。Codex 使用空工作目录、只读沙箱并禁用搜索等功能，托管策略控制的 `unified_exec` 可能仍开启，不能保证所有工具都已关闭。版本不支持所需选项时会停止。兼容服务的真实图文调用尚未实测，等待负责人验证。

提示词在 `wx_dlh/summarize.py` 的 `SYSTEM_PROMPT`，公开样本和评判标准见 [总结评测](evals/summarize/README.md)。两个 API 都用标准库 `urllib`，无需额外的 Python 依赖。

### 可配置的后处理流水线

要按自己的顺序处理可播放的本地 MP4，可在 `~/.config/wx-dlh/workflows.toml` 保存下面的配置。Linux、macOS 和 Windows 都使用这个位置。若进程设置了 `XDG_CONFIG_HOME`，请用绝对路径，文件改放在其下的 `wx-dlh/workflows.toml`。只让机主写入配置和同级的 `workflows/`。不要使用链接，也不要把配置放进下载目录、产物目录或视频旁。程序不从当前目录搜索配置，写在 `.env` 里的 `XDG_CONFIG_HOME` 和 CA 路径都不能指定它。

这份示例只在本机截屏和提取文字。先装好前文所述的 FFmpeg、Tesseract 和语言包。原来的 `process` 仍按固定步骤运行，不读取流水线配置。

```toml
[pipelines.local]
on = []

[[pipelines.local.steps]]
name = "frames"
uses = "shots"

[[pipelines.local.steps]]
name = "ocr"
uses = "extract"
```

```bash
wx-dlh workflow local downloads/clip.mp4 --dry-run
wx-dlh workflow local downloads/clip.mp4
wx-dlh workflow local downloads/a.mp4 downloads/b.mp4
wx-dlh workflow local downloads/
wx-dlh workflow local downloads/clip.mp4 --force
```

首次预览会按顺序列出 `frames ocr`。预览只读快照，不锁定、不写文件、不启动程序。视频和产物目录的路径都要能用 UTF-8 表示。正式运行会等锁并重新读取进度。目标按给定顺序处理，同一路径只取第一次。目录按文件名排序，只取第一层的普通 MP4 文件，扩展名不分大小写，跳过链接和残片。

流水线和步骤名只用英文字母、数字、下划线和连字符，同一条流水线内步骤名不能重复。每步在 `uses` 和 `run` 中选一项。内置步骤有 `shots`、`extract`、`transcribe`、`summarize`、`obsidian`、`ds8t`，共用本轮产物，单独写 `summarize` 也会补齐截图和 OCR。**转写在本地完成。摘要会把提示词、视频基本信息、OCR 文字、有效语音转写文字和所选截图及时标发给所选服务，订阅 CLI 也一样，可能计费或消耗额度。** 先核对前文的服务设置和费用。子进程从程序目录启动，模型设置请通过进程环境提供。

要在摘要前加入本地语音转写，可把下面这段追加到同一份配置。这个示例只手动运行，先导出上文两项模型路径和所选摘要服务的设置。空 OCR 会让 `extract` 退出 1，如需继续可在该步加 `continue_on_error = true`，这一步仍计失败。

~~~toml
[pipelines.speech]
on = []

[[pipelines.speech.steps]]
name = "frames"
uses = "shots"

[[pipelines.speech.steps]]
name = "ocr"
uses = "extract"

[[pipelines.speech.steps]]
name = "voice"
uses = "transcribe"

[[pipelines.speech.steps]]
name = "summary"
uses = "summarize"
~~~

用 `wx-dlh workflow speech downloads/clip.mp4 --dry-run` 预览，确认发送范围和费用后去掉 `--dry-run` 执行。单独的 `transcribe` 步骤无需截图和 OCR，缺项时可单独运行 `wx-dlh transcribe VIDEO` 查看安装提示。摘要只复用本轮目录的有效转写。即使只配置了 `summarize`，新增、更换或移走有效转写也会使摘要及后续步骤重跑，完整的无语音结果也计入复用判断。

自定义步骤可写成 `run = ["/opt/my-tools/report", "--file={video}", "{out}"]`。第一项是机主信任的固定前台程序，其余每项是一个参数。`{video}` 和 `{out}` 分别替换为视频和本轮产物目录的绝对路径，只替换一次。标题、作者放在子进程环境变量 `WX_DLH_TITLE` 和 `WX_DLH_AUTHOR` 里，手动续跑和 `--force` 沿用该流水线为同一视频版本记录的标题和作者。没有记录时为空。程序直接启动，拒绝 shell、`env`、`busybox` 和批处理文件。不支持后台脱离或自行并发的命令。自定义程序能读取本机文件和环境，请先检查它是否外发数据或收费。

**自动运行默认关闭。** 只把要自动运行的流水线改为 `on = ["download"]`。改回 `on = []` 或省略这一行即可关闭。没有配置文件时，保存视频不会创建队列。开启后，用 `wx-dlh capture`、`wx-dlh download`、`wx-dlh redroid-save`、`wx-dlh redroid-run` 或通过来源检查的面板本页下载新保存一个符合条件的 MP4，入队并成功启动后台进程即可唤醒队列。流水线按配置顺序执行，保存方无需等锁或等待步骤完成。原始密文、已存卡片和图文不触发。面板先按上文的本页规则检查来源，无法核实时拒绝下载，也不排队。通过检查的重复请求在下载期间共用同一任务。

**进度和恢复**　产物默认放在 `processed/<视频 ID>/<流水线名>/<轮次>/<文件主名>/`，其中 `processed` 相对启动目录。续跑时请留在原目录，或始终将 `WX_DLH_PROCESS_DIR` 设为同一绝对路径。**换目录导致产物根目录改变时，已成功的步骤也会全部重做，摘要可能重复收费。**

视频 ID 来自规范绝对路径。配置文件旁的 `workflows/videos/<视频 ID>/state.json` 记录输入版本、产物目录、每步状态、UTC 时间、退出码和日志位置。每次尝试的日志在该视频目录下的 `logs/<运行 ID>/<序号>.log`。自动待办在 `workflows/queue/`，汇总在 `workflows/batches/`。这些文件可能含私人路径或文字，请留在本机。

每步默认限时 600 秒。`timeout` 可设为 1 到 86400 之间的整数秒。失败后默认跳过本视频的剩余步骤，下一视频照常处理。设置 `continue_on_error = true` 可继续执行，仍计为失败。手动处理一批视频时，轮到某个文件才发现它已移走，会列出文件名，计为失败后继续。全部成功或复用时退出码为 0，有失败为 1，输入或配置错误为 2。

排队失败时手动补跑。已排队但启动失败的任务留到下次有效唤醒。后台处理每条待办前都会检查整份 `workflows.toml`。配置损坏时，后台保留当前和后续待办，写入 `workflows/batches/blocked.log` 后退出，退出码为 1。此时新保存的视频不会入队。配置文件缺失、视频缺失或已替换时，后台会把对应待办记为失败并移除，继续处理下一条。

删除流水线、关闭自动运行或修改步骤只影响对应的流水线。新增流水线不处理旧待办。手动运行后，更早排队的待办会跳过同一视频版本的这条流水线，即使手动运行失败或中断。如果系统时间调早了，在时钟追上队列里最晚的待办时间前，再次保存同一版本也可能跳过这条流水线。

自动步骤继承持有运行锁的执行进程的环境，可能与保存视频时不同，包括 `PATH` 和模型服务选择（`WX_DLH_PROVIDER`）。需要固定程序位置时请写绝对路径。

手动汇总按视频统计成功、失败和整条复用。汇总时，终端和自动运行的批次日志会按顺序列出每个视频失败或中断的步骤及原因。批次日志还会写明跳过的原因。日志不含程序输出。要看输出，请先核对外部操作和费用，再单独运行失败步骤的命令，例如 `wx-dlh extract VIDEO`。

待办或对应的批次日志损坏时，待办改名为 `.invalid`，日志留在原处。其他视频继续处理。读写流水线记录时，如果磁盘已满或权限不足，后台会保留待办并停止，退出码为 1。手动运行会显示错误并停止，退出码为 2。两者都会把原因和已知的文件路径写入 `workflows/batches/blocked.log`。日志也写不进去时不会有新记录。预览不写日志。

在 Linux 和 macOS 上，步骤运行中按 Ctrl-C（`SIGINT`）会清理当前步骤，退出码为 130。收到 `SIGTERM` 或 `SIGHUP` 也会清理进程组，退出码分别为 143 和 129。启动时已忽略的 `SIGINT` 或 `SIGHUP` 仍会被忽略。Windows 上的流水线行为尚未实测。

无法确认步骤已结束，或 `workflows/active.json` 损坏、指向的状态文件缺失或损坏时，全部运行暂停。后台把原因写进 `workflows/batches/blocked.log`。按提示核对视频、状态文件和进程号。即使没有记下进程号，也要先确认该步骤及子进程都已结束。确认后删除 `workflows/active.json`，不要删除锁文件。状态文件完好时可直接重发手动命令。

修好配置、磁盘、权限或按上面的步骤安全处理 `workflows/active.json` 后，保留的待办要等下次有效唤醒才会按原顺序继续。改文件、预览、手动执行 `wx-dlh workflow`、面板「续跑」和「全部重跑」都不会排空自动队列。

损坏的 `state.json` 会留在原处。没有 `active.json` 指向它时，其他视频照常处理。要再处理这个视频，请先把损坏的 `state.json` 移走，再运行手动命令。**这条流水线的所有步骤都会重做，可能再次收费。标题和作者为空。**

失败或已中断的步骤不会自动重放。手动续跑前请核对外部操作，以免重复收费。成功且定义和所用参数相同的步骤会复用，缺少截图、文字或摘要时从相应步骤补跑。仅笔记缺失或过期时，只补写笔记，后面已成功的步骤仍复用。大小或纳秒修改时间变化会开启新一轮，两者都没变却换过内容时请用 `--force` 全部重做，旧轮次保留。

同一台机器、同一机主、同一配置根、本地文件系统上的手动和自动运行共用 `workflows/runner.lock`，每次只处理一个视频、一个步骤。连续保存时，`workflows/waiter.lock` 让最多一个自动进程等待运行锁。命令行和面板的手动请求直接等待运行锁，不受这个上限影响。**整机同时运行的 ffmpeg 进程最多 5 个**，还要计算流水线以外的任务。机主须为前台命令留出余量，无法确认时请关闭自动运行，只做预览。

#### 将摘要写入 Obsidian，把视频复制到 DS8T

两个归档步骤可独立使用，都保留本地 MP4。把下面的示例加到同一份 `workflows.toml`。`archive` 先生成摘要，再写笔记，最后复制视频。**实际运行摘要可能外发文字和截图并产生费用。** 只需复制时选 `copy`，不需要摘要、截图、OCR 或模型。两条流水线默认都不自动排队。

```toml
[pipelines.archive]
on = []

[[pipelines.archive.steps]]
name = "summarize"
uses = "summarize"

[[pipelines.archive.steps]]
name = "obsidian"
uses = "obsidian"

[[pipelines.archive.steps]]
name = "ds8t"
uses = "ds8t"

[pipelines.copy]
on = []

[[pipelines.copy.steps]]
name = "ds8t"
uses = "ds8t"
```

只给选用的步骤设置下表的进程环境变量。手动命令用调用进程的环境。自动运行由持锁的执行进程读取目标和 `PATH`，它可能和保存视频的进程不同。`.env`、网页、待办和视频旁的文件都不能设置归档目标。预览只检查本地输入和设置，不连接远端。归档目标未设置或设置有误时，面板显示该视频受阻，原因见 `workflows/batches/blocked.log`。

| 步骤 | 环境变量 | 要求 |
|---|---|---|
| `obsidian` | `WX_DLH_OBSIDIAN_VAULT` | 已有私人库的绝对路径，使用真实路径，逐级避开链接，末尾不要加 `/` |
| `obsidian` | `WX_DLH_OBSIDIAN_SUBDIR` | 库内已有相对子目录，可用中文、空格和 `/` 分层，不用空段、点段、盘符、反斜杠或链接 |
| `ds8t` | `WX_DLH_DS8T_HOST` | 机主 SSH 配置的别名，以 ASCII 字母或数字开头，后面还可用 `.`、`_` 和 `-` |
| `ds8t` | `WX_DLH_DS8T_DIR` | 远端已有的非链接绝对目录，每段以 ASCII 字母、数字或下划线开头，后面还可用 `.` 和 `-`，末尾不要加 `/` |

```bash
wx-dlh workflow archive VIDEO --dry-run
wx-dlh workflow archive VIDEO
wx-dlh workflow copy VIDEO
python -m wx_dlh obsidian VIDEO --out DIR
python -m wx_dlh ds8t VIDEO --out DIR
```

`VIDEO` 是本地可读、非链接的普通 MP4。单独调用时 `DIR` 是本轮产物根，笔记只读 `DIR/<视频主名>/summary.md`，包含生成信息，不调用模型。流水线内要先有本轮摘要。缺失、空白、链接或非 UTF-8 的摘要都会使笔记步骤失败。

**私人笔记**　笔记和远端视频都用本地完整视频的 SHA-256 命名，扩展名分别为 `.md` 和 `.mp4`。同内容共用一篇笔记，最后一次写入的本地位置生效。笔记含私人的 `file:` 绝对路径、校验值、标题、作者、来源、日期和日期依据。请检查库的同步范围。直接调用可用 `WX_DLH_TITLE`、`WX_DLH_AUTHOR`、`WX_DLH_SOURCE` 和 `WX_DLH_CARD_DATE` 提供文字，缺省标题和作者为空，来源为 `local`。抓取、面板和从记录下载记 `capture`，直接下载记 `download`。`Redroid` 的卡片日记 `card_day`，批量运行只记可能推定的月份 `YYYY-MM` 和 `card_month`。无卡片日期时用视频修改时间的 UTC 日 `file_mtime_utc`，不能据此判断发布日期。

笔记权限为 600，每次更新都会恢复这个权限。

手写内容请放在 `<!-- wx-dlh:end … -->` 结束标记的下一行起。保留文件首行、开始注释、生成区和结束标记。标记或校验有误时原件保留，请先手动整理。标题、作者和摘要中的代码围栏、Dataview 行内表达式、Templater 定界符和仿造标记会转为可读文字，其他插件语法不在保证范围。写入需支持按目录句柄逐级拒绝链接、同目录原子替换和独占建立文件名，不支持时会失败。

首次发布后中断不影响笔记的完整性，若每次更新都报 `note write failed`，请在停止写入后删除笔记子目录里残留的隐藏文件 `.wx-dlh-*.tmp`。

同一配置根的流水线排队执行。单独命令、Obsidian 编辑和跨机同步不受这把锁约束。写入前发现笔记已改会报 `note changed`，可在保存完成后重跑。请避开发布瞬间编辑或同步，最终复查到原子替换之间仍有竞争，未落盘的编辑也无法检测。

**复制前提**　机主须事先配置 SSH 账户、端口和密钥并核实主机身份。直接探测和 `rsync -e` 都用 `ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes`，不提示输入密码，不接受未知主机。两端需有兼容的 `rsync`，远端还需支持 shell 独占创建、`stat -c`、`sha256sum`、`ln -T` 非覆盖硬链接和 `rm`。不会建目标目录。建议把复制放在最后，并按文件大小设置整步 `timeout`。

远端视频权限为 600，只有 SSH 账户能读，媒体服务器使用其他账户时请自行调整权限。

机主已在 macOS 26.4.1 核对系统 `openrsync` 的版本和帮助，显示协议 29、兼容 rsync 2.6.9，列有 `--partial`、`--partial-dir`、`--append`、`--inplace`、`--ignore-existing`、`--timeout` 和 `--out-format`。Homebrew rsync 3.x 可能在 `PATH` 中优先，会自行转义远端文件名。这里用共同的 `--partial`、`--append` 和 `--timeout=60`，只传安全的 ASCII 目标名，不给目标参数嵌入引号，不依赖 `--append-verify`、`--protect-args` 或 `--secluded-args`。版本和选项核对不代表两端实测。

本轮产物目录里的传输记录只保存随机标识。中断后先检查对应暂存件的链接数、长度和已有部分的 SHA-256，再续传。暂存件已丢失或记录为空时，重跑会从头复制。传完核对完整 SHA-256，再独占建立成品名，最后重新校验成品。已有同内容成品免传，异内容、符号链接或不明暂存件会报冲突，保留原件。两机使用独立的本轮目录和暂存名，可能重复传输，不能覆盖对方的成品。不要跨机共用产物目录。恶意改动远端目录或底层存储故障不在保证范围。

已有同内容成品时，重跑只清理本轮记录对应且内容相同的暂存件。没传完的文件会保留。没有复制任务在运行时，可手动删除 NAS 上不再需要的 `.wx-dlh-*.part`。

报 `remote conflict` 时先看 NAS 上的 `校验值.mp4`。若内容不同，或是符号链接、目录等非普通文件，请核对后移走该项，删除暂存件无效。同内容硬链接无需移走。若暂存件冲突或校验不符，请停止复制，确认可丢弃后删除 NAS 上的 `.wx-dlh-校验值-标识.part` 和本轮产物目录里含同一标识的 `.ds8t-*` 记录。若记录损坏、读不出标识，删除这条以 `.ds8t-` 开头的记录只会让复制从头开始。

自动运行遇到归档配置错误时，有笔记或自定义步骤的流水线会保留标题和作者。笔记还会保留来源和卡片日期。手动补跑沿用同一视频版本的记录。

失败后先检查日志里的固定原因，修正连接、空间或笔记问题，保持视频版本、产物根、步骤和设置不变，再发同一条 `wx-dlh workflow NAME VIDEO`。不要加 `--force`，它会开新一轮，可能重新付费。失败不会自动重放。`ds8t reused` 表示复用先前成功记录，没有连接远端。若要重新校验远端，单独运行 `ds8t` 命令。

机主启用前请用一条允许保存的视频在真实库和 DS8T 各执行一次并重跑。只记录笔记内容、手写保留、无重复、两端校验相同和本地保留是否通过，不公开路径、主机、媒体或校验值。

## 目录

| 路径       | 说明                                                    |
|------------|---------------------------------------------------------|
| `wx_dlh/`  | Python 包：proxy / capture / keystream / decrypt / downloader / pipeline / server、CA 与信任库 ca / trust、平台边界 platforms、后处理 media / frames / extract / summarize / postprocess |
| `web/`     | 注入脚本与前端页面                                       |
| `docs/`    | 背景、开发计划、规格说明                                 |
| `tests/`   | pytest 测试                                              |
| `scripts/` | 给人手动执行的入口脚本                                   |
| `tools/`   | 辅助小工具，不属于交付包                                 |
| `evals/`   | 解码/提取/总结质量的固定样本与校验                        |
| `.claude/archived/` | 已退役的 skill 副本（`at-review-pr` / `at-refine-issue`），仅留档、不再加载，见下一节 |

详见 `docs/directory-guide.md`；智能体协作约定见 `AGENTS.md`。

## 开发流程 skill

开发流程 skill 来自 [gitmunk](https://github.com/amyteq/gitmunk) 的 `dev-skills` 插件，由每个人在用户级安装，本仓库的 `.claude/settings.json` 不再启用它（[安装说明](https://github.com/amyteq/gitmunk/blob/main/docs/install.md)）。`/dev-review-pr` 跑有界的 PR review/fix 循环，不会合并 PR；`/dev-refine-issue` 把一条已有 issue 改写成可派发的工单，不碰代码。Codex 需按安装说明在用户级安装，写作 `$dev-skills:dev-review-pr`、`$dev-skills:dev-refine-issue`。参数见各 skill 的 `SKILL.md`。

它们取代了仓库原先自带的 `at-review-pr` 与 `at-refine-issue`；旧副本原样留在 `.claude/archived/`，不再被加载（[amyteq/tt_tools#33](https://github.com/amyteq/tt_tools/issues/33)）。

## 参考

- 参考实现：https://github.com/harrysun2006/WeChatVideoDownloader（上游 lecepin/WeChatVideoDownloader，v2.x 起支持加密视频）
- keystream 模块（本项目已移植进 Python，这里留作黄金样本的来源）：[`electron/decrypt.js`](https://github.com/harrysun2006/WeChatVideoDownloader/blob/master/electron/decrypt.js)
- 项目介绍讨论：https://github.com/amyteq/at_wxclip/discussions/2
- 开发计划 issue：M0 https://github.com/amyteq/at_wxclip/issues/4 、M1 https://github.com/amyteq/at_wxclip/issues/8 、M3 https://github.com/amyteq/at_wxclip/issues/10

## 说明

仅用于下载本人 WeChat 客户端中已可正常播放的内容，供个人使用。不做付费/受限内容的 DRM 破解，不做他人账号的批量抓取，不再分发抓取到的媒体文件。

## 许可证

MIT，全文见仓库根目录的 `LICENSE`。
