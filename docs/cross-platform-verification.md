# 跨平台验证手册（Windows / macOS）

对应 issue [#11](https://github.com/amyteq/at_wxclip/issues/11)。

`wx-dlh` 里会动字节的部分已经是跨平台的：`keystream`、`decrypt`、`downloader`、`pipeline`、`server`、`web/inject.js`、`web/worker-hook.js`，以及代理本身。**只有两件事不是**：

| | 问题 | Linux 上的答案 |
|---|---|---|
| 路由 | 怎么让本机 WeChat 的流量到达我们的代理 | 应用内代理设置（主进程）+ `flatpak override --env=http_proxy=…`（webview） |
| 信任 | 怎么让它接受我们这张 CA | NSS 库（主进程）+ `--ignore-certificate-errors-spki-list`（webview，装 CA 无效） |

原生安装请看 [Windows](#windows) 或 [macOS](#macos) 的操作步骤。两个平台都在微信内手动设置代理，无需修改系统代理。1.0.0 不提供自动设置代理的功能。设置完成后，按下面的清单逐项验证。

## 为什么要看客户端侧的证据

M0 在 Linux 上的教训：`update-ca-trust` 成功、`certutil` 成功、证书确实躺在那个路径上，客户端照样报 `tls alert certificate unknown`。真正的原因要到进程的 `/proc/<pid>/maps` 里才照得出来（Flatpak 沙箱不挂载 `$HOME/.pki`；webview 的根证书编译在 `WeChatAppEx` 二进制里）。

即使每条命令的退出码都是 0，也要看**客户端侧的证据**，才能确认微信是否使用了代理、是否信任本地 CA。

## 四道关，按顺序验，不要合并

四道关正好对应 `wx-dlh proxy` 已经在写的日志，所以不需要额外工具，跑起来看文件就行。**一次只推进一关**：合并着验，失败时分不清是哪一层坏的（Linux 第一轮就是这样白烧了一轮）。

装 CA 前先按主机名看第 1 关。`kind=tls_failed_client` 表示 TLS 握手中断，即使没有 `path` 也能说明请求到了代理。单凭这条记录无法判断客户端类型或中断原因。装好 CA、重启微信后再打开视频号，四关和最后的播放结果都看这一次。

**先选表，第 2 到第 4 关都用这张表。第 2 关再看目标主机是否恢复。** 只读重启微信后这次打开视频号时追加到 `captures/traffic-*.jsonl` 的记录，按行序看。旧日志若把 `host` 写成 `('res.wx.qq.com', 443)`，就按元组里的域名 `res.wx.qq.com` 归组。

- 网页表的目标主机是 `channels.weixin.qq.com`。本次该主机返回过 `text/html`（可带字符集）就用网页表，即使同时看到了 liteapp 的解密脚本。
- 本次 `channels.weixin.qq.com` 没有返回 HTML 时，用 liteapp 表，目标主机是 `res.wx.qq.com`。有符合 liteapp 表第 2 关的脚本响应，就在登记表里填 liteapp。网页主机的中断不影响 liteapp 的通过结论，脚本响应也不能证明网页主机已恢复。

目标主机没有握手中断时，找到一条符合所选表第 2 关的响应就通过。目标主机有过中断时，在它**最后一次中断后**找到合格响应就通过，否则失败，请检查微信是否信任代理的 CA。成功后又中断，仍需新的合格响应。其他主机或另一次打开视频号时的响应都不算。

两张表都没有合格响应时，只要 `channels.weixin.qq.com` 有握手中断，第 2 关也判失败，请检查 CA 信任。既不符合通过条件也不符合失败条件时，证据不足，不判通过。

| # | 关 | 怎么看 | 什么算过 |
|---|---|--------|----------|
| 1 | **路由** | `captures/traffic-*.jsonl` | 出现 `channels.weixin.qq.com` 的条目。只看到头像、mmtls 那些 host = 主进程进来了、webview 没进来 |
| 2 | **信任** | 本次 `traffic-*.jsonl`，如 `channels.weixin.qq.com` 有中断，只看它最后一次中断之后的行 | 同一行有 `kind=flow`、`host=channels.weixin.qq.com`、`status=200`，且 `content_type` 为 `text/html`（可带字符集） |
| 3 | **注入** | `captures/captures-*.jsonl` | 有 `kind` 为 `hook` 的事件，且它的 `payload.has_invoke` 是 `true`（= `WeixinJSBridge.invoke` 真的被包上了）。别拿 `probe` 判这一关，见纪律 4 |
| 4 | **抓取** | 同上 | 有 `capture` 事件，带 `decode_key` |

网页主机最后一次中断后收到上述 HTML 响应就通过。非 HTML 响应不能证明网页已恢复。启用页面保存时，再到 `captures/pages/*.html` 核对本次保存的原始页面。旧文件不能代替本次日志。

### liteapp 客户端换一套判据

有的客户端（如 macOS 微信 4.2.1）用微信自带的本地包（liteapp）打开视频号。页面本身不经过代理，也没有 `WeixinJSBridge`。代理会在 `res.wx.qq.com` 返回的解密脚本前面加上 `web/worker-hook.js`。

| # | 关 | 怎么看 | 什么算过 |
|---|---|--------|----------|
| 1 | **路由** | `captures/traffic-*.jsonl` | 打开视频号后出现 `res.wx.qq.com` 或 `channels.weixin.qq.com` 的条目，`tls_failed_client` 也算 |
| 2 | **信任** | 本次 `traffic-*.jsonl`，如 `res.wx.qq.com` 有中断，只看它最后一次中断之后的行 | 同一行有 `kind=flow`、`host=res.wx.qq.com`、`status=200`、`injected=true`，且 `path` 去掉查询串后以 `/decrypt-video-core/<版本号>/worker_release.js` 结尾。版本号须为一个非空路径段 |
| 3 | **注入** | `captures/captures-*.jsonl` | 有 `kind` 为 `probe` 的事件，`payload.worker` 是 `true`，`page_url` 是 `worker:blob:`（= 改写后的脚本真的跑了，也回传得回来）。纪律 4 说的是网页里的 `probe`，不管这一条 |
| 4 | **抓取** | 同上 | 有 `api` 为 `decrypt-worker:CUT` 的 `capture` 事件，带链接和 `decode_key` |

按 liteapp 表判断时，即使 `res.wx.qq.com` 连续中断两次，只要该主机最后一次中断后有一条合格的脚本响应就通过。无关脚本的 200、解密脚本的 304 或 `injected=false` 都不能证明已恢复。

看这些记录时注意：

- 微信会预加载，没点开的视频也会被抓到；记录里没有标题和作者，文件名是 `video-<摘要>.mp4`。要拿画面核对是哪一条，别默认第 0 条。
- 反过来，微信只预加载、你没点开的视频，也可能没有抓取记录。2026-12-27 在 Windows 上没抓到的视频都只请求了开头两次，其中一条后来点开就抓到了（#55）。所以要用点开过的视频判断有没有漏抓。
- 每次打开视频号会起好几个 Worker，各发一条 `probe`，条数多不是问题。
- 重启 `wx-dlh proxy` 或 `wx-dlh capture` 后，关掉视频号再打开。每个 Worker 只在启动时发一次 `probe`，同一个视频也只报一次。
- 每条 `capture` 只有一个视频，所以 `wx-dlh capture --index` 大于 0 时抓不到它们；`wx-dlh download --from-capture --index` 数的是整份日志，不受影响。

### 收尾

两种客户端都在四关通过后下载这次抓到的视频。先列出视频和序号，序号从 0 开始，再把第二条命令中的 `0` 换成目标视频的序号。liteapp 抓到的视频没有标题，下载后要看画面核对。下载命令打印的是相对路径，从运行命令的目录算起。

```sh
wx-dlh download --list
wx-dlh download --from-capture --index 0
```

Windows 上，[Gyan 的 FFmpeg Essentials Build](https://www.gyan.dev/ffmpeg/builds/) 包含 `ffprobe`。在 PowerShell 中运行 `ffprobe -version`，能看到版本号就跳过安装。若找不到 `ffprobe` 且已有 WinGet，运行下面的命令。

```powershell
winget install "FFmpeg (Essentials Build)"
```

安装后重新打开 PowerShell，运行 `ffprobe -version`，确认能看到版本号。

在 Windows 和 macOS 上都用 `ffprobe` 检查下载的文件。把示例路径换成实际文件的完整路径，路径含空格时保留引号。

```sh
ffprobe "downloads/示例 视频.mp4"
```

核对输出中的视频编码为 H.264（`h264`）、音频编码为 AAC（`aac`），再用播放器打开同一个文件，确认能正常播放。

### 四条判定纪律

1. **命令成功不算过。** 每一关都要有客户端侧的证据（上表右列），不要拿命令退出码交差。
2. **改完信任库要重启 WeChat。** 证书库是启动时读的；不重启就看到的失败是假失败。
3. **别信标记文件。** 参考实现装完证书写一个 `installed.lock`，之后只查这个文件在不在（`cert.js` 的 `checkCertInstalled`），**从不回头查证书是不是真在库里**。人手把证书删了、或者当初压根没装进去，它都认为装好了。我们要落地的话，装完必须回查一次真库 —— `wx-dlh ca --install`（#28）和它的 shell 版 `scripts/trust-ca.sh`（#23）都是这么做的。但库里查得到只说明装上了，不说明 WeChat 认它，那是第 2 关要回答的。
4. **`probe` 不是第 3 关的判据。** `probe` 只在注入脚本装完钩子那一刻发一次（`web/inject.js` 末尾的 `install()` 之后），里面的 `has_bridge` / `hooked` 记的是**那一刻**的状态。客户端晚一步才给 `window.WeixinJSBridge` 赋值的话，这唯一一条 `probe` 两个字段都是 `false`，之后真包上了也只补一条 `hook` 事件、不会再发一条 `probe` —— 照着 `probe` 判就记下一个假失败。反过来，`hook()` 里 `state.hooked` 是无条件置 `true` 的（`invoke` 不是函数时也照置，只是不包），所以 `hooked: true` 也不等于 invoke 包上了。两头都能答的只有 `hook` 事件里的 `has_invoke`。`probe` 仍然要看，但它回答的是另一个问题：这一帧里脚本到底跑没跑（连一条 `probe` 都没有 = 注入没落地，回头看第 2 关，别在第 3 关上耗）。

## Windows

### 在 Windows 版微信中手动设置代理

首次逐关验证时，先运行下面两条命令。日常抓取时，若 CA 已就绪，运行 `wx-dlh capture` 即可启动代理，按第 1 步登录后直接播放，代理停止后按第 4 步关闭微信内的代理。

```powershell
python -m wx_dlh ca            # 生成 CA，打印路径与指纹
python -m wx_dlh proxy         # 另开一个终端，让它一直跑
```

1. 等代理启动后，右键单击系统托盘中的微信图标，选择「退出」，然后重新打开微信。在登录窗口打开设置，选择 HTTP 代理，填写地址 `127.0.0.1` 和端口 `8899`，再登录。无需修改 Windows 系统代理。
2. 若尚未安装 CA，先进入视频号检查第 1 关，再安装 CA。改动信任库后，按同样的方式退出并重新打开微信，在登录窗口确认代理设置后再登录。`wx-dlh ca --install` 默认装入 `CurrentUser\Root`，这个位置未测过。实测时证书在 `LocalMachine\Root`。要装到那里，请在管理员终端运行 `wx-dlh ca --install --system`。
3. 进入视频号，按上面的清单检查第 1、2 关。播放一条视频，再检查第 3、4 关。
4. 代理停止后，从系统托盘退出微信，重新打开微信。在登录窗口打开设置，关闭代理，再登录。

可以在 PowerShell、cmd 或 WSL 中安装证书。本机没装 wx-dlh 时，可在 Git Bash、MSYS2、Cygwin 或 WSL 中用 `scripts/trust-ca.sh`，参数相同。

**Windows 原生安装已验证，WSL 未验证。** 在 WSL 里运行时，微信的网络设置和证书库都在 Windows 宿主机上。`wx-dlh proxy` 和 `capture` 会显示 `Windows host (from WSL)` 并提示未验证。四道关的证据仍看 WSL 里代理写出的 `captures/`。

### Windows 参考实现的历史做法

以下记录来自 2026-09-13 对 `harrysun2006/WeChatVideoDownloader` master 分支 `electron/{setProxy,cert,const,proxyServer}.js` 的核对。使用 wx-dlh 无需写注册表。

**代理设置**（`setProxy.js`）—— 通过 npm 包 `regedit`（走 VBS，`REGEDIT_VBS_PATH`）写注册表：

```
HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings
    ProxyServer   REG_SZ      <host>:<port>
    ProxyEnable   REG_DWORD   1
```

撤销时**只把 `ProxyEnable` 写 0**，`ProxyServer` 留在原地。没有写 `ProxyOverride`，也**没有调 `InternetSetOption(INTERNET_OPTION_SETTINGS_CHANGED)`** 去通知已经跑着的进程。

注意这条分支是 `else`：`process.platform === 'darwin'` 之外一律写注册表，所以在 Linux 上跑它会去写注册表 ——「参考实现没有 Linux 分支」说的就是这个。

**证书安装**（`cert.js`）—— `spawn.sync(public/w_c.exe, ['-c', '-add', <cert>, '-s', 'root'])`，判定是 stdout 里出现 `Succeeded`。这组参数是 `certmgr.exe` 的形状，`-s root` 指**当前用户**的 Root 存储（不是 `-s -r localMachine root`），所以不需要管理员权限。成功后 `touch` `~/.wechat-video-downloader/installed.lock`。

**另外**：`proxyServer.js` 在 `win32` 上把 `OPENSSL_BIN` / `OPENSSL_CONF` 指向自带的 `public/openssl/openssl.exe`。那是 `hoxy` 现生成 CA 用的，我们用 mitmproxy 自己管 CA，这条不需要。

### Windows 复测问题

[Windows 实测记录](project-background.md#windows-客户端)显示，在那台 Windows 11 电脑上，只在微信 4.1.15.12 内设置代理，视频号请求就经过了代理。

1. **应用内代理对微信主进程生效吗？** 从托盘退出并重新打开微信后，主进程的请求有没有到达代理？
2. **换机器或微信版本后，视频号的请求仍经过代理吗？** 只看到主进程的请求还不够，按第 1 关检查视频号的流量。
3. **视频号 webview 是什么内核？** Windows 上用的是 XWeb / RadiumWMPF 还是系统 WebView2？
4. **webview 查不查系统信任库？** 这次 Windows 实测将证书装入 `LocalMachine\Root` 后，代理能解密视频号的 HTTPS 请求。未核对 webview 是否直接查询系统信任库，也没测过只装入默认的 `CurrentUser\Root` 是否够用。
5. **mmtls 的 host 是哪一半？** Linux 上是 `*.wechat.com`，参考实现按的是 `*.weixin.qq.com`。代理默认不 MITM `(long|short|minorshort|dns).(wechat.com|weixin.qq.com)`，两边都盖住了，但 `captures/traffic-*.jsonl` 里 host 异常稀少的话要回头看这条（`--ignore-host` 可改）。
6. **回传字段有变化吗？** 这次 liteapp 抓取的 `err_msg` 为空，`decode_key` 是 9–10 位十进制字符串。[实测版本的脚本](https://github.com/amyteq/at_wxclip/blob/f6aa298b77850d08a046f54f649581a25aa808be/web/worker-hook.js)把 `probe` 的 `worker` 固定为 `true`，把 `capture` 的 api 名固定为 `decrypt-worker:CUT`。复测时核对这些字段，把脱敏样本放进 `evals/`。

## macOS

### 在 macOS 版微信中手动设置代理

**macOS 原生安装已验证。** 微信 4.2.1 的代理入口只在登录窗口的设置齿轮里，登录后的「设置 → 通用」没有此项。无需修改 macOS 系统代理。

首次逐关验证时，先运行下面两条命令。日常抓取时，若 CA 已就绪，运行 `wx-dlh capture` 即可启动代理，按第 1 步登录后直接播放，代理停止后按第 4 步关闭微信内的代理。

```bash
python -m wx_dlh ca            # 生成 CA，打印路径与指纹
python -m wx_dlh proxy         # 另开一个终端，让它一直跑
```

1. 等代理启动后，按 ⌘Q 完全退出微信，重新打开微信。在登录窗口点击设置齿轮，选择 HTTP 代理，填写地址 `127.0.0.1` 和端口 `8899`，再登录。
2. 若尚未安装 CA，先进入视频号检查第 1 关，再运行 `wx-dlh ca --install`。改动信任库后，按 ⌘Q 完全退出微信，重新打开微信，在登录窗口确认代理设置后再登录。
3. 进入视频号，按上面的清单检查第 1、2 关。播放一条视频，再检查第 3、4 关。
4. 代理停止后，按 ⌘Q 完全退出微信，重新打开微信。在登录窗口点击设置齿轮，关闭代理，再登录。

`wx-dlh ca --install` 默认或指定 `--keychain` 时只选登录钥匙串，`--system` 只选系统钥匙串，`--all` 选两处。本机没装 wx-dlh 时，可用 `scripts/trust-ca.sh`，参数相同。

[#11 复测](https://github.com/amyteq/at_wxclip/issues/11#issuecomment-8131564470)开始前，登录钥匙串和系统钥匙串都已信任同一张测试证书。此次未验证安装命令，也未单独测试任一钥匙串，无法据此判断是否必须同时信任两处。

### macOS 参考实现的历史做法

以下记录来自 2026-09-13 对参考实现源码的核对。使用 wx-dlh 无需运行 `networksetup`。

**代理设置**（`setProxy.js`）：

1. `networksetup -listallnetworkservices` 列出所有网络服务；
2. 逐个用 `networksetup getinfo "<服务名>" | grep "^IP address:\s\d"` 筛掉没有 IP 的（原文照抄，这一行有两处毛病，见下）；
3. 对筛出来的每一个：`networksetup -setsecurewebproxy "<服务名>" <host> <port>`。

撤销是 `networksetup -setsecurewebproxystate "<服务名>" off`。

**三处值得先盯一眼**，后两处在同一行命令上：

- **只设了 `-setsecurewebproxy`（HTTPS），没设 `-setwebproxy`（HTTP）。** 视频号页面是 HTTPS，所以够用；但 `wx-dlh` 的 `/__wx-dlh/*` 也走同源 HTTPS，一致，问题不大 —— 记一笔，别当成遗漏改掉。
- **`getinfo` 少了连字符。** `networksetup(8)` 的子命令写法是 `-getinfo`，Apple 自己的示例也是 `networksetup -getinfo "Wi-Fi"`；不带连字符的 `getinfo` 不是子命令，按手册的说法 `networksetup` 只会吐用法说明，`IP address:` 那几行根本不会出现。
- **那条 `grep` 里 `\s` 和 `\d` 两个转义都不是 POSIX BRE。** POSIX BRE 两个都没定义；GNU grep 把 `\s` 当扩展认（等于 `[[:space:]]`），`\d` 不认（告 `stray \ before d`，按字面 `d` 匹配，那是 PCRE 的写法，要 `-P`）。macOS 自带的 grep 认不认 `\s` 要上机确认：按 Apple 公开的 grep 源码（`apple-oss-distributions/grep` 的 `dfa.c`）只特判 `\w`/`\W` 一类，认不出来的转义落到字面字符那条路上，照这个读法 `\s` 在那里只匹配字母 `s`，筛子照样空。**所以修的时候别只换 `\d`** —— 按下面对照组那一行写（`-getinfo` + `grep -E '^IP address: [0-9]'`，字面空格 + 字符类），两个转义一起消掉。

这条管道取 `grep` 的退出码。上述两种错误都可能让参考实现筛不出网络服务，导致 `setProxy` 报 `no network`。下面的对照示例只用于分析参考实现，微信内设置代理时无需执行。

```bash
networksetup -listallnetworkservices                                             # 先确认服务名真叫 Wi-Fi
networksetup getinfo "Wi-Fi" | grep "^IP address:\s\d"      ; echo "upstream=$?" # 参考实现原样
networksetup -getinfo "Wi-Fi" | grep -E '^IP address: [0-9]' ; echo "control=$?" # 对照组：带连字符 + ERE
```

如果 `upstream` 非 0 而 `control` 为 0，说明参考实现漏掉了这个网络服务。两者都非 0 时，还可能是服务名不匹配或该服务没有 IP。这些结果都不能用来判断微信内的代理设置是否生效。

**证书安装**（`cert.js`）—— **它不装**。macOS 分支把一条命令写进剪贴板、弹个窗让人自己粘到终端跑，然后函数 `reject()`：

```bash
sudo security add-trusted-cert -d -r trustRoot \
  -k /Library/Keychains/System.keychain "<证书路径>"
```

`-d` 加到 admin domain、`-k` 指系统钥匙串、`-r trustRoot` 作为根证书信任，要 sudo。参考实现选择让人手动跑，多半就是因为这一步要密码 —— 我们要落地的话也别想着替用户输密码，把命令打出来、装完回查一次更诚实。

#### 当时针对系统代理提出的问题

1. **系统代理对 WeChat 主进程生效吗？**（第 1 关）macOS 的 `networksetup` 设的是系统级 HTTP 代理，一般 CFNetwork 的应用都认，但 WeChat 自己的网络栈认不认要实测。
2. **视频号走不走系统代理？** 只看到主进程的流量还不够。第 1 关看有没有 `channels.weixin.qq.com` 的条目，liteapp 也可以看 `res.wx.qq.com`。这两个主机的 `tls_failed_client` 都算请求到了代理。

### macOS 复测问题

[机主在 `18eed27` 上的复测](project-background.md#macos-客户端)覆盖 macOS 26.4.1（Apple M5，arm64）和微信 4.2.1，未比较 Intel 机型。

1. **微信主进程也走代理吗？** 主进程的路由和信任均未核对。
2. **视频号的请求到达代理了吗？** 只在微信内设置 HTTP 代理就收到了 liteapp 的请求。`res.wx.qq.com` 没有握手中断，`worker_release.js` 有 7 次带钩子的 200 响应。另一个视频 CDN 主机中断过 1 次，随后同一主机恢复响应。
3. **webview 查哪个钥匙串？** 未核对。两处都已信任同一张证书，单独使用任一处的效果仍未知。
4. **回传了什么？** 解密 Worker 回传 6 条 `probe`，抓到 6 条 `decrypt-worker:CUT` 记录，均无标题。`err_msg` 为空，`decode_key` 是 8 至 10 位十进制字符串。
5. **如何判断漏抓？** 机主播放了 3 条，抓到 6 条。另有 13 条视频各只有 1 或 2 次请求经过代理，没有抓取记录。微信会预加载，需逐条核对播放过的视频。

## 验完之后往代码里落什么

顺序是**先改事实，再写代码**：

1. **`docs/project-background.md`** —— 把结论写进对应平台那一节（已经开好位置，和 Linux 那节并列）。这是最重要的一步：协议与客户端行为的结论是这个项目最贵的资产，代码是它的附属品。
2. **`wx_dlh/platforms.py`** —— 将已验证平台的 `HostSupport` 设为 `verified=True`，用 `routing` 和 `trust` 记录实测条件。Linux、Windows 和 macOS 的原生安装均已验证，WSL 仍单独提示未验证。
3. **代理设置**沿用微信内的手动步骤，1.0.0 不提供自动配置。今后若支持自动设置，必须做到**可撤销**（用 `--unset` 清除所设的全部代理值）和**不静默**（每一步都打印实际执行的命令和结果）。
4. **`docs/M0-runbook.md` 的同级文档** —— 该平台的操作步骤，按实际跑通的顺序写。
5. **本文件** —— 把该平台从「待验」挪到「已验」，问题清单换成结论。

## 结论登记

下表记录原生安装的结果，详见 [Windows 实测](project-background.md#windows-客户端)和 [macOS 复测](project-background.md#macos-客户端)。这次 macOS 原生复测未覆盖 [#68 的旧链接自动恢复](https://github.com/amyteq/at_wxclip/issues/68)或 [#53 的容器代理](https://github.com/amyteq/at_wxclip/issues/53)。

| | Windows | macOS |
|---|---|---|
| 验证日期 / 验证人 | 2026-12-27，机主操作微信 | 2026-12-27（UTC），机主操作微信，原生 `wx-dlh capture`（`18eed27`） |
| WeChat 版本 | 4.1.15.12 | 4.2.1 |
| OS 版本（含架构） | Windows 11 Pro 10.0.26100，x64 | macOS 26.4.1，Apple M5，arm64 |
| 1 路由：主进程 | 未核对 | 未核对 |
| 1 路由：webview | ✅ 只在微信里设代理 | ✅ 只在微信内手动设置 HTTP 代理，系统代理关闭，无 PAC |
| 2 信任：主进程 | 未核对 | 未核对 |
| 2 信任：webview | ✅ 证书在 `LocalMachine\Root` | ✅ 登录钥匙串和系统钥匙串都已信任同一张证书，未单独测试任一处 |
| 视频号页面：网页还是 liteapp | liteapp | liteapp，未收到 `channels.weixin.qq.com` 的 HTML 页面 |
| 3 注入：`hook` 事件的 `has_invoke`，liteapp 看 `probe` 的 `worker` | ✅ 改写后的脚本回传 6 条 `probe`，`worker` 字段未核对 | ✅ 解密 Worker 回传 6 条 `probe`，`payload.worker` 和 `page_url` 原始值未核对 |
| 4 `decode_key` 到手 | ✅ 3 条 | ✅ 6 条 |
| 端到端可播放文件 | ✅ H.264 和 AAC，机主确认有画面和声音 | ✅ 6 条均下载、解密成功，H.264 和 AAC，FFmpeg 完整解码无错误，机主确认时长、画面和声音正常 |
| webview 内核与版本 | 未核对 | 未核对，UA 中有 `Chrome/144.0.0.0` |
| webview 查不查系统信任库 | 未核对 | 未核对 |
| mmtls host 是哪一半 | 未核对 | 未核对 |
| api 名 / `err_msg` | api 名未核对，`err_msg` 为空 | `decrypt-worker:CUT`，`err_msg` 为空 |
| `decode_key` 位数 / 带不带引号 | 9–10 位，字符串 | 8–10 位，十进制字符串 |

### 宿主机微信连接 Docker 代理（macOS 和 Windows）

**macOS 和 Windows 在下列配置下各通过了一轮测试。** 1.0.0 在这两个平台上均不声明支持这种用法。

| 项目 | [#53 的 macOS 实测记录](https://github.com/amyteq/at_wxclip/issues/53#issuecomment-8142270741) | [#53 的 Windows 实测记录](https://github.com/amyteq/at_wxclip/issues/53#issuecomment-8151359827) |
|---|---|---|
| 日期与分工 | 2026-12-28（UTC），机主操作微信、设置代理、安装和移除证书并确认播放效果。协调人启停容器、核对抓取记录和下载结果。 | 2026-12-28（UTC），机主同意本轮改动，重启系统、操作微信、设置代理并确认播放效果。协调人通过 SSH 安装 Docker Desktop、启停容器、安装和移除证书、核对抓取记录和下载结果。 |
| 宿主机 | macOS 26.4.1（arm64），微信 4.2.1（270627）。 | Windows 11 Pro 10.0.26100.9711（x64 实体机），微信 4.2.1.57。 |
| 容器 | wx-dlh 1.0.0（[`d596cf6`](https://github.com/amyteq/at_wxclip/commit/d596cf6bbec97d5637eaa0075cb50cf71fcb78d9)）的镜像在这台 Mac 上构建成功。代理和面板在 Docker Desktop 4.103.0（Engine 29.10.2，Compose 5.8.1）的容器中运行。 | wx-dlh 1.0.0（[`aced253`](https://github.com/amyteq/at_wxclip/commit/aced2537802d3a9f474ea398af4315f35fda5087)）的镜像在这台电脑上构建成功。代理和面板在 Docker Desktop 4.103.0（WSL 2 后端，Engine 29.10.2，Compose 5.8.1）的容器中运行。 |
| 1 路由 | 机主在微信登录窗口点击设置齿轮，手动将应用内 HTTP 代理设为 `127.0.0.1:8899`，未用系统代理。视频号请求到达容器代理。 | 机主在微信登录窗口点击设置齿轮，手动将应用内 HTTP 代理设为 `127.0.0.1:8899`，未用系统代理。视频号请求和两条抓取记录对应的媒体请求均经过容器代理。另有 1 至 3 条微信连接未走代理，用途未查明。 |
| 2 信任 | 安装证书前，微信拒绝 TLS 握手，视频号打不开。机主只在登录钥匙串中安装并信任本轮容器专用 CA 的公有证书，重启微信后视频号恢复正常。 | 本轮容器专用 CA 的公有证书只装在 `LocalMachine\Root`。未出现 TLS 握手失败，代理收到解密脚本的 200 响应并完成改写。未测安装证书前的握手，也未验证仅使用默认的 `CurrentUser\Root` 能否通过。 |
| 3 注入 | 未出现视频号网页，3 条抓取记录均标为 liteapp，按 liteapp 判据核对。代理收到的 6 次探针回传中，`payload.worker` 均为 `true`，`page_url` 均以 `worker:blob:` 开头。 | 未出现视频号网页，按 liteapp 判据通过。代理收到的 6 次探针回传中，`payload.worker` 均为 `true`，`page_url` 均以 `worker:blob:` 开头。 |
| 4 抓取 | 抓到 3 条记录，每条都有对应视频的链接和字符串形式的 `decode_key`。微信可能预加载未点开的视频，不能据此判断机主点播了几条。 | 解密脚本回传 2 条抓取记录，每条都有对应视频的链接和字符串形式的 `decode_key`。另有 2 个文件各只有 2 次请求经过代理，没有抓取记录，符合预加载的表现。 |
| 下载与播放 | 3 条都通过面板下载成功，文件大小与各自的记录一致。`ffprobe` 确认 3 个文件的视频编码均为 `h264`，音频编码均为 `aac`。完整解码无错误。机主确认微信内播放正常，下载的文件在本地播放时画面和声音也正常。 | 2 条都通过面板下载成功，文件大小与各自的记录一致。`ffprobe` 确认 2 个文件的视频编码均为 `h264`，音频编码均为 `aac`。完整解码无错误。机主确认微信内播放正常，下载的文件在本地播放时画面和声音也正常。 |
| 收尾 | 机主关闭应用内代理，重启微信后恢复直连。测试证书、容器和网络已移除，两个端口已释放，测试目录已清理。按机主决定保留 Docker Desktop。 | 关闭应用内代理后，微信不再连接代理端口。测试证书已删除，`LocalMachine\Root` 和 `CurrentUser\Root` 均无残留。容器、网络、镜像和测试目录已删除，两个端口已释放。按机主决定保留 Docker Desktop。 |
| 验证范围 | 本轮未测断点续传和链接过期后的处理。结果仅限上述配置，不能推及 Intel Mac、其他架构或其他版本。 | 未测在 WSL 中运行 Compose 启动容器，也未测断点续传和链接过期后的处理。结果仅限上述 x64 配置，不能推及 ARM 版 Windows 或其他版本的 Windows、微信和 Docker。 |

## 参考

- issue #11：https://github.com/amyteq/at_wxclip/issues/11
- Linux 侧的完整结论：`docs/project-background.md`、`docs/M0-runbook.md`
- 参考实现：https://github.com/harrysun2006/WeChatVideoDownloader（`electron/setProxy.js`、`electron/cert.js`、`electron/const.js`）
