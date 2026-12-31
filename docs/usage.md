# 命令行用法

安装步骤按系统分开写，见 [README 的方案表](../README.md#选择方案)。本文说明装好之后各命令的规则。示例里的 `.venv/bin/python -m wx_dlh` 是仓库里开发环境的写法，和 `wx-dlh` 是同一个命令。

`capture`、`proxy`、`download` 和 `serve` 都从当前目录找 `captures/` 和 `downloads/`，请固定在同一个文件夹里运行，或用 `WX_DLH_CAPTURE_DIR`、`WX_DLH_DOWNLOAD_DIR` 指定位置。

## 安装向导

`wx-dlh setup --check` 只读检查本机，按 [README](../README.md#选择方案) 的编号列六种方案、各自缺项和以往验证范围。直接运行 `wx-dlh setup` 才会在终端里询问一次方案编号。输入或输出不是终端时，只检查并提示重跑。试用 `wx-dlh setup --lang zh` 或 `wx-dlh setup --check --lang en` 可切换提示语言。默认按系统界面语言选择，中文地区和文字变体一律显示简体中文，其他语言或无法识别时显示英文。指定语言保留原始探测结论。

检查只取本地系统信息、程序和插件版本及标准安装位置的微信状态。Linux 只认 Flatpak 版。两个默认端口 8899、8080 各在 IPv4 回环地址上尝试绑定一次，随即关闭。只反映当时状态。检查不读取项目配置、微信数据或证书库，不连 Docker 引擎，不启动服务，不下载。报告省略本机路径、地址、设备标识、命令原始输出和异常文本。WSL 内无法确认 Windows 宿主条件，请改在 Windows PowerShell 检查。

“可以用”表示列出的条件齐备。登录、网络、授权和实际启动仍待本人验证。只有 Mac 原生方案允许向导执行 `wx-dlh ca --install`，第一次生成和信任分别征求同意，只有 `y` 或 `yes` 才同意。Windows 机器根库和 Linux 可选系统锚由本人按提示手动处理，回到普通终端确认后读回。Linux 系统信任对 Flatpak 无效。读回核对同一证书，重跑时跳过已核实的步骤。文件残缺、目录重定向、状态不符或无法核实时停下，请手动核对。向导不自动回滚，不保存进度。

Docker、Flatpak 和微信操作只给说明。Redroid 只看 Apple M5 机型并指向指南。请本人登录，系统代理保持原样。Mac 和 Windows 在登录窗口齿轮设置和关闭微信代理，登录后没有此项。Linux Flatpak 在「设置 → 通用设置 → 网络代理」操作，之后重启微信。容器内的微信按指南在登录窗口设置并先完成扫码前检查。

| 退出码 | 含义 |
|---|---|
| 0 | 已完成检查（可有缺项或未知）或已给出引导，手动步骤仍待本人处理 |
| 1 | 拒绝、空答、中途输入结束、方案不可用、命令或读回失败 |
| 2 | 命令用法错误或非空方案编号非法 |
| 130 | 按 Ctrl-C 中断 |

## 信任 CA

```bash
.venv/bin/python -m wx_dlh ca             # 生成本地 CA，打印指纹，列出这台机器有哪些信任库
.venv/bin/python -m wx_dlh ca --install   # 装进探测到的信任库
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

## 抓取并下载

装好 CA 后，运行 `wx-dlh capture` 即可启动代理，无需另开 `wx-dlh proxy`。默认下载并解密第一个文件后，`capture` 会自动停止代理，文件保存在 `downloads/`。

`capture` 只把成功下载的文件计入 `--count`。下载失败后，代理会继续等待，只有收到新的抓取事件才会重试。网络中断时，请先检查连接，恢复后在 `capture` 运行期间尝试重播这条视频。微信预加载视频时，抓到的链接和密钥可能分别来自两次播放。如果提示链接和密钥可能不匹配，或链接可能已过期，也可以尝试重播。微信不一定会再次上报。只要本次运行有过下载失败，即使后来成功，退出码仍为 1。

```bash
.venv/bin/python -m wx_dlh capture           # 起代理 → 注入 → 抓 key → 下载 → 解密
.venv/bin/python -m wx_dlh capture --count 3 --max-size 200m --wait 120
```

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

实测 `file_size` 从 3.8 MB 到 585 MB 不等。下载时程序分块读写并显示进度，无需将整个文件读入内存。解密下载通过前缀比对后才会续传，密钥流从 `.part` 已有的字节数对应的位置接上。

## 出站代理

**媒体下载默认直连 CDN。** 手动下载（`download`）、自动下载（`capture`）和面板下载（`serve`）共用这条规则。WeChat 使用的抓取代理负责获取 URL 和 `decode_key`，下载器不会自动使用它。进程环境里的 `WX_DLH_OUTBOUND_PROXY` 未设置或为空时，下载器忽略系统代理和 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`（含小写形式）。

需要出站代理时，把 `WX_DLH_OUTBOUND_PROXY` 设为 HTTP 代理地址。HTTP 和 HTTPS 下载都使用这个代理，匹配 `NO_PROXY` 或 `no_proxy` 的目标仍直连。原生安装时，单写进 `.env` 不生效，请只给需要代理的 `download`、`capture` 或 `serve` 进程传入变量，例如在 Bash 中运行 `WX_DLH_OUTBOUND_PROXY=http://proxy.example:3128 wx-dlh download --from-capture`。

在 macOS 和 Windows 上，`urllib` 发现非空的 `*_PROXY` 环境变量后就不再读取系统代理。如果在整个 shell 中导出 `WX_DLH_OUTBOUND_PROXY`，随后运行的 `process` 和 `summarize` 发出的模型请求可能因此改为直连。

用 Docker 时，Compose 会把 shell 环境或 `.env` 中的设置传进容器，详见 [Docker 配置](docker.md#配置)。

## 从 wxclip 升级

- 重新 `make setup`，命令变成 `wx-dlh`（或 `python -m wx_dlh`）。
- CA 不用重新生成、也不用重新信任：第一次跑 `wx-dlh ca` / `proxy` / `capture` 时，`~/.config/wxclip/ca` 会被原样搬到 `~/.config/wx-dlh/ca`（同一对文件、同一把私钥），终端里会提示一行；旧路径留一个指向新目录的软链接，切回旧版本的 checkout 也还是同一张 CA。
- 环境变量前缀从 `WXCLIP_` 改成 `WX_DLH_`，`.env` 里的要跟着改（模板见 `.env.example`）；旧名字不再读取。
- Linux webview 的 shim：已有的 flatpak override 不受影响、照常工作；想换成新名字（`~/.var/app/<app-id>/.wx-dlh/`、`WX_DLH_APPEX_FLAGS`）就重跑一次 `scripts/run-wechat-proxied.sh --persist`。
